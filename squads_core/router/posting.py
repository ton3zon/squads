"""Posting as a bot: its messages, files and reactions, in the squad room, a direct chat or a thread,
with the user's files kept in the squad's files folder."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from mautrix.types import EventType, MessageEvent

from .. import conversations as talk
from .. import markdown
from ..files import keep_file, safe_filename, size_text
from ..messages import link_mentions, mentions
from ..mxids import localpart
from ..registry import Bot, Squad
from ..tuning import T

log = logging.getLogger("squads.router")


# Matrix refuses an event over 64 KiB, its envelope included: what Squads posts stays under this.
MAX_CONTENT = 60_000
CUT_NOTE = "\n\n_(cut: the answer was too long for one message)_"


def content_size(content: dict) -> int:
    return len(json.dumps(content, ensure_ascii=False).encode())


def fit(content: dict) -> None:
    """Make a message's content fit in one Matrix event: without its HTML copy if need be (tables and
    code blocks can triple a text's size, and Chinese text is 3 bytes a character), then cut."""
    if content_size(content) <= MAX_CONTENT:
        return
    content.pop("formatted_body", None)
    content.pop("format", None)
    body = content["body"]
    while (size := content_size(content)) > MAX_CONTENT and body:
        body = body[:max(0, len(body) - (size - MAX_CONTENT) - len(CUT_NOTE.encode()))]
        content["body"] = body + CUT_NOTE


class Posting:
    """Posting as bots (a part of the Router: router/core.py)."""

    def files_of(self, squad: Squad | str) -> Path:
        """A squad's files folder, under its Tokenia's root if it has one."""
        name = squad if isinstance(squad, str) else squad.name
        found = self.registry.squad(name) if isinstance(squad, str) else squad
        return self.config.squad_files(name, found.tokenia if found else None)

    async def _react(self, bot: Bot, room: str, event_id: str, key: str) -> None:
        try:
            await self.matrix.appservice.intent.user(bot.mxid).send_message_event(
                room, EventType.REACTION, {"m.relates_to": {"rel_type": "m.annotation", "event_id": event_id,
                                                            "key": key}})
        except Exception as e:  # only a sign
            log.info("couldn't react as %s: %s", bot.name, e)

    async def _save_file(self, squad: Squad, evt: MessageEvent) -> str | None:
        """Keep a file the user sent in the squad's files folder; the line that tells bots of it."""
        content = evt.content
        name = safe_filename(content.filename or content.body or "file")
        if not content.url:
            return None  # an encrypted file: Squads' rooms aren't encrypted
        size = content.info.size if content.info and content.info.size else 0
        if size > T.max_file:
            await self.matrix.notice(evt.room_id, f"⚠️ `{name}` is {size_text(size)}: the bots get files up to "
                                                  f"{size_text(T.max_file)}.")
            return None
        try:
            data = await self.matrix.appservice.intent.download_media(content.url)
            if len(data) > T.max_file:
                raise ValueError(f"it's {size_text(len(data))}; the bots get files up to {size_text(T.max_file)}")
            top, names = self.config.safe_place(self.files_of(squad), squad.tokenia)
            path = await asyncio.to_thread(keep_file, top, names, name, data,
                                           self.config.file_modes(squad.tokenia)[1])
        except Exception as e:
            log.warning("couldn't keep %s from %s: %s", name, squad.name, e)
            await self.matrix.notice(evt.room_id, f"⚠️ I couldn't keep `{name}` for the bots: {e}")
            return None
        return f"[file: {name}, {size_text(len(data))}, at {path}]"

    async def _with_files(self, room: str, thread: str | None, text: str, own: str | None = None) -> str:
        """The user's message with the files they sent just before it in the same place,
        once they're saved."""
        waiting = self._files.pop((room, thread), [])
        now = time.monotonic()
        lines = []
        for at, saving in waiting:
            if now - at >= T.file_wait:
                continue
            try:
                line = await asyncio.wait_for(asyncio.shield(saving), T.file_save_wait)
            except Exception:  # still downloading after minutes, or failed (it said so in the room)
                line = None
            if line:
                lines.append(line)
        lines += [own] if own else []
        return "\n".join([text, *lines]) if lines else text

    async def post_file(self, squad: str, bot: str, room_id: str, thread: str | None, name: str,
                        data: bytes, mime: str, caption: str | None = None) -> str | None:
        """Post a file as the bot: an image shows inline in Element, anything else as a download."""
        found = self.registry.bot(squad, bot)
        if not found:
            return None
        intent = self.matrix.appservice.intent.user(found.mxid)
        await intent.ensure_joined(room_id)
        url = await intent.upload_media(data, mime_type=mime, filename=name, size=len(data))
        content = {"msgtype": "m.image" if mime.startswith("image/") else "m.file", "body": caption or name,
                   "filename": name, "url": str(url), "info": {"mimetype": mime, "size": len(data)}}
        if caption:
            content |= {"format": "org.matrix.custom.html", "formatted_body": markdown.render(caption)}
        if thread:
            content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread, "is_falling_back": True,
                                       "m.in_reply_to": {"event_id": thread}}
        return await intent.send_message_event(room_id, EventType.ROOM_MESSAGE, content)

    async def _tag(self, room: str, event: str, key: str) -> None:
        """Mark a message with where its conversation stands (`2/3`), as Squads."""
        try:
            await self.matrix.react(room, event, key)
        except Exception as e:  # only a sign
            log.info("couldn't tag %s: %s", event, e)

    def answering_user(self, squad: str, bot: str, room_id: str, thread: str | None) -> bool:
        """Whether the bot's running turn answers the user here: a turn the user alone started, where it
        answers, or a place the user wrote into it from."""
        return (room_id, thread) in self._for_user.get((squad, bot), ())

    async def _post(self, squad_name: str, bot: str, room_id: str, thread: str | None, reply_to: str | None,
                    text: str, notice: bool = False, extra: dict | None = None) -> str | None:
        """Post as a bot. `extra`: more content keys, e.g. talk.BYPASS for a message the conversation rules
        leave alone."""
        if len(text) > T.max_message:
            text = text[:T.max_message] + "\n\n_(cut: the answer was too long for one message)_"
        accounts = {b.name: b.mxid for b in self.registry.bots(squad_name)}
        me = accounts.get(bot)
        if not me:
            log.error("can't post as %s in %s: no such bot any more", bot, squad_name)
            return None
        squad = self.registry.squad(squad_name)
        owner = self.owner(squad)
        user = localpart(owner)
        me_as = bot
        link = self.registry.link_by_room(room_id) if squad and room_id != squad.room_id else None
        if link:  # a liaison room: the captains are their squads' names
            voices = self.link_voices(link)
            if link.has(squad_name) and (voices.get(squad_name) is None or voices[squad_name].name != bot):
                # an ex-captain's turn: it no longer speaks for its squad there
                log.warning("%s/%s isn't %s's captain any more: its post in the liaison room with %s is dropped",
                            squad_name, bot, squad_name, link.other(squad_name))
                return None
            accounts, me_as = {name: b.mxid for name, b in voices.items()}, squad_name
        mentioned = [n for n in dict.fromkeys(mentions(text)) if (n in accounts or n == user) and n != me_as]
        html = markdown.render(text)
        mxids = []
        links = {}
        for name in mentioned:
            mxid = owner if name == user else accounts[name]
            mxids.append(mxid)
            links[name] = mxid
        html = link_mentions(html, links)
        content = {"msgtype": "m.notice" if notice else "m.text", "body": text,
                   "format": "org.matrix.custom.html", "formatted_body": html,
                   "m.mentions": {"user_ids": mxids}} | (extra or {})
        if not notice and not extra and self.answering_user(squad_name, bot, room_id, thread):
            content[talk.FOR_USER] = True  # its answer to the user, where they asked
        if not notice:  # the user's reply there goes into the running turn
            for turn in self.registry.running_turns(squad_name, bot):
                if turn.asker is None:
                    self._posted_in.setdefault(turn.response, set()).add((room_id, thread))
        if thread:
            content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread, "is_falling_back": True,
                                       "m.in_reply_to": {"event_id": reply_to or thread}}
        fit(content)
        intent = self.matrix.appservice.intent.user(me)
        try:
            await intent.ensure_joined(room_id)
            return await intent.send_message_event(room_id, EventType.ROOM_MESSAGE, content)
        except Exception as e:  # kicked, the homeserver down, …: the worker goes on with its queue
            log.error("couldn't post as %s in %s: %s", bot, room_id, e)
            return None

    async def _typing(self, squad: str, bot: str, room_id: str) -> None:
        while True:
            await self._set_typing(squad, bot, room_id, True)
            await asyncio.sleep(T.typing_refresh)

    async def _set_typing(self, squad: str, bot: str, room_id: str, on: bool) -> None:
        try:
            found = self.registry.bot(squad, bot)
            if found:
                await self.matrix.appservice.intent.user(found.mxid).set_typing(room_id, timeout=int(T.typing_timeout * 1000) if on else 0)
        except Exception:
            pass
