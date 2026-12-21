"""The Matrix side of Squads core: the appservice, the control room, squad rooms and bot accounts."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable

from mautrix.api import Method, Path
from mautrix.appservice import AppService, IntentAPI
from mautrix.appservice.state_store.file import FileASStateStore
from mautrix.errors import MatrixRequestError
from mautrix.types import (
    Event,
    EventType,
    MessageEvent,
    MessageType,
    PowerLevelStateEventContent,
    RelationType,
    RoomCreatePreset,
    StateEvent,
)

from . import markdown
from .config import Config
from .mxids import localpart
from .polls import RESPONSES as POLL_RESPONSES
from .registry import Registry
from .tuning import T

NOT_FOR_BOTS = "squads.not_for_bots"  # in a notice's content: the bots' `read` leaves it out

log = logging.getLogger("squads.matrix")

CONTROL_ALIAS = "squads-control"


async def _maybe_await(value):
    if inspect.isawaitable(value):
        await value


class Matrix:
    """Implements service.MatrixOps on top of a mautrix AppService."""

    def __init__(self, config: Config, registry: Registry):
        self.config = config
        self.registry = registry
        config.data_path.mkdir(parents=True, exist_ok=True)
        self.state_store = FileASStateStore(config.data_path / "matrix-state.json", binary=False)
        self.appservice = AppService(
            server=config.homeserver,
            domain=config.server_name,
            as_token=config.as_token,
            hs_token=config.hs_token,
            bot_localpart=config.bot_localpart,
            id="squads",
            state_store=self.state_store,
            log="squads.appservice",
        )
        self.on_control: Callable[[str, str], Awaitable[str]] | None = None  # (text, account)
        self.on_room_message: Callable[[MessageEvent], Awaitable[None]] | None = None
        self.on_poll_vote: Callable[[dict], Awaitable[None]] | None = None  # votes on the bots' polls
        # a message deleted: (room, who deleted it, the message)
        self.on_redaction: Callable[[str, str, str], Awaitable[None]] | None = None
        self.appservice.matrix_event_handler(self._on_event)

    @property
    def bot(self) -> IntentAPI:
        return self.appservice.intent

    @property
    def control_room(self) -> str | None:
        """The admin's control room: plan alerts go there."""
        return self.control_room_of(self.config.admin)

    def control_room_of(self, mxid: str) -> str | None:
        account = self.registry.account(mxid)
        return account.control_room if account else None

    # lifecycle

    async def start(self) -> None:
        await _maybe_await(self.state_store.open())
        await self.appservice.start(self.config.listen_host, self.config.listen_port)
        await self.bot.ensure_registered()
        try:
            await self.bot.set_displayname("Squads")
        except MatrixRequestError as e:
            log.warning("couldn't set the Squads display name: %s", e)
        for account in self.registry.accounts():
            if not account.suspended_at:
                await self.ensure_control_room(account.mxid)
        await self.join_invited()
        for squad in self.registry.squads():  # each squad's space stays Squads' to list rooms in
            if squad.space_id:
                try:
                    await self.lock_space(squad.space_id)
                except MatrixRequestError as e:
                    log.warning("couldn't keep rooms out of %s's space: %s", squad.name, e)
        self.appservice.ready = True
        log.info("ready: control room %s", self.control_room)

    async def stop(self) -> None:
        await self.appservice.stop()
        await _maybe_await(self.state_store.close())

    async def ensure_control_room(self, mxid: str) -> str:
        """An account's own control room: made if missing, with the account invited."""
        account = self.registry.account(mxid)
        if account is None:
            raise ValueError(f"{mxid} isn't a Squads account")
        alias = CONTROL_ALIAS if mxid == self.config.admin else f"{CONTROL_ALIAS}-{localpart(mxid)}"
        room = account.control_room
        if room:
            try:
                await self.bot.get_state_event(room, EventType.ROOM_CREATE)
                await self._invite(room, mxid)
                await self._ensure_alias(room, alias)
                return room
            except MatrixRequestError as e:
                if e.errcode not in ("M_NOT_FOUND", "M_FORBIDDEN"):
                    raise  # Tuwunel starting up, or a passing error: fail the start, systemd retries
                log.warning("control room %s is gone (%s); creating a new one", room, e)
        room = await self._create_room(name="Squads control", topic="Type `help` for the commands.",
                                       alias=alias, user=mxid)
        account.control_room = room
        self.registry.save_account(account)
        await self.notice(room, "Welcome to **Squads**. This is your control room: open squads and add "
                                "their bots here, or use the Squads page. Type `help`.")
        return room

    # rooms

    async def _create_room(self, name: str, topic: str | None = None, alias: str | None = None,
                           space: bool = False, initial_state: list | None = None, user: str | None = None,
                           user_level: int = 100) -> str:
        user = user or self.config.admin  # whose room it is
        kwargs = dict(
            name=name,
            topic=topic,
            preset=RoomCreatePreset.PRIVATE,
            invitees=[user],
            # The creator (the Squads account) already has full power; in room version 12 and
            # later it must not be listed. The user gets the highest ordinary level.
            power_level_override={"users": {user: user_level}},
            initial_state=initial_state or [],
        )
        if space:
            kwargs["creation_content"] = {"type": "m.space"}
        room = None
        if alias:
            try:
                room = await self.bot.create_room(alias_localpart=alias, **kwargs)
            except MatrixRequestError as e:
                log.warning("couldn't take #%s (%s); creating the room without it", alias, e)
        room = room or await self.bot.create_room(**kwargs)
        await self.join_for(room, user)
        return room

    # joining for the user

    async def join_for(self, room_id: str, mxid: str, direct_with: str | None = None) -> bool:
        """Join a room Squads made, as the account it invited, if Squads joins for it (`join_for`): the
        invite needs no accepting. `direct_with`: the bot of a direct chat, recorded in the account's
        `m.direct` as accepting it in Element would, so Element lists it under People. False: the
        invite stays, to accept by hand."""
        if mxid not in self.config.join_for:
            return False
        user = self.appservice.intent.user(mxid)
        try:
            await user.join_room(room_id, max_retries=0)
        except MatrixRequestError as e:
            log.warning("couldn't join %s for %s (the invite stays): %s", room_id, mxid, e)
            return False
        if direct_with:
            try:
                try:
                    direct = dict(await user.get_account_data(EventType.DIRECT) or {})
                except MatrixRequestError:
                    direct = {}
                rooms = list(direct.get(direct_with) or [])
                if room_id not in rooms:
                    direct[direct_with] = rooms + [room_id]
                    await user.set_account_data(EventType.DIRECT, direct)
            except MatrixRequestError as e:  # only where Element lists it
                log.info("couldn't mark %s as a direct chat for %s: %s", room_id, mxid, e)
        return True

    async def join_invited(self) -> int:
        """At start: join the rooms of Squads' that an account it joins for is still only invited to
        (an invite never accepted, or a join that failed). Rooms it left stay left."""
        joined = 0
        for mxid in self.config.join_for:
            account = self.registry.account(mxid)
            rooms = [(account.control_room, None)] if account and account.control_room else []
            for squad in self.registry.squads():
                if self.config.owner_of(squad) != mxid:
                    continue
                rooms += [(squad.space_id, None), (squad.room_id, None)]
                rooms += [(b.dm_room, b.mxid) for b in self.registry.bots(squad.name) if b.dm_room]
            mine = {p.name for p in self.registry.squads() if self.config.owner_of(p) == mxid}
            rooms += [(k.room_id, None) for k in self.registry.links()  # liaison rooms too
                      if k.a in mine and k.b in mine]
            for room, bot in rooms:
                if not room:
                    continue
                try:
                    member = await self.bot.get_state_event(room, EventType.ROOM_MEMBER, state_key=mxid)
                except MatrixRequestError:
                    continue
                state = member.get("membership") if isinstance(member, dict) else getattr(member, "membership", None)
                if getattr(state, "value", state) == "invite" and await self.join_for(room, mxid, direct_with=bot):
                    joined += 1
        if joined:
            log.info("joined %d room(s) the user was invited to", joined)
        return joined

    async def _ensure_alias(self, room_id: str, alias: str) -> None:
        try:
            await self.bot.resolve_room_alias(f"#{alias}:{self.config.server_name}")
        except MatrixRequestError:
            try:
                await self.bot.add_room_alias(room_id, alias)
                await self.bot.send_state_event(
                    room_id, EventType.ROOM_CANONICAL_ALIAS,
                    {"alias": f"#{alias}:{self.config.server_name}"})
            except MatrixRequestError as e:
                log.warning("couldn't set #%s: %s", alias, e)

    async def _invite(self, room_id: str, mxid: str) -> None:
        members = await self.bot.get_joined_members(room_id)
        if mxid not in members:
            try:
                await self.bot.invite_user(room_id, mxid)
            except MatrixRequestError as e:
                log.info("invite of %s to %s: %s", mxid, room_id, e)
            await self.join_for(room_id, mxid)

    async def create_squad_rooms(self, name: str, about: str | None, owner: str | None = None,
                                   label: str | None = None) -> tuple[str, str]:
        """A squad's space and room: addressed by its lowercase name, shown as `label`."""
        server = self.config.server_name
        shown = label or name
        space = await self._create_room(name=shown, topic=about, alias=f"{name}", space=True, user=owner)
        room = None
        try:
            room = await self._create_room(
                name=f"{shown} · squad", topic=about, alias=f"{name}-squad", user=owner,
                initial_state=[{"type": str(EventType.SPACE_PARENT), "state_key": space,
                                "content": {"via": [server], "canonical": True}}],
            )
            await self.bot.send_state_event(space, EventType.SPACE_CHILD,
                                            {"via": [server], "suggested": True}, state_key=room)
        except Exception:  # nothing half made stays behind holding the squad's addresses
            await self.remove_rooms([r for r in (room, space) if r], name, owner or self.config.admin)
            raise
        try:
            await self.lock_space(space)
        except MatrixRequestError as e:  # e.g. a room version where Squads isn't above the user
            log.warning("couldn't keep other rooms out of %s's space: %s", name, e)
        return space, room

    async def create_link_room(self, name: str, topic: str, user: str, captains: list[str],
                               spaces: list[str]) -> str:
        """A liaison room: the user and two squads' captains, shown in both squads' spaces. The user
        has power 50, so closing the link (read-only: `set_read_only`) stops everyone but Squads."""
        room = await self._create_room(name=name, topic=topic, user=user, user_level=50)
        for mxid in captains:
            try:
                await self.join(mxid, room)
            except Exception as e:  # the link works; the captain joins when it next posts
                log.warning("%s couldn't join the liaison room %s: %s", mxid, room, e)
        for space in spaces:
            await self.show_in_space(space, room)
        return room

    async def show_in_space(self, space: str, room: str, shown: bool = True) -> None:
        """List a room in a squad's space (Squads alone may), or take it out."""
        try:
            await self.bot.send_state_event(space, EventType.SPACE_CHILD,
                                            {"via": [self.config.server_name]} if shown else {}, state_key=room)
        except MatrixRequestError as e:  # only where Element lists it
            log.warning("couldn't %s %s in the space %s: %s", "list" if shown else "unlist", room, space, e)

    async def lock_space(self, space: str) -> None:
        """A squad's space holds its room, its bots' direct chats and its liaison rooms: nobody but
        Squads adds rooms or spaces to it, so
        Element doesn't offer "Add room" there. Squads made the space, and in room version 12 the
        creator outranks every level; the user keeps 100, short of T.space_child_level."""
        levels = await self.bot.get_state_event(space, EventType.ROOM_POWER_LEVELS)
        content = levels.serialize()
        events = content.setdefault("events", {})
        if events.get(str(EventType.SPACE_CHILD)) == T.space_child_level:
            return
        events[str(EventType.SPACE_CHILD)] = T.space_child_level
        await self.bot.send_state_event(space, EventType.ROOM_POWER_LEVELS, content)

    async def set_room_name(self, room_id: str, name: str) -> None:
        """Rename a room Squads is in charge of (a squad's space or room, a bot's direct chat), as Squads."""
        await self.bot.send_state_event(room_id, EventType.ROOM_NAME, {"name": name})

    async def ensure_bot_user(self, mxid: str, displayname: str) -> None:
        intent = self.appservice.intent.user(mxid)
        await intent.ensure_registered()
        await intent.set_displayname(displayname)

    async def join(self, mxid: str, room_id: str) -> None:
        intent = self.appservice.intent.user(mxid)
        await intent.ensure_registered()
        await intent.ensure_joined(room_id)

    async def leave(self, mxid: str, room_id: str) -> None:
        intent = self.appservice.intent.user(mxid)
        try:
            await intent.leave_room(room_id)
        except MatrixRequestError as e:
            log.info("leave %s %s: %s", mxid, room_id, e)

    async def set_read_only(self, room_id: str, read_only: bool) -> None:
        levels: PowerLevelStateEventContent = await self.bot.get_power_levels(room_id)
        levels.events_default = 100 if read_only else 0
        await self.bot.set_power_levels(room_id, levels)

    async def pin_widget(self, room_id: str, url: str, widget_id: str = "squads", name: str = "Squads",
                         container: str | None = "center") -> None:
        """Show the management page in a room as an Element widget: by default opened in the room's main
        area with the chat beside it. With no container, Element keeps it in the right-hand panel, opened
        from Room info › Extensions. Element asks the user once to allow it."""
        widget = {"type": "m.custom", "url": url, "name": name, "data": {}, "id": widget_id,
                  "creatorUserId": self.config.bot_mxid, "waitForIframeLoad": True}
        events = [("im.vector.modular.widgets", widget_id, widget)]
        if container:
            events.append(("io.element.widgets.layout", "", {"widgets": {widget_id: {"container": container}}}))
        for event_type, key, content in events:
            try:
                current = await self.bot.api.request(
                    Method.GET, Path.v3.rooms[room_id].state[event_type][key])
            except MatrixRequestError:
                current = None
            if current != content:
                await self.bot.api.request(Method.PUT, Path.v3.rooms[room_id].state[event_type][key], content)

    async def open_direct_chat(self, bot_mxid: str, user: str, name: str, topic: str,
                               space: str | None = None) -> str:
        """A bot's direct chat with the user: made by the bot's own account, so Element lists it under
        People as a chat with that bot (and inside the squad's space once the bot is a member of it).
        Squads' account is in it too, for its notices and for clearing old messages."""
        intent = self.appservice.intent.user(bot_mxid)
        await intent.ensure_registered()
        if space:
            try:
                await intent.ensure_joined(space)
            except Exception as e:  # only where Element lists the chat
                log.info("%s couldn't join the space %s: %s", bot_mxid, space, e)
        # The creator (the bot) outranks everyone in room version 12 and must not be listed.
        room = await intent.create_room(name=name, topic=topic, preset=RoomCreatePreset.PRIVATE, is_direct=True,
                                        invitees=[user, self.config.bot_mxid],
                                        power_level_override={"users": {self.config.bot_mxid: 100, user: 50}})
        await self.bot.join_room(room)
        await self.join_for(room, user, direct_with=bot_mxid)
        return room

    async def close_direct_chat(self, bot_mxid: str, room: str, user: str, reason: str) -> None:
        """Take the user out of a bot's direct chat, and leave it: nobody is left in it."""
        intent = self.appservice.intent.user(bot_mxid)
        for step, call in (("taking the user out of", lambda: intent.kick_user(room, user, reason=reason)),
                           ("Squads leaving", lambda: self.bot.leave_room(room)),
                           ("the bot leaving", lambda: intent.leave_room(room))):
            try:
                await call()
            except MatrixRequestError as e:
                log.info("%s %s: %s", step, room, e)

    async def remove_rooms(self, room_ids: list[str], name: str, user: str | None = None) -> None:
        """A deleted squad's room and space: free their #addresses for a new squad of the same name,
        take the user out (Squads created them, so in room version 12 it outranks everyone), and leave.
        Nobody is left in them."""
        for room_id in room_ids:
            try:
                data = await self.bot.api.request(Method.GET, Path.v3.rooms[room_id].aliases)
                for alias in data.get("aliases") or []:
                    await self.bot.remove_room_alias(alias.split(":")[0].lstrip("#"))
            except MatrixRequestError as e:
                log.warning("removing the addresses of %s: %s", room_id, e)
            try:
                await self.bot.kick_user(room_id, user or self.config.admin, reason=f"{name} was deleted.")
            except MatrixRequestError as e:
                log.warning("taking %s out of %s: %s", user or self.config.admin, room_id, e)
            try:
                await self.bot.leave_room(room_id)
            except MatrixRequestError as e:
                log.warning("leaving %s: %s", room_id, e)

    async def notice(self, room_id: str, text: str, mention: str | None = None,
                     thread: str | None = None, mentions: list[str] | None = None, for_bots: bool = True) -> str:
        """Post as Squads; returns the event id. With `mention`, it is a plain message that mentions
        that user, because Matrix never notifies for notices, not even when they mention someone.
        `for_bots=False`: a notice for the user only, left out of what bots read (`messages`)."""
        if not mention:
            content = {"msgtype": "m.notice", "body": text, "format": "org.matrix.custom.html",
                       "formatted_body": markdown.render(text)}
            if not for_bots:
                content[NOT_FOR_BOTS] = True
            if mentions:  # who it's about (e.g. a bot, for routing); a notice notifies nobody
                content["m.mentions"] = {"user_ids": mentions}
            if thread:
                content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread, "is_falling_back": True,
                                           "m.in_reply_to": {"event_id": thread}}
            return await self.bot.send_message_event(room_id, EventType.ROOM_MESSAGE, content)
        local = localpart(mention)
        html = markdown.render(text).replace(f"@{local}", f'<a href="https://matrix.to/#/{mention}">{local}</a>', 1)
        return await self.bot.send_message_event(room_id, EventType.ROOM_MESSAGE, {
            "msgtype": "m.text", "body": text, "format": "org.matrix.custom.html",
            "formatted_body": html, "m.mentions": {"user_ids": [mention]}})

    async def react(self, room_id: str, event_id: str, key: str) -> str:
        """React to a message as Squads (e.g. a conversation's `2/3`)."""
        return await self.bot.send_message_event(room_id, EventType.REACTION, {"m.relates_to": {
            "rel_type": "m.annotation", "event_id": event_id, "key": key}})

    async def pin(self, room_id: str, event_id: str) -> None:
        """Add an event to the room's pinned messages."""
        try:
            pinned = (await self.bot.get_state_event(room_id, EventType.ROOM_PINNED_EVENTS)).pinned or []
        except MatrixRequestError:
            pinned = []
        if event_id not in pinned:
            await self.bot.send_state_event(room_id, EventType.ROOM_PINNED_EVENTS, {"pinned": [*pinned, event_id]})

    async def edit_notice(self, room_id: str, event_id: str, text: str) -> None:
        """Replace the text of one of Squads' own notices (an `m.replace` edit)."""
        new = {"msgtype": "m.notice", "body": text, "format": "org.matrix.custom.html",
               "formatted_body": markdown.render(text)}
        await self.bot.send_message_event(room_id, EventType.ROOM_MESSAGE, {
            **new, "body": f"* {text}", "m.new_content": new,
            "m.relates_to": {"rel_type": "m.replace", "event_id": event_id}})

    async def all_events(self, room_id: str) -> list[dict]:
        """Every event of a room's timeline, threads included, newest first."""
        events: list[dict] = []
        token = None
        while True:
            query = {"dir": "b", "limit": "500"} | ({"from": token} if token else {})
            data = await self.bot.api.request(Method.GET, Path.v3.rooms[room_id].messages, query_params=query)
            chunk = data.get("chunk") or []
            events += chunk
            token = data.get("end")
            if not chunk or not token:
                return events

    async def redact(self, room_id: str, event_id: str, reason: str | None = None) -> None:
        await self.bot.redact(room_id, event_id, reason=reason)

    async def messages(self, room_id: str, thread: str | None = None, limit: int = 20) -> list[dict]:
        """Recent messages, oldest first: the room's main timeline, or one thread (its root first).
        Edits are folded into the message they edit. Deleted messages and Squads' notices for the user
        only are left out: this is what bots read."""
        if thread:
            data = await self.bot.api.request(Method.GET, Path.v1.rooms[room_id].relations[thread]["m.thread"],
                                              query_params={"dir": "b", "limit": str(limit)})
            events = data.get("chunk", [])
            if len(events) < limit:
                events.append(await self.bot.api.request(Method.GET,
                                                          Path.v3.rooms[room_id].event[thread]))
        else:
            data = await self.bot.api.request(Method.GET, Path.v3.rooms[room_id].messages,
                                              query_params={"dir": "b", "limit": str(limit * 3)})
            events = data.get("chunk", [])
        edits: dict[str, dict] = {}
        out = []
        for e in events:
            if e.get("type") != "m.room.message":
                continue
            if e.get("room_id", room_id) != room_id:  # only this room's, whatever the server sends
                continue
            if not e.get("content") or (e.get("unsigned") or {}).get("redacted_because") or e["content"].get(NOT_FOR_BOTS):
                continue  # deleted (its content is gone), or not for the bots
            rel = e.get("content", {}).get("m.relates_to") or {}
            if rel.get("rel_type") == "m.replace":
                edits.setdefault(rel.get("event_id"), e["content"].get("m.new_content") or {})
                continue
            if not thread and rel.get("rel_type") == "m.thread":
                continue  # thread replies are read per thread
            out.append(e)
        for e in out:
            if e["event_id"] in edits:
                e["content"] = {**e["content"], **edits[e["event_id"]]}
        return out[:limit][::-1]

    # incoming events

    async def _on_event(self, evt: Event) -> None:
        if str(evt.type) in POLL_RESPONSES and not isinstance(evt, StateEvent):
            if self.on_poll_vote:
                try:
                    await self.on_poll_vote(evt.serialize())
                except Exception:
                    log.exception("a poll vote failed: %s", evt.event_id)
            return
        if evt.type == EventType.ROOM_REDACTION and not isinstance(evt, StateEvent):
            redacts = getattr(evt, "redacts", None) or getattr(evt.content, "redacts", None)
            if redacts and self.on_redaction:
                try:
                    await self.on_redaction(evt.room_id, evt.sender, redacts)
                except Exception:
                    log.exception("a deletion failed: %s", evt.event_id)
            return
        if isinstance(evt, StateEvent) or evt.type != EventType.ROOM_MESSAGE:
            return
        evt: MessageEvent
        account = self.registry.account_by_control_room(evt.room_id)
        if account is None:
            if self.on_room_message:
                try:
                    await self.on_room_message(evt)
                except Exception:
                    log.exception("routing %s failed", evt.event_id)
            return
        if evt.sender != account.mxid or account.suspended_at:  # each control room answers its account only
            return
        if evt.content.msgtype not in (MessageType.TEXT, MessageType.NOTICE) or not self.on_control:
            return
        relates = getattr(evt.content, "relates_to", None)
        if relates and relates.rel_type == RelationType.REPLACE:  # an edit isn't a new command
            return
        try:
            reply = await self.on_control(evt.content.body, account.mxid)
        except Exception:
            log.exception("command failed: %r", evt.content.body)
            reply = "⚠️ That command failed inside Squads core; see its log."
        await self.notice(evt.room_id, reply)
