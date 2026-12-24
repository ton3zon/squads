"""The Squads MCP: the tools every hosted bot gets in its Tokenia session (the manual's
Bot tools chapter lists them, from the code).

One token per bot (each bot belongs to one squad): Squads core makes it when it creates or updates
the bot's session, sends it to Tokenia in the session's `mcp_servers`, and keeps only its hash. A
call's token says which bot is calling, so a bot only ever reaches its own squad's room.
(`member.squad` is the calling bot's squad.)

Tools: `members`, `read`, `post`, `post_file`, `share`, `task`, `task_update`, `tasks`, and more, at /mcp for every
hosted bot.
Captains also get the crew tools, at /crew with the same token: `ask`, `assign`, `cancel`,
`request_member`. Squads keeps a pinned task board in each squad room, edited on every task change.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import mimetypes
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from . import conversations as talk
from . import safefs
from .config import Config
from .errors import ToolError, UserError, WakeError
from .gateways import runs_as
from .keys import BOARD, REQUEST
from .messages import Incoming, abilities, addressed, lead_split, message_line, tools_line
from .mxids import localpart
from .polls import REPLY_HINT
from .progress import one_line
from .registry import OPEN_STATES, TASK_STATES, Bot, Registry, Task
from .tuning import T
from .wakes import describe, plan

log = logging.getLogger("squads.tools")


def under_root(path: Path, root: Path) -> list[str] | None:
    """The names below a Tokenia's root that `path` (made plain, `..` taken out, no link followed)
    reaches, or None if it isn't under it. The root may be spelled another way (a link to it, from the
    admin's config): the folder in `path` that is the root counts, and nothing below it is resolved,
    so whatever is read is under the root, reached without links."""
    if path.is_relative_to(root):
        return list(path.relative_to(root).parts)
    for folder in reversed(path.parents):  # from the top down: the first that is the root
        try:
            if folder.resolve() == root:
                return list(path.relative_to(folder).parts)
        except (OSError, RuntimeError):
            return None
    return None


class SquadTools:
    """What the tools do, for one calling member. The router posts as bots; Matrix reads rooms."""

    def __init__(self, config: Config, registry: Registry, matrix, router):
        self.config = config
        self.registry = registry
        self.matrix = matrix
        self.router = router
        self._board_locks: dict[str, asyncio.Lock] = {}
        self.on_change = lambda: None  # tasks or requests changed: Needs you looks again
        self.documents = None  # shared documents
        self.liaison = None  # liaison.Liaison

    def _room(self, member: Bot) -> str:
        squad = self.registry.squad(member.squad)
        if not squad or not squad.room_id:
            raise ToolError(f"Squad {member.squad} no longer exists.")
        if squad.paused:
            raise ToolError(f"Squad {member.squad} is paused ({squad.paused}). Stop here and end your turn.")
        return squad.room_id

    def _where(self, member: Bot, thread: str | None = None, room: str | None = None, liaison: bool = False) -> str:
        """The room a tool posts in: the bot's direct chat with the user when its turn answers there,
        unless it names a thread of the squad room or asks for the squad room (`room="squad"`). With
        `room="direct"`, its direct chat from anywhere. A turn in a liaison room: `post` (`liaison`)
        goes there; files, documents, polls and wakes go to the squad room, where they're followed."""
        squad_room = self._room(member)
        if room == "direct":
            bot = self.registry.bot(member.squad, member.name)
            if not bot or not bot.dm_room:
                raise ToolError("You have no direct chat with the user (a squad gets them from 2 bots on).")
            return bot.dm_room
        if room not in (None, "", "squad"):
            raise ToolError('`room` is "squad" or "direct".')
        running = [t for t in self.registry.running_turns(member.squad, member.name) if t.asker is None]
        turn = running[0] if running else None
        if room == "squad" or not turn or turn.room_id == squad_room or (thread and thread != turn.thread) or not liaison and self.registry.link_by_room(turn.room_id):
            where = squad_room
        else:
            where = turn.room_id
        if thread:
            self._thread_in(member, thread, where)
        return where

    def _thread_in(self, member: Bot, thread: str, room: str) -> None:
        """Refuses a thread Squads knows to be in another room than `room`: a message
        there would hang under a root the room doesn't have, out of sight. Unknown threads are fine."""
        c = self.registry.conversation_in(thread)
        task = self.registry.task_by_thread(thread)
        doc = self.registry.doc_by_thread(thread)
        if c:
            known = c.room_id
        elif task:
            found = self.registry.squad(task.squad)
            known = found.room_id if found else None
        elif doc:
            found = self.registry.squad(doc.squad)
            known = doc.room or (found.room_id if found else None)
        else:
            return
        if not known or known == room:
            return
        bot = self.registry.bot(member.squad, member.name)
        squad = self.registry.squad(member.squad)

        def name(r: str) -> str:
            link = self.registry.link_by_room(r)
            return ("the squad room" if squad and r == squad.room_id else
                    "your direct chat with the user" if bot and r == bot.dm_room else
                    f"the liaison room with {link.other(member.squad)}" if link and link.has(member.squad) else
                    "another room")
        liaise = self.registry.link_by_room(known) and member.captain
        raise ToolError(f"Thread {thread} is in {name(known)}, and this goes to {name(room)}: leave `thread` out, "
                        "or name a thread of that room." + (" To answer in the liaison room, use `liaise` with "
                                                            "that thread." if liaise else ""))

    def _owner(self, squad_name: str) -> str:
        """The account the squad belongs to: its user."""
        return self.config.owner_of(self.registry.squad(squad_name))

    def _user(self, squad_name: str) -> str:
        return localpart(self._owner(squad_name))

    def _name(self, squad: str, sender: str) -> str:
        bot = self.registry.bot_by_mxid(squad, sender)
        if bot:
            return bot.name
        if sender == self.config.bot_mxid:
            return "squads"
        return localpart(sender)

    # tools

    def members(self, member: Bot) -> str:
        squad = self.registry.squad(member.squad)
        lines = [f"Squad {squad.shown if squad else member.squad}" + (f" ({squad.about})" if squad and squad.about else "")
                 + f". The user is @{self._user(member.squad)}."]
        for bot in self.registry.bots(member.squad):
            bits = [f"@{bot.shown}", "captain" if bot.captain else None, bot.role,
                    f"{bot.agent}/{bot.model}" if bot.agent else None, bot.about, abilities(bot),
                    tools_line(bot, self.router.toolbox_of(member.squad).cached())]
            mark = " (you)" if bot.name == member.name else " (busy)" if self.router.busy(bot.squad, bot.name) else ""
            lines.append("- " + " · ".join(b for b in bits if b) + mark)
        return "\n".join(lines)

    async def read(self, member: Bot, thread: str | None = None, limit: int | None = None) -> str:
        room = self._room(member)
        limit = max(1, min(limit or T.read_default, T.max_read))
        if thread and not member.captain:
            events = await self.matrix.messages(room, thread, T.thread_check)
            if not self._part_of(member, thread, events):
                raise ToolError("That thread isn't yours: you haven't posted or been asked there, and it isn't "
                                "your task. Ask in the main room, or ask the captain, if you need it.")
            events = events[-limit:]
        else:
            events = await self.matrix.messages(room, thread, limit)
        if not events:
            return "No messages."
        lines = []
        for e in events:
            content = e.get("content", {})
            when = datetime.fromtimestamp(e.get("origin_server_ts", 0) / 1000).astimezone().strftime("%m-%d %H:%M")
            task = self.registry.task_by_thread(e["event_id"])
            text = f"📋 task {task.line()}" if task else content.get("body", "")
            replies = (((e.get("unsigned") or {}).get("m.relations") or {}).get("m.thread") or {}).get("count")
            extra = f" [thread, {replies} replies]" if replies and not thread else ""
            lines.append(f"[{e['event_id']}] {when} " + message_line(self._name(member.squad, e["sender"]), text + extra))
        where = f"thread {thread}" if thread else "the squad room"
        return f"Last {len(lines)} messages in {where}, oldest first:\n" + "\n".join(lines)

    def _part_of(self, member: Bot, thread: str, events: list[dict]) -> bool:
        """A thread is a bot's to read if it posted or was named there, or the thread is its task."""
        task = self.registry.task_by_thread(thread)
        if task and member.name in (task.owner, task.created_by):
            return True
        if member.name in self.router.thread_bots.get(thread, set()):
            return True
        named = re.compile(rf"(?<![\w@/.])@{re.escape(member.name)}\b")
        for e in events:
            content = e.get("content") or {}
            if e.get("sender") == member.mxid or member.mxid in ((content.get("m.mentions") or {}).get("user_ids") or []):
                return True
            if named.search(content.get("body") or ""):
                return True
        return False

    async def post(self, member: Bot, text: str, thread: str | None = None, room: str | None = None,
                   replies: int | None = None, reason: str | None = None, end: str | None = None) -> str:
        squad_room = self._room(member)
        room = self._where(member, thread, room, liaison=True)
        if room != squad_room:
            thread = thread if thread and self._turn_thread(member, room) == thread else None
        if not text.strip():
            raise ToolError("Empty message.")
        link = self.registry.link_by_room(room) if room != squad_room else None
        if room == squad_room or link:
            text, said = self._conversation_marks(member, text, thread, replies, reason, end, room, link)
        elif replies is not None or end:
            raise ToolError("Conversations between bots are in the squad room: your direct chat has only you and "
                            'the user. Post with room="squad" to ask a member.')
        else:
            said = ""
        said += self._waits(member, room, text, thread)
        event = await self.router._post(member.squad, member.name, room, thread, None, text)
        if not event:
            raise ToolError("Matrix refused the message.")
        return f"Posted ({event})" + (f" in thread {thread}." if thread else
                                      " in the squad room." if room == squad_room else
                                      f" in the liaison room with {link.other(member.squad)}." if link else
                                      " in your chat with the user.") + said

    def _waits(self, member: Bot, room: str, text: str, thread: str | None = None, status: bool = False) -> str:
        """For a message about to be posted for other bots, in a room whose bot messages wait for the user:
        that it waits too. `status`: a task update, which reaches only the bots it starts with."""
        squad = self.registry.squad(member.squad)
        if not squad or squad.paused or not self.router.governor.will_hold(squad, room):
            return ""
        link = self.registry.link_by_room(room) if room != squad.room_id else None
        if room != squad.room_id and not link:
            return ""  # its direct chat
        names, me = ((set(self.router.link_voices(link)), member.squad) if link else
                     ({b.name for b in self.registry.bots(member.squad)}, member.name))
        c = self.registry.conversation_in(thread) if thread else None
        asks = any(n in names and n != me for n in addressed(text)[0])
        if not status and c and c.state == "held":
            return ""  # it wakes nobody at all
        if not asks and (status or not c or c.state != "open"
                         or self.router.answering_user(member.squad, member.name, room, thread)):
            return ""
        user = self._user(member.squad)
        return (f" But it's not delivered yet: the bots here have gone on a long time without {user}, so messages "
                f"between bots wait until {user} is back (it's on their Needs you list). Don't send it again; do "
                "what you can without an answer, then end your turn.")

    def _conversation_marks(self, member: Bot, text: str, thread: str | None, replies: int | None,
                            reason: str | None, end: str | None, room: str | None = None,
                            link=None) -> tuple[str, str]:
        """The conversation rules for a message `post`s in the squad room, or a liaison room (where
        the captains are their squads' names): the markers the router reads (`[n]`, `✅`, `➕3`, `🙋`)
        go after its @names. Refuses a message that must choose and doesn't, and says who it reaches."""
        lead, rest = lead_split(text)
        if link:
            names, myself = set(self.router.link_voices(link)), member.squad
        else:
            names, myself = {b.name for b in self.registry.bots(member.squad)}, member.name
        asks = [n for n in addressed(text)[0] if n in names and n != myself]
        me = self.registry.bot(member.squad, member.name)
        captain = bool(me and me.captain)
        room = room or self._room(member)
        reason = " ".join((reason or "").split()) or None
        c = self.registry.conversation_in(thread) if thread else None
        if end not in (None, "", "close", "extend", "ask_user"):
            raise ToolError('`end` is "close", "extend" or "ask_user".')
        # Markers already in the text count as the arguments (as in a final answer), and aren't doubled.
        kind, after = talk.decision(rest)
        preamble = ""
        if not kind:  # one opening a later paragraph, read as the router reads it
            kind, after = talk.decision(rest, anywhere=True)
            if kind:
                preamble = rest[:talk.LATER_MARK_RE.search(rest).start()].strip()
        if kind:
            end = end or {"close": "close", "extend": "extend", "ask": "ask_user"}[kind]
            if kind == "extend" and not reason:
                first, _, after = after.partition("\n")
                reason = " ".join(first.split()) or None
            rest = "\n\n".join(p for p in (preamble, after.lstrip()) if p)
        if not asks and self.router.answering_user(member.squad, member.name, room, thread):
            if replies is not None or end:
                raise ToolError("This answers the user where they asked, so it isn't part of a conversation: "
                                "`replies` and `end` are for messages between bots.")
            return text, " It answers the user: it doesn't count in a conversation, and wakes no bot."
        if c and c.state == "open":
            if replies is not None:
                raise ToolError(f"This thread's conversation 💬 #{c.id} is open ({c.used} of {c.budget} messages "
                                "used): `replies` is only for opening a new one.")
            last = c.used + 1 >= c.budget
            if not end:
                if last:
                    raise ToolError(
                        f"This is the last message of conversation 💬 #{c.id} ({c.budget} of {c.budget}). Choose "
                        'how it ends: end="close" (make the text its summary: what was agreed, what is left, who '
                        f'acts next), end="extend" with a `reason` ({T.talk_extend} more messages, once per bot), or '
                        'end="ask_user" (the text says what you need from the user).')
                to = ", ".join(asks) if asks else ", ".join(n for n in c.counts if n != myself) or "nobody"
                n = c.used + 1
                return text, (f" Counted: message {n} of {c.budget} in conversation 💬 #{c.id}, to {to}; "
                              f"{talk.after_message(c.budget - n)}." + self._then(member, room, thread, n + 1, c))
            if end == "close":
                return lead + "✅ " + rest, f" It closes conversation 💬 #{c.id} (message {c.used + 1} of {c.budget})."
            if end == "ask_user":
                return lead + "🙋 " + rest, (f" Conversation 💬 #{c.id} now waits for the user (message "
                                             f"{c.used + 1} of {c.budget}).")
            if not last:
                raise ToolError(f"Extend only with the last message: conversation 💬 #{c.id} has "
                                f"{c.budget - c.used} left. Use them, or close it.")
            if c.extended_by(myself):
                raise ToolError("You've used your extension in this conversation: close it, or ask the user "
                                '(end="ask_user").')
            if not reason:
                raise ToolError("Say what one more exchange will settle: `reason`.")
            return lead + f"➕{T.talk_extend} {reason}\n\n" + rest, \
                (f" Conversation 💬 #{c.id} has {T.talk_extend} more messages: this was message {c.used + 1} of "
                 f"{c.budget + T.talk_extend}; {talk.after_message(c.budget + T.talk_extend - c.used - 1)}.")
        if c and c.state == "held":
            if replies is not None or end:
                raise ToolError(f"Conversation 💬 #{c.id} waits for the user; nothing here wakes anyone until they "
                                "answer.")
            return text, f" Conversation 💬 #{c.id} waits for the user, so this woke nobody."
        opened = talk.OPENING_RE.match(rest) if asks else None  # `[n]` / `[n: why]` in an opening's text
        if opened:
            if replies is None:
                replies, reason = int(opened[1]), reason or (" ".join((opened[2] or "").split()) or None)
            rest = rest[opened.end():]
        if end:
            raise ToolError("There's no open conversation here to end. (`end` is for a message in a conversation's "
                            "thread.)")
        if not asks:
            if replies is not None:
                raise ToolError("`replies` is for a message that asks other bots: start it with their @names.")
            if c:
                return text, f" Conversation 💬 #{c.id} here is closed, so this wakes no bot."
            return text, (" It names nobody, so no bot reads it." if thread else
                          " It names nobody, so no bot is asked: news for the room.")
        if c and c.state == "closed" and replies is None:
            raise ToolError(f"Conversation 💬 #{c.id} in this thread is closed. To ask here again, set `replies`: "
                            "it opens again for another round.")
        if replies is None:
            raise ToolError("Asking other bots opens a conversation: set `replies`, the most messages it may take "
                            f"after this one ({talk.opening_rule(captain)}).")
        top = talk.cap_for(captain)
        if not 1 <= replies <= top:
            raise ToolError(f"`replies` is 1 to {top}.")
        if replies > T.talk_default and not reason:
            raise ToolError(f"More than {T.talk_default} replies needs a `reason`.")
        reason = reason.replace("]", ")") if reason else None
        mark = f"[{replies}: {reason}] " if replies > T.talk_default else f"[{replies}] "
        what = f"conversation 💬 #{c.id} again" if c else "a conversation"
        return lead + mark + rest, (f" It opens {what}: up to {replies} message{'s' * (replies != 1)} may follow, "
                                    "from everyone in it together; the last has to close it, extend it or ask the "
                                    "user.")

    def _then(self, member: Bot, room: str, thread: str | None, n: int, c) -> str:
        """For a message a bot posts mid-turn in its own turn's conversation: its final answer there
        would count too, as message `n`."""
        if not thread or not any((t.room_id, t.thread) == (room, thread) and t.asker is None
                                 for t in self.registry.running_turns(member.squad, member.name)):
            return ""
        if n > c.budget:
            return " This turn's final answer here would wake nobody: end it with NO_REPLY."
        if n == c.budget:  # the last, so the choice comes with it
            user = localpart(self.router.owner(self.registry.squad(member.squad)))
            me = member.squad if self.registry.link_by_room(room) else member.name
            return f" This turn's final answer here would be the last message. {talk.last_choice(c, me, user)}"
        return (f" This turn's final answer here would be message {n} of {c.budget}: end with NO_REPLY if you "
                "have nothing to add.")

    async def post_file(self, member: Bot, path: str, caption: str | None = None, thread: str | None = None) -> str:
        """Post a file from the bot's workspace, its extra folders or the squad's files folder."""
        squad_room, room = self._room(member), self._where(member, thread)
        squad = self.registry.squad(member.squad)
        workspace = Path(self.router._workspace(squad, member))
        spec = self.config.tokenia_spec(squad.tokenia if squad else None)
        roots = [workspace, *(Path(p).expanduser() for p in member.scope), self.router.files_of(squad or member.squad)]
        try:
            given = Path(path).expanduser()
            given = given if given.is_absolute() else workspace / given
            if spec and spec.root:
                # Its bots may run as another Linux user. Squads reads as its own, so it reads only under
                # the root they share, going down from it without following a link: no file of Squads'
                # user (its config, say) can be posted through a folder setting or a link.
                full = Path(os.path.normpath(given))
                inside = any(full.is_relative_to(os.path.normpath(r)) or full.is_relative_to(r.resolve())
                             for r in roots)
            else:
                full = given.resolve()
                inside = any(full.is_relative_to(r.resolve()) for r in roots)
        except (RuntimeError, OSError) as e:  # ~nobody, or a loop of links
            raise ToolError(f"Can't use that path: {e}") from None
        if not inside:
            raise ToolError("You can post files only from your workspace, your extra folders, or the squad's "
                            "files folder.")
        if spec and spec.root:
            inner = under_root(full, spec.root)
        if spec and spec.root and inner is None:
            raise ToolError(f"Squads can't read {full}: it's outside {spec.root}, the folder Squads "
                            f"shares with your Tokenia. Copy it into the squad's files folder "
                            f"({self.router.files_of(squad)}) and post it from there.")
        # Squads reads as its own Linux user, so for a bot that may run as another one it reads only what
        # that bot could read itself: its own files (the squad's files folder is shared with it), unless
        # the squad is the admin's or the Tokenia runs as Squads' user or root (its bots read all anyway).
        owner = None
        files = self.router.files_of(squad or member.squad)
        if squad and self.config.owner_of(squad) != self.config.admin and not (
                full.is_relative_to(files) or full.is_relative_to(files.resolve())):
            uid = await asyncio.to_thread(runs_as, spec.url) if spec else os.getuid()
            if uid is None:
                raise ToolError(f"Squads can't tell which Linux user your Tokenia runs as, so it posts only "
                                f"from the squad's files folder ({files}) for this squad.")
            owner = None if uid in (os.getuid(), 0) else uid
        try:
            if spec and spec.root:
                data = await asyncio.to_thread(safefs.read, spec.root, inner, T.max_file, owner)
            else:
                data = await asyncio.to_thread(safefs.read_path, full, T.max_file, owner)
        except safefs.NotTheirs:
            raise ToolError(f"{full.name} isn't your Linux user's own file, so Squads won't post it for you. "
                            f"Copy it (into the squad's files folder, say) and post the copy.") from None
        except safefs.TooBig:
            raise ToolError(f"{full.name} is over {T.max_file // (1024 * 1024)} MB; files up to "
                            f"{T.max_file // (1024 * 1024)} MB can be posted.") from None
        except FileNotFoundError:
            raise ToolError(f"There's no file at {full}.") from None
        except OSError as e:  # a folder, a FIFO, a link on the way under a root, no permission
            raise ToolError(f"Can't read {full}: {e.strerror or e}" + (
                " (Squads doesn't follow links under the shared folder)" if e.errno == errno.ELOOP or
                e.errno == errno.ENOTDIR else "") + ".") from None
        if full.suffix.lower() in (".md", ".markdown") and self.documents and len(data) <= T.max_doc:
            try:  # Markdown is for reading: shared as a document, with its first heading as the title
                text = data.decode()
            except UnicodeDecodeError:
                text = None
            if text and text.strip():
                first = next((line for line in text.splitlines() if line.strip()), "")
                title = first.lstrip("#").strip() if first.startswith("# ") else full.stem.replace("-", " ")
                return await self.share(member, title, text, note=caption, thread=thread)
        mime = mimetypes.guess_type(full.name)[0] or "application/octet-stream"
        try:
            event = await self.router.post_file(member.squad, member.name, room, thread, full.name,
                                                data, mime, (caption or "").strip() or None)
        except Exception as e:
            raise ToolError(f"Matrix didn't take the file: {e}") from None
        if not event:
            raise ToolError("Matrix refused the file.")
        # where it went
        return f"Posted {full.name} ({event})" + (f" in thread {thread}." if thread else
                                                  " in the squad room." if room == squad_room else
                                                  " in your chat with the user.")

    async def share(self, member: Bot, title: str, text: str, doc: int | None = None, note: str | None = None,
                    thread: str | None = None) -> str:
        """Share a document for the user to read and comment on, or a new version of one."""
        if not self.documents:
            raise ToolError("Documents aren't available.")
        room = self._where(member, thread)
        shared = await self.documents.share(member.squad, member.name, title, text,
                                            thread or self._turn_thread(member, room), doc, note, room)
        return (f"Shared 📄 #{shared.id} \"{shared.title}\" v{shared.version}"
                + (f" in thread {shared.thread}" if shared.thread else "") + ". The user's comments reach you "
                "there; to revise it, share it again with the same title (or doc=" + str(shared.id) + ").")

    # questions and approvals

    def _turn_thread(self, member: Bot, room: str | None = None) -> str | None:
        """Where the bot's running turn answers: its question goes there too (if it's in `room`)."""
        running = self.registry.running_turns(member.squad, member.name)
        if not running or (room and running[0].room_id != room):
            return None
        return running[0].thread

    async def choose(self, member: Bot, question: str, options: list[str], multi: bool = False,
                     thread: str | None = None) -> str:
        room = self._where(member, thread)
        question = (question or "").strip()
        labels = [" ".join(str(o).split())[:T.option_chars] for o in options or [] if str(o).strip()]
        if not question:
            raise ToolError("Ask a question.")
        if not 2 <= len(labels) <= T.max_options or len(set(labels)) != len(labels):
            raise ToolError(f"Give 2 to {T.max_options} different options.")
        answer = await self.router.polls.ask(member.squad, member.name, member.mxid, room,
                                             thread or self._turn_thread(member, room), question, labels, multi,
                                             "choose", T.choose_wait)
        if answer is None:
            return (f"No answer in {int(T.choose_wait // 60)} minutes. Their answer will reach you as a message "
                    "when they give it: carry on with what doesn't depend on it, or end your turn now.")
        if isinstance(answer, str):
            return f"The user answered in their own words: {answer}"
        return "The user chose: " + ", ".join(answer)

    async def approve(self, member: Bot, tool_name: str, tool_input: dict) -> str:
        """Claude's permission prompt: a question (AskUserQuestion) or an approval, as
        polls in the room. Returns Claude's permission answer, as JSON."""
        try:
            room = self._where(member)
        except ToolError as e:
            return json.dumps({"behavior": "deny", "message": str(e)})
        thread = self._turn_thread(member, room)  # not a liaison turn's thread in the squad room
        tool_input = tool_input if isinstance(tool_input, dict) else {}
        if tool_name == "AskUserQuestion":
            return await self._questions(member, room, thread, tool_input)
        answer = await self.router.polls.ask(member.squad, member.name, member.mxid, room, thread,
                                             request_text(tool_name, tool_input), ["Allow", "Deny"], False,
                                             "approval", T.approve_wait)
        if answer == ["Allow"]:
            return json.dumps({"behavior": "allow", "updatedInput": tool_input})
        if isinstance(answer, str):  # their own words: not a yes; the agent reads why
            return json.dumps({"behavior": "deny", "message": f"The user answered instead: {answer}"})
        why = "The user said no." if answer else f"No answer from the user in {int(T.approve_wait // 60)} minutes."
        return json.dumps({"behavior": "deny", "message": why})

    async def _questions(self, member: Bot, room: str, thread: str | None, tool_input: dict) -> str:
        questions = [q for q in tool_input.get("questions") or [] if isinstance(q, dict) and q.get("question")]
        if not questions:
            return json.dumps({"behavior": "deny", "message": "There was no question to ask."})

        async def one(q: dict) -> tuple[str, list[str] | str | None]:
            options = [o for o in q.get("options") or [] if isinstance(o, dict) and o.get("label")][:T.max_options]
            shown = [one_line(f"{o['label']} — {o['description']}" if o.get("description") else str(o["label"]),
                              T.option_chars) for o in options]
            by_shown = dict(zip(shown, (o["label"] for o in options), strict=True))
            if len(shown) < 2:  # nothing to vote on: the reply in their own words is the answer
                shown, by_shown = [REPLY_HINT, "Skip"], {"Skip": "skipped"}  # a vote for the hint isn't one
            answer = await self.router.polls.ask(member.squad, member.name, member.mxid, room, thread,
                                                 q["question"], shown, bool(q.get("multiSelect")), "choose",
                                                 T.choose_wait)
            if isinstance(answer, list):
                answer = [by_shown.get(a, a) for a in answer]
            return q["question"], answer

        results = await asyncio.gather(*(one(q) for q in questions))
        answered = {q: (a if isinstance(a, str) else ", ".join(a)) for q, a in results if a is not None}
        if len(answered) == len(results):
            return json.dumps({"behavior": "allow", "updatedInput": {**tool_input, "answers": answered}})
        got = "; ".join(f"{q}: {a}" for q, a in answered.items())
        return json.dumps({"behavior": "deny", "message": (
            f"The user hasn't answered within {int(T.choose_wait // 60)} minutes"
            + (f" (answered so far: {got})" if got else "") + ". The rest will reach you as messages when they "
            "answer: carry on with what doesn't depend on them, or end your turn.")})

    # wakes

    def wake(self, member: Bot, note: str, after: str | None = None, at: str | None = None,
             every: str | None = None, until: str | None = None, thread: str | None = None) -> str:
        squad_room, room = self._room(member), self._where(member, thread)
        note = " ".join((note or "").split())
        if not note:
            raise ToolError("Say what the wake is for: its note is all you'll get when it goes off.")
        if len(note) > T.wake_max_note:
            raise ToolError(f"Keep the note under {T.wake_max_note} characters; put details in a file and name it.")
        if thread and not thread.startswith("$"):
            raise ToolError("`thread` is a thread's root event id (it starts with $).")
        if len(self.registry.wakes(member.squad, member.name)) >= T.wakes_per_bot:
            raise ToolError(f"You have {T.wakes_per_bot} wakes already: cancel some first (`wakes` lists them).")
        try:
            due, step, end = plan(after, at, every, until)
        except WakeError as e:
            raise ToolError(str(e)) from None
        wake = self.registry.add_wake(member.squad, member.name, note, thread or self._turn_thread(member, room)
                                      if room != squad_room else thread, due, step, end,
                                      room if room != squad_room else None)  # set in a direct chat
        self.router.wakes_changed.set()
        return (f"Set: {describe(wake)}. When it goes off you get a turn with its note. If you're waiting "
                "for it, end your turn now.")

    def wakes(self, member: Bot) -> str:
        mine = self.registry.wakes(member.squad, member.name)
        if not mine:
            return "You have no wakes."
        return "Your wakes:\n" + "\n".join(describe(w) for w in mine)

    def wake_cancel(self, member: Bot, wake_id: int) -> str:
        wake = self.registry.wake(wake_id)
        if not wake or wake.squad != member.squad or (wake.bot != member.name and not member.captain):
            raise ToolError(f"You have no wake #{wake_id}." + ("" if member.captain else
                            " (You can cancel only your own.)"))
        self.registry.delete_wake(wake_id)
        return f"Cancelled wake #{wake_id}" + (f" of {wake.bot}." if wake.bot != member.name else ".")

    async def task(self, member: Bot, title: str, brief: str | None = None, owner: str | None = None,
                   replies: int | None = None, reason: str | None = None) -> str:
        room = self._room(member)
        title = " ".join(title.split())
        if not title:
            raise ToolError("A task needs a title.")
        owner = owner.lstrip("@").lower() if owner else None
        if owner and not self.registry.bot(member.squad, owner):
            raise ToolError(f"{owner} isn't in this squad. `members` lists who is.")
        given = owner and owner != member.name
        if given:  # the brief opens the task thread's conversation: its budget is checked first
            brief = brief or title
            if owner not in addressed(brief)[0]:
                brief = f"@{owner} {brief}"
            if replies is None and not talk.OPENING_RE.match(lead_split(brief)[1]):
                replies = T.talk_default  # a budget in the brief's text (`@dev [2] …`) counts as `replies`
            self._conversation_marks(member, brief, None, replies, reason, None)
        elif replies is not None:
            raise ToolError("`replies` is for a task you give to another member (`owner`).")
        task = self.registry.add_task(member.squad, title, member.name, owner)
        task.thread = await self.matrix.notice(room, self._root_text(task))
        self.registry.update_task(task)
        await self.update_board(member.squad)
        said = ""
        if given:
            text, said = self._conversation_marks(member, brief, task.thread, replies, reason, None)
            said += self._waits(member, room, text, task.thread)
            await self.router._post(member.squad, member.name, room, task.thread, None, text)
        elif brief:
            await self.router._post(member.squad, member.name, room, task.thread, None, brief,
                                    extra={talk.STATUS: True})
        return (f"Task #{task.id} opened ({task.state}" + (f", {owner}" if owner else "") +
                f"). Its thread is {task.thread}: post there about it." + said)

    async def task_update(self, member: Bot, task_id: int, state: str, note: str | None = None,
                          owner: str | None = None) -> str:
        room = self._room(member)
        task = self.registry.task(task_id)
        if not task or task.squad != member.squad:
            raise ToolError(f"No task #{task_id} in squad {member.squad}. `tasks` lists them.")
        if state not in TASK_STATES:
            raise ToolError(f"State must be one of: {', '.join(TASK_STATES)}.")
        if task.state == "cancelled":  # it stays so: a late report doesn't revive it
            why = task.note if (task.note or "").startswith("cancelled by ") else \
                "cancelled" + (f" ({task.note})" if task.note else "")
            raise ToolError(f"Task #{task.id} was {why}: it can't change any more. Stop working on it; if "
                            "there's more to do, open a new task.")
        owner = owner.lstrip("@").lower() if owner else None
        if owner and not self.registry.bot(member.squad, owner):
            raise ToolError(f"{owner} isn't in this squad.")
        before = task.state
        task.state, task.note = state, note
        if owner:
            task.owner = owner
        self.registry.update_task(task)
        if task.thread:
            await self.matrix.edit_notice(room, task.thread, self._root_text(task))
        await self.update_board(member.squad)
        # Who hears about it: a new owner gets the brief; the task's creator hears about results.
        lead = ""
        if owner and owner != member.name:
            lead = f"@{owner} "
        elif state in ("review", "done", "blocked") and task.created_by != member.name:
            lead = f"@{task.created_by} "
        elif note and task.owner and task.owner != member.name and self.registry.bot(member.squad, task.owner):
            lead = f"@{task.owner} "  # the creator's note on the owner's work (done, sent back) reaches it
        text = f"{lead}#{task.id} → **{state}**" + (f": {note}" if note else "")
        # A task's state change is a status line: it wakes whom it names and never counts. Handed
        # to a new owner, it opens the thread's conversation if none is open.
        extra = {talk.STATUS: True} | ({talk.HANDOFF: True} if owner and owner != member.name else {})
        waits = self._waits(member, room, text, task.thread, status=True)
        await self.router._post(member.squad, member.name, room, task.thread, None, text, extra=extra)
        said = f"Task #{task.id}: {before} → {state}." + (f" It reaches {lead.strip()}." if lead else "") + waits
        if state in ("done", "cancelled") and await self.router.task_ended(task):
            return said + " Its thread's conversation closed with it."
        c = self.registry.conversation_in(task.thread) if task.thread else None
        if c and c.state == "open":  # where the thread's conversation stands, since this didn't count
            said += (f" Not counted: conversation 💬 #{c.id} is still at {c.used} of {c.budget} messages."
                     + self._then(member, room, task.thread, c.used + 1, c))
        return said

    def tasks(self, member: Bot, all: bool = False) -> str:
        self._room(member)
        states = None if all else OPEN_STATES
        found = self.registry.tasks(member.squad, states)
        if not found:
            return "No tasks." if all else "No open tasks (`all=true` shows done ones too)."
        return "\n".join(f"- {t.line()} (thread {t.thread}, by {t.created_by})" for t in found)

    # crew tools (captains only)

    def _captain(self, member: Bot) -> str:
        me = self.registry.bot(member.squad, member.name)
        if not me or not me.captain:
            raise ToolError("Only the squad's captain can do this.")
        return self._room(member)

    def _crewmate(self, member: Bot, bot: str) -> str:
        bot = bot.lstrip("@").lower()
        if bot == member.name:
            raise ToolError("That's you.")
        if not self.registry.bot(member.squad, bot):
            raise ToolError(f"{bot} isn't in this squad. `members` lists who is.")
        return bot

    async def ask(self, member: Bot, bot: str, prompt: str, task_id: int | None = None) -> str:
        self._captain(member)
        bot = self._crewmate(member, bot)
        found = self.registry.bot(member.squad, bot)
        if not found or not found.agent:
            raise ToolError(f"{bot} isn't a hosted bot, so it can't be asked privately. Use `assign` instead.")
        task = self.registry.task(task_id) if task_id is not None else None
        if task_id is not None and (not task or task.squad != member.squad):
            raise ToolError(f"No task #{task_id} in squad {member.squad}. `tasks` lists them.")
        try:
            answer = await self.router.ask(member.squad, bot, member.name, prompt, T.ask_timeout, task)
        except Exception as e:
            raise ToolError(f"{bot} couldn't answer: {e}") from e
        if answer is None:
            return (f"{bot} is still working on it after {int(T.ask_timeout // 60)} minutes. Its answer will be "
                    f"posted in the question's thread, starting with @{member.name}, when it's ready.")
        return f"{bot} answers:\n\n{answer}"

    async def assign(self, member: Bot, bot: str, task_id: int, brief: str) -> str:
        self._captain(member)
        bot = self._crewmate(member, bot)
        task = self.registry.task(task_id)
        if not task or task.squad != member.squad:
            raise ToolError(f"No task #{task_id} in squad {member.squad}. `tasks` lists them.")
        return await self.task_update(member, task_id, "assigned", note=brief, owner=bot)

    async def cancel(self, member: Bot, bot: str, reason: str | None = None) -> str:
        room = self._captain(member)
        bot = self._crewmate(member, bot)
        stopped = await self.router.stop(member.squad, bot)
        await self.matrix.notice(room, f"⏹️ {member.name} stopped {bot}'s work" + (f": {reason}" if reason else "."))
        return f"Stopped {bot}'s work ({stopped} turn(s) or queued messages)." if stopped else \
            f"{bot} had nothing running; nothing to stop."

    async def request_member(self, member: Bot, role: str, why: str) -> str:
        self._captain(member)
        role = re.sub(r"[^\w .,/+-]", "", role)[:T.max_role].strip() or "member"
        owner = self._owner(member.squad)
        control = self.matrix.control_room_of(owner)
        if not control:
            raise ToolError("The control room isn't ready.")
        user = self._user(member.squad)
        # Remembered for Needs you until a bot joins the squad or the user dismisses it.
        self.registry.set(f"{REQUEST}{member.squad}:{time.time():.3f}", json.dumps(
            {"bot": member.name, "role": role, "why": why[:T.request_why], "at": time.time()}))
        self.on_change()
        await self.matrix.notice(control, (
            f"@{user} 🙋 **{member.name}**, captain of **{member.squad}**, asks for a new bot: "
            f"**{role}**.\n\nWhy: {why}\n\nTo add one: `bot add {member.squad} <name> agent=… role=\"{role}\"` "
            f"(or copy one from another squad: `bot copy <squad> <bot> {member.squad}`)."),
            mention=owner)
        return "Asked the user in the control room. They decide; carry on with the squad you have."

    # liaison

    def _liaison(self):
        if not self.liaison:
            raise ToolError("Liaison isn't running here.")
        return self.liaison

    def squads(self, member: Bot) -> str:
        self._captain(member)
        rows = self._liaison().directory(member.squad)
        if not rows:
            return "There are no other squads."
        lines = []
        for squad, link in rows:
            captain = self.registry.captain(squad.name)
            state = ("linked: `liaise` talks to its captain" if link and link.state == "open"
                     else "link closed by the user" if link else "not linked")
            lines.append(f"- {squad.name}" + (f": {squad.about}" if squad.about else "")
                         + (f" · captain {captain.name}" if captain else " · no captain") + f" · {state}")
        return "Other squads:\n" + "\n".join(lines)

    async def request_liaison(self, member: Bot, squad: str, why: str) -> str:
        self._captain(member)
        other = squad.strip().lstrip("@").lower()
        rows = {p.name: link for p, link in self._liaison().directory(member.squad)}
        if other not in rows:
            raise ToolError(f"No squad called `{other}`: `squads` lists the others.")
        if rows[other] and rows[other].state == "open":
            raise ToolError(f"{member.squad} and {other} are linked already: use `liaise`.")
        owner = self._owner(member.squad)
        control = self.matrix.control_room_of(owner)
        if not control:
            raise ToolError("The control room isn't ready.")
        user = self._user(member.squad)
        await self.matrix.notice(control, (
            f"@{user} 🔗 **{member.name}**, captain of **{member.squad}**, asks to link it with **{other}**, so "
            f"the two captains can talk.\n\nWhy: {why[:T.request_why]}\n\nTo link them: "
            f"`liaison open {member.squad} {other}`."), mention=owner)
        return "Asked the user in the control room. They decide; carry on meanwhile."

    async def liaise(self, member: Bot, squad: str, text: str, thread: str | None = None,
                     replies: int | None = None, reason: str | None = None, end: str | None = None) -> str:
        self._captain(member)
        try:
            link = self._liaison().open_link(member.squad, squad)
        except UserError as e:
            raise ToolError(str(e)) from None
        other = link.other(member.squad)
        if not self.registry.captain(other):  # nobody there would read it
            raise ToolError(f"{other} has no captain right now, so nobody there would read this. Carry on without "
                            "it, or tell the user.")
        if not text.strip():
            raise ToolError("Empty message.")
        c = self.registry.conversation_in(thread) if thread else None
        if thread and (not c or c.room_id != link.room_id):
            raise ToolError(f"Thread {thread} isn't a conversation of the liaison room with {other}: leave `thread` "
                            "out to start one.")
        if not (c and c.state == "open") and other not in addressed(text)[0]:
            text = f"@{other} " + text  # asking the other squad: it starts with its name
        text, said = self._conversation_marks(member, text, thread, replies, reason, end, link.room_id, link)
        said += self._waits(member, link.room_id, text, thread)
        event = await self.router._post(member.squad, member.name, link.room_id, thread, None, text)
        if not event:
            raise ToolError("Matrix refused the message.")
        return f"Posted ({event}) in the liaison room with {other}" + (f", thread {thread}." if thread else ".") + said

    async def release_tasks(self, squad_name: str, bot: str) -> None:
        """A bot left the squad: its unfinished tasks are open again, for the captain to give out."""
        squad = self.registry.squad(squad_name)
        if not squad or not squad.room_id:
            return
        released = [t for t in self.registry.tasks(squad_name, OPEN_STATES) if t.owner == bot]
        for task in released:
            task.owner, task.state, task.note = None, "open", f"{bot} left the squad"
            self.registry.update_task(task)
            if task.thread:
                await self.matrix.edit_notice(squad.room_id, task.thread, self._root_text(task))
                await self.matrix.notice(squad.room_id, f"{bot} left the squad, so task #{task.id} is open "
                                         "again.", thread=task.thread)
        if released:
            await self.update_board(squad_name)

    @staticmethod
    def _nudge_text(task: Task, bot: str, since: str | None = None) -> str:
        when = f"since {since}" if since else "for a while"
        if task.state == "review":
            return (f"@{bot} task #{task.id} ({task.title}) has waited for your review {when}; "
                    f"{task.owner or 'its owner'}'s report is in its thread. Review it: `done`, or back to "
                    "`working` with what's missing.")
        return (f"@{bot} task #{task.id} ({task.title}) is still `{task.state}`, and nothing has moved it {when}. "
                "Where is it? Carry on, or move it to `blocked` with what you need.")

    async def remind(self, task: Task, bot: str, since: str | None = None) -> None:
        """Squads' own nudge to a bot a task waits on: once, before the task is listed under Worth a look."""
        squad = self.registry.squad(task.squad)
        if not squad or not squad.room_id:
            return
        event = await self.matrix.notice(squad.room_id, f"⏰ Squads reminded {bot} about task #{task.id}.",
                                         thread=task.thread)
        self.router.deliver(task.squad, bot, Incoming("squads", self._nudge_text(task, bot, since), event,
                                                        task.thread))

    async def user_task(self, squad_name: str, task_id: int, action: str, owner: str | None = None) -> str:
        """The user's actions on a task (the page): `cancel`, `assign` to a bot, which is asked at once, or
        `nudge` its owner about a task nothing has moved for a while (Needs you)."""
        squad = self.registry.squad(squad_name)
        task = self.registry.task(task_id)
        if not squad or not squad.room_id or not task or task.squad != squad_name:
            raise ToolError(f"No task #{task_id} in squad {squad_name}.")
        user = self._user(squad_name)
        if task.state in ("done", "cancelled"):
            raise ToolError(f"Task #{task.id} is {task.state} already.")
        self.router.governor.user_active(squad_name)
        if action == "cancel":
            task.state, task.note = "cancelled", f"cancelled by {user}"
            text = f"✖️ {user} cancelled task #{task.id}." + (f" @{task.owner}, stop working on it." if task.owner else "")
        elif action == "assign":
            owner = (owner or "").lstrip("@").lower()
            if not self.registry.bot(squad_name, owner):
                raise ToolError(f"{owner or 'Nobody'} isn't in this squad.")
            task.owner, task.state, task.note = owner, "assigned", f"given to {owner} by {user}"
            text = f"{user} gave task #{task.id} to {owner}."
        elif action == "nudge":
            bot = task.created_by if task.state == "review" else task.owner  # a review waits on its giver
            if not bot or not self.registry.bot(squad_name, bot):
                raise ToolError(f"Task #{task.id} has nobody to ask.")
            event = await self.matrix.notice(squad.room_id, f"{user} asked {bot} about task #{task.id}.",
                                             thread=task.thread)
            self.router.deliver(squad_name, bot, Incoming(user, self._nudge_text(task, bot), event, task.thread,
                                                            from_user=True))
            return f"Asked {bot} about task #{task.id}."
        else:
            raise ToolError(f"Unknown task action {action}.")
        self.registry.update_task(task)
        if task.thread:
            await self.matrix.edit_notice(squad.room_id, task.thread, self._root_text(task))
        event = await self.matrix.notice(squad.room_id, text, thread=task.thread)
        await self.update_board(squad_name)
        if action == "assign":
            self.router.deliver(squad_name, owner, Incoming(
                user, f"@{owner} you now own task #{task.id}: {task.title}. Its thread has the details; "
                      "move it to `working` when you start.", event, task.thread, from_user=True))
        elif action == "cancel":  # the notice is Squads', which wakes nobody: its owner is told
            await self.router.task_ended(task)
            if task.owner and self.registry.bot(squad_name, task.owner):
                self.router.deliver(squad_name, task.owner, Incoming(
                    user, f"@{task.owner} {user} cancelled task #{task.id} ({task.title}): stop working on it.",
                    event, task.thread, from_user=True))
        return text

    # the task board

    async def update_board(self, squad_name: str) -> None:
        """Keep one pinned message per squad room listing the open tasks, edited on every change."""
        lock = self._board_locks.setdefault(squad_name, asyncio.Lock())
        async with lock:  # parallel task calls would otherwise make two boards, or land edits out of order
            await self._update_board(squad_name)

    async def _update_board(self, squad_name: str) -> None:
        squad = self.registry.squad(squad_name)
        if not squad or not squad.room_id:
            return
        tasks = self.registry.tasks(squad_name, OPEN_STATES)
        done = len(self.registry.tasks(squad_name, ("done",)))
        lines = [f"📌 **Task board · {squad_name}**", ""]
        lines += [f"- {t.line()}" for t in tasks] or ["_No open tasks._"]
        if done:
            lines += ["", f"_{done} done._"]
        text = "\n".join(lines)
        key = BOARD + squad_name
        event = self.registry.get(key)
        try:
            if event:
                await self.matrix.edit_notice(squad.room_id, event, text)
            else:
                event = await self.matrix.notice(squad.room_id, text)
                self.registry.set(key, event)
                await self.matrix.pin(squad.room_id, event)
        except Exception as e:  # the board is a convenience: never fail a tool for it
            log.warning("task board of %s: %s", squad_name, e)
        self.on_change()

    def _root_text(self, task: Task) -> str:
        icon = {"done": "✅", "blocked": "⛔", "review": "👀", "cancelled": "✖️"}.get(task.state, "📋")
        owner = f" · {task.owner}" if task.owner else ""
        note = f"\n\n{task.note}" if task.note and task.state in ("done", "blocked", "cancelled") else ""
        return f"{icon} **Task #{task.id}: {task.title}** · {task.state}{owner} · by {task.created_by}{note}"


def build_server(tools: SquadTools):
    """The MCP server: the tools above, for the member whose token comes with the call."""
    server = MCPServer("squads", instructions=(
        "Squads: the chat where you work with the other bots of your squad and the user. "
        "These tools act in your squad's room, as you."))

    async def run(fn, ctx: Context, *args) -> str:
        return await _call(tools, fn, ctx, *args)

    @server.tool()
    async def members(ctx: Context) -> str:
        """Who is in your squad: each bot's role, agent and what it's good at, and the user's name."""
        return await run(tools.members, ctx)

    @server.tool()
    async def read(ctx: Context,
                   thread: Annotated[str | None, Field(description="A thread's root event id; omit for the squad room")] = None,
                   limit: Annotated[int | None, Field(description=f"How many messages, 1-{T.max_read}; {T.read_default} if omitted")] = None) -> str:
        """Read the latest messages in the squad room, or in one thread, oldest first. Each line starts
        with the message's event id; a message that starts a thread can be read with `thread` set to its id.
        You can read the threads you're part of (you posted or were named there, or it's your task);
        captains can read every thread."""
        return await run(tools.read, ctx, thread, limit)

    @server.tool()
    async def post(ctx: Context,
                   text: Annotated[str, Field(description="Markdown. Start with @names to ask those members something")],
                   thread: Annotated[str | None, Field(description="A thread's root event id; omit for the squad room")] = None,
                   room: Annotated[str | None, Field(description='"squad": the squad room; "direct": your direct chat with the user. Omit for where your turn answers')] = None,
                   replies: Annotated[int | None, Field(description=f"Opening a conversation (the message asks other bots): the most messages it may take after this one. {T.talk_default} by default; fewer is better (1 for a plain question); above {T.talk_default} needs `reason`; at most {T.talk_cap} ({T.talk_captain_cap} for the captain)")] = None,
                   reason: Annotated[str | None, Field(description=f"Why `replies` is above {T.talk_default}, or (end=\"extend\") what one more exchange will settle")] = None,
                   end: Annotated[str | None, Field(description=f'In a conversation: "close" (the text is its summary: what was agreed, what\'s left, who acts next), "extend" ({T.talk_extend} more messages, once per bot, with `reason`), or "ask_user" (the text says what you need from the user). Its last message must choose one')] = None) -> str:
        """Post a message as you, now, in the middle of your turn: progress, a question, or a request to
        another member. Your final answer is posted for you anyway, so don't repeat it here. It goes where
        your turn answers, unless you name a thread or a room: "squad" for the squad room (to ask members,
        or for news the team should know), "direct" for your direct chat with the user (to report back
        there on something they asked you in it).
        Asking other bots opens a conversation with a budget of messages (`replies`); in one, close it as
        soon as it's settled (`end`)."""
        return await run(tools.post, ctx, text, thread, room, replies, reason, end)

    @server.tool()
    async def post_file(ctx: Context,
                        path: Annotated[str, Field(description="The file: in your workspace (a path relative to it is fine), your extra folders, or the squad's files folder")],
                        caption: Annotated[str | None, Field(description="Text shown with it (Markdown)")] = None,
                        thread: Annotated[str | None, Field(description="A thread's root event id; omit for the squad room")] = None) -> str:
        """Post a file as you: an image shows in the chat, anything else as a download. For charts,
        screenshots, reports or patches the user should see. It doesn't ask anyone anything: to ask a
        member about it, `post` a message naming them and the file's path."""
        return await run(tools.post_file, ctx, path, caption, thread)

    @server.tool()
    async def task(ctx: Context,
                   title: Annotated[str, Field(description="Short: what is to be done")],
                   brief: Annotated[str | None, Field(description="Details, posted in the task's thread")] = None,
                   owner: Annotated[str | None, Field(description="The member who should do it; they are asked at once")] = None,
                   replies: Annotated[int | None, Field(description=f"With an owner: the most messages the task thread's conversation may take after the brief. {T.talk_default} by default; above {T.talk_default} needs `reason`; at most {T.talk_cap} ({T.talk_captain_cap} for the captain). Moving the task through its states never counts")] = None,
                   reason: Annotated[str | None, Field(description=f"Why `replies` is above {T.talk_default}")] = None) -> str:
        """Open a task: a message in the squad room that starts a thread for the work. With an owner, the
        task is `assigned`, and the brief, to the owner in the thread, opens its conversation."""
        return await run(tools.task, ctx, title, brief, owner, replies, reason)

    @server.tool()
    async def task_update(ctx: Context,
                          task_id: Annotated[int, Field(description="The task's number")],
                          state: Annotated[str, Field(description="open, assigned, working, review, done or blocked")],
                          note: Annotated[str | None, Field(description="What changed: the result, or what blocks it")] = None,
                          owner: Annotated[str | None, Field(description="Hand the task to this member")] = None) -> str:
        """Move a task to a new state, with a note in its thread. Moving it to review, done or blocked
        tells whoever opened it; giving it an owner asks that member."""
        return await run(tools.task_update, ctx, task_id, state, note, owner)

    @server.tool()
    async def share(ctx: Context,
                    title: Annotated[str, Field(description="The document's title")],
                    text: Annotated[str, Field(description="The whole document, in Markdown")],
                    doc: Annotated[int | None, Field(description="A document's number, to add a version to it; the same title does too")] = None,
                    note: Annotated[str | None, Field(description="For a new version: what changed, in a line")] = None,
                    thread: Annotated[str | None, Field(description="A thread's root event id; omit for where your turn answers")] = None) -> str:
        """Share a document for the user to read and comment on: a plan, a design, a report, anything
        longer than a screen. A card in the chat links to it on the Squads page, where the user comments
        on parts of it or approves it; their comments reach you as messages. Share it again with the
        same title for a new version: they see what changed."""
        return await run(tools.share, ctx, title, text, doc, note, thread)

    @server.tool()
    async def choose(ctx: Context,
                     question: Annotated[str, Field(description="The question, for the user")],
                     options: Annotated[list[str], Field(description=f"2 to {T.max_options} answers to pick from, short")],
                     multi: Annotated[bool, Field(description="They may pick more than one")] = False,
                     thread: Annotated[str | None, Field(description="A thread's root event id; omit for where your turn answers")] = None) -> str:
        """Ask the user a question with options, as a poll in the room, and wait for their answer (for a
        while: your instructions say how long; a later answer reaches you as a message). Use it whenever you need the user to
        decide; never your own question tools, which nobody sees here."""
        return await run(tools.choose, ctx, question, options, multi, thread)

    @server.tool()
    async def wake(ctx: Context,
                   note: Annotated[str, Field(description="What to do then: you get only this note, so make it say enough")],
                   after: Annotated[str | None, Field(description="In how long: 20m, 2h, 1h30m, 1d")] = None,
                   at: Annotated[str | None, Field(description="At a local time: 15:00 (the next one), or 2026-12-15 09:00")] = None,
                   every: Annotated[str | None, Field(description="Again every…: 1h, 1d (at least 5m). Alone, the first is one interval from now")] = None,
                   until: Annotated[str | None, Field(description="For a recurring one: stop after this time, or after this long (8h)")] = None,
                   thread: Annotated[str | None, Field(description="A thread's root event id to answer in; omit for the squad room")] = None) -> str:
        """Have Squads give you a turn later, with a note: to check on a long job, follow up, or do
        something on a schedule. Use this for anything later or recurring: your own timers, cron and
        background loops end when your turn ends. Then end your turn; don't wait."""
        return await run(tools.wake, ctx, note, after, at, every, until, thread)

    @server.tool()
    async def wakes(ctx: Context) -> str:
        """List your wakes: when each goes off next, how often, and its note."""
        return await run(tools.wakes, ctx)

    @server.tool()
    async def wake_cancel(ctx: Context,
                          wake_id: Annotated[int, Field(description="The wake's number")]) -> str:
        """Cancel one of your wakes (a captain may cancel any member's)."""
        return await run(tools.wake_cancel, ctx, wake_id)

    @server.tool()
    async def tasks(ctx: Context,
                    all: Annotated[bool, Field(description="Include done tasks")] = False) -> str:
        """List your squad's tasks, with their state, owner and thread."""
        return await run(tools.tasks, ctx, all)

    return server


def build_gate_server(tools: SquadTools):
    """The gate MCP: Claude's permission prompt tool, for Claude bots only."""
    server = MCPServer("gate", instructions="Claude Code's permission prompts, for Squads. Not for you to call.")

    # Text only: Claude reads a structured result ({"result": "…"}, which MCP adds for a `str` tool)
    # instead of the text, and then finds no decision in it ("…returned an invalid result").
    @server.tool(structured_output=False)
    async def approve(ctx: Context, tool_name: str, input: dict, tool_use_id: str | None = None) -> str:
        """Not for you to call: Claude Code uses it to ask the user before a tool runs."""
        try:
            result = await _call(tools, tools.approve, ctx, tool_name, input)  # tool_use_id: the schema's only
        except Exception as e:  # Squads failed (Matrix refused the poll, say): a clear no, not "invalid result"
            log.exception("approval of %s failed", tool_name)
            result = f"Squads couldn't ask the user ({e or type(e).__name__}), so it isn't allowed. Try again later."
        try:
            if isinstance(json.loads(result), dict):
                return result
        except ValueError:
            pass
        return json.dumps({"behavior": "deny", "message": result})  # an error from Squads: no, and why

    return server


def request_text(tool_name: str, tool_input: dict) -> str:
    """What an approval poll asks, in a line or a few."""
    get = tool_input.get
    if tool_name == "Bash":
        what = f"May I run this command?\n{get('command') or ''}"
        if get("description"):
            what += f"\n({get('description')})"
    elif tool_name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        what = f"May I {'write' if tool_name == 'Write' else 'edit'} {get('file_path') or get('notebook_path') or 'a file'}?"
    elif tool_name == "WebFetch":
        what = f"May I fetch {get('url') or 'a page'}?"
    elif tool_name == "WebSearch":
        what = f"May I search the web for: {get('query') or ''}?"
    else:
        name = tool_name.removeprefix("mcp__").replace("__", ".")
        what = f"May I use {name}?\n{json.dumps(tool_input, ensure_ascii=False)[:T.approval_detail]}"
    return what



def build_crew_server(tools: SquadTools):
    """The crew MCP: the captain's tools. Same tokens as the Squads MCP; only captains get its URL."""
    server = MCPServer("crew", instructions=(
        "Crew tools for the captain of a Squads squad: delegate to members, and manage the squad."))

    @server.tool()
    async def ask(ctx: Context,
                  bot: Annotated[str, Field(description="The member to ask")],
                  prompt: Annotated[str, Field(description="The question, with what they need to answer it")],
                  task_id: Annotated[int | None, Field(description="The task it's about, if any: it's recorded in that task's thread")] = None) -> str:
        """Ask a member a short question privately, and get the answer within your turn. It runs one
        turn of theirs, so use it for quick questions and reviews; give real work out with tasks.
        Private means other members don't see it: the question and answer are recorded in the squad room
        for the user (as a conversation of one message), and wake nobody."""
        return await _call(tools, tools.ask, ctx, bot, prompt, task_id)

    @server.tool()
    async def assign(ctx: Context,
                     bot: Annotated[str, Field(description="The member to give it to")],
                     task_id: Annotated[int, Field(description="The task's number")],
                     brief: Annotated[str, Field(description="What to do, and what done looks like")]) -> str:
        """Give an existing task to a member: it becomes `assigned`, and they get the brief in its thread.
        (To open a new task and give it out at once, use `task` with an owner.)"""
        return await _call(tools, tools.assign, ctx, bot, task_id, brief)

    @server.tool()
    async def cancel(ctx: Context,
                     bot: Annotated[str, Field(description="The member to stop")],
                     reason: Annotated[str | None, Field(description="Why, shown in the squad room")] = None) -> str:
        """Stop what a member is doing: its running turn and its queued messages."""
        return await _call(tools, tools.cancel, ctx, bot, reason)

    @server.tool()
    async def request_member(ctx: Context,
                             role: Annotated[str, Field(description="The role you need, e.g. 'frontend developer'")],
                             why: Annotated[str, Field(description="What the squad can't do without it")]) -> str:
        """Ask the user to add a member with this role to the squad. The user decides."""
        return await _call(tools, tools.request_member, ctx, role, why)

    @server.tool()
    async def squads(ctx: Context) -> str:
        """The user's other squads: what each is for, its captain, and whether it's linked with yours.
        Linked squads' captains talk in a liaison room (`liaise`)."""
        return await _call(tools, tools.squads, ctx)

    @server.tool()
    async def request_liaison(ctx: Context,
                              squad: Annotated[str, Field(description="The other squad")],
                              why: Annotated[str, Field(description="What the two squads need to settle together")]) -> str:
        """Ask the user to link your squad with another, so you and its captain can talk. The user decides."""
        return await _call(tools, tools.request_liaison, ctx, squad, why)

    @server.tool()
    async def liaise(ctx: Context,
                     squad: Annotated[str, Field(description="The linked squad whose captain you talk to")],
                     text: Annotated[str, Field(description="Your message. It starts with @<squad> (added if missing) when it asks")],
                     thread: Annotated[str | None, Field(description="A liaison-room thread to answer in; leave out to start a conversation")] = None,
                     replies: Annotated[int | None, Field(description="Opening a conversation: the most messages it may take after this one")] = None,
                     reason: Annotated[str | None, Field(description="Why more replies than the default, or what an extension settles")] = None,
                     end: Annotated[str | None, Field(description='In an open conversation: "close", "extend" or "ask_user"')] = None) -> str:
        """Talk to a linked squad's captain, in your two squads' liaison room (the user reads it). The
        conversation rules apply as in your squad room: a budget to open (`replies`), then close it with a
        summary. Send conclusions, interfaces and paths both squads can read; never secrets. Work for the
        other squad becomes a task there, given by its own captain."""
        return await _call(tools, tools.liaise, ctx, squad, text, thread, replies, reason, end)

    return server


async def _call(tools: SquadTools, fn, ctx: Context, *args) -> str:
    auth = (ctx.headers or {}).get("authorization", "")
    member = tools.registry.bot_by_token(auth.removeprefix("Bearer ").strip()) if auth else None
    if not member:
        return "Error: unknown Squads token."

    async def call():
        result = fn(member, *args)
        return await result if asyncio.iscoroutine(result) else result

    work = asyncio.ensure_future(call())
    try:
        request = ctx.request_context.request
    except Exception:
        request = None
    try:
        while not work.done():
            await asyncio.wait([work], timeout=T.disconnect_check)
            if not work.done() and request is not None and await request.is_disconnected():
                # The agent's client gave up (its tool timeout): stop here. A cancelled `ask`
                # posts its answer in the squad room instead.
                log.info("%s/%s: %s abandoned by its caller", member.squad, member.name, fn.__name__)
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work
                return "Error: the call was abandoned."
        result = work.result()
        log.info("%s/%s: %s", member.squad, member.name, fn.__name__)
        return result
    except ToolError as e:
        return f"Error: {e}"
    finally:
        if not work.done():
            work.cancel()


def build_app(tools: SquadTools, host: str):
    """The three servers in one ASGI app: /mcp for every bot, /crew for captains, /gate for Claude bots'
    permission prompts. Unknown tokens get 401."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse

    logging.getLogger("mcp").setLevel(logging.WARNING)  # it logs every stateless call at INFO
    apps = [build_server(tools).streamable_http_app(stateless_http=True, json_response=True, host=host),
            build_crew_server(tools).streamable_http_app(streamable_http_path="/crew", stateless_http=True,
                                                         json_response=True, host=host),
            build_gate_server(tools).streamable_http_app(streamable_http_path="/gate", stateless_http=True,
                                                         json_response=True, host=host)]

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with contextlib.AsyncExitStack() as stack:
            for app in apps:
                await stack.enter_async_context(app.router.lifespan_context(app))
            yield

    inner = Starlette(routes=[route for app in apps for route in app.routes], lifespan=lifespan)

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            token = headers.get(b"authorization", b"").decode().removeprefix("Bearer ").strip()
            member = tools.registry.bot_by_token(token) if token else None
            if not member or (scope["path"].rstrip("/") == "/crew" and not member.captain):
                await JSONResponse({"error": "unknown Squads token"}, status_code=401)(scope, receive, send)
                return
        await inner(scope, receive, send)

    return guarded


async def serve_app(app, host: str, port: int, stop: asyncio.Event) -> None:
    """Run an ASGI app with uvicorn, inside Squads core's event loop, until `stop` is set."""
    import uvicorn

    class Server(uvicorn.Server):
        def capture_signals(self):  # Squads core handles signals itself
            return contextlib.nullcontext()

    server = Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                   access_log=False, lifespan="on", timeout_graceful_shutdown=T.server_grace))
    running = asyncio.create_task(server.serve())
    done, _ = await asyncio.wait([running, asyncio.create_task(stop.wait())], return_when=asyncio.FIRST_COMPLETED)
    if running not in done:
        server.should_exit = True
    await running
