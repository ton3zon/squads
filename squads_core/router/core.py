"""The router's core: who gets a message, and each bot's turns, one at a time.

Who gets a message in a squad room:
- if it starts with mentions (a Matrix pill, or `@name` typed as text), only the bots named there;
- otherwise, if the user wrote it: the bots it mentions anywhere; else, in a thread, the bots taking
  part in that thread; else the captain.
A bot's message wakes the bots it starts with. Every exchange between bots is a conversation with a
budget (router/talks.py): in an open one, a bot's message that names nobody goes to the others in it.
In a bot's direct chat, everything the user writes is for that bot. In a liaison room, the user's
messages go to the captains they name, both if none (router/liaison.py).
The governor (governor.py) decides what is passed on. The user's `!` commands in a squad room go to
the control commands, for that squad.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime

from mautrix.types import MessageEvent, MessageType, RelationType

from .. import conversations as talk
from ..agents import agent
from ..config import Config
from ..documents import as_document
from ..errors import SessionDown, TokeniaError, TokeniaGone
from ..files import FILE_TYPES, file_caption
from ..gateways import GONE, NOT_ALLOWED, SUSPENDED, Gateway, Gateways
from ..governor import Governor
from ..keys import CONTEXT, ERASE, GONE_FILES, JOINED, POLL, PROGRESS, QUEUES, STEERED_IN
from ..limits import Limits
from ..matrix import Matrix
from ..messages import COMMAND_RE, NO_REPLY, PILL_RE, REPLY_RE, Incoming, addressed, mentions, message_line, turn_input
from ..mxids import localpart
from ..polls import Polls
from ..progress import Progress
from ..registry import Bot, Registry, Squad, Turn
from ..tokenia import output_text
from ..toolbox import Toolbox
from ..tuning import T
from .asks import Asks
from .context import Contexts
from .erasing import Erasing
from .liaison import LiaisonRooms
from .limits import PlanLimits
from .posting import Posting
from .progress import ProgressMessages
from .sessions import SessionSetup
from .state import GONE_NOTE, JOINED_NOTE, READ, STEERED, TERMINAL_NOTE, TERMINAL_REFUSED, Worker, kept_name, transient
from .talks import Talks
from .terminals import Terminals
from .waking import Waking

log = logging.getLogger("squads.router")


class Router(SessionSetup, Posting, ProgressMessages, Talks, Asks, LiaisonRooms, Terminals, PlanLimits, Contexts,
             Waking, Erasing):
    """Squads' traffic between the rooms and the bots: who gets a message, each bot's turns one at a
    time, and what comes back. Its parts are mixins, each in its own module (router/__init__.py)."""

    def __init__(self, config: Config, registry: Registry, matrix: Matrix, gateways: Gateways):
        """`gateways`: Squads' Tokenias, each squad's reached through its own."""
        self.config = config
        self.registry = registry
        self.matrix = matrix
        self.gateways = gateways
        self.workers: dict[tuple[str, str], Worker] = {}
        self.thread_bots: dict[str, set[str]] = {}
        self.governor = Governor(config, registry, matrix)
        self.governor.stop_squad = self.stop_squad
        self.governor.quota = self.gateways.quota  # every Tokenia's plans
        self.governor.give_back = self._give_back
        self.governor.on_change = lambda: self.on_change and self.on_change()
        self.ready = asyncio.Event()  # set once the turns of the last run are picked up again (resume)
        # Control commands typed in a squad room (`!bot add dev …`): (text, squad) -> reply.
        self.on_command: Callable[..., Awaitable[str]] | None = None  # (text, squad, account)
        self.on_change: Callable[[], None] | None = None  # something the user may need to know changed
        self.documents = None  # shared documents: a final answer starting with 📄 is one
        self._labels: dict[str, str] = {}  # event -> where it stands in its conversation, as _converse saw it
        self._eraser: asyncio.Task | None = None  # retries session deletes (erase_pending)
        self.in_terminal: set[tuple[str, str]] = set()  # (squad, bot) open in the user's terminal: messages wait
        self.was_in_terminal: set[tuple[str, str]] = set()  # opened there since their last turn: TERMINAL_NOTE
        self._terminal_closed: dict[tuple[str, str], asyncio.Event] = {}  # set when its terminal closes
        self._watchers: list[asyncio.Task] = []  # follow each Tokenia's session events
        self._waker: asyncio.Task | None = None  # starts the turns of wakes that are due
        self.wakes_changed = asyncio.Event()  # a wake was set: look again at when the next is due
        self.limits = Limits(registry)  # plans on hold after a usage limit, and the bots that wait
        self._carried: set[str] = set()  # turns that carry on an interrupted one: cut off again, they stop
        self._sending: dict[str, asyncio.Future] = {}  # progress messages being posted, by turn
        # running turn -> the user's messages Tokenia took into it, in the order it took them; kept in
        # the registry too (STEERED_IN), so a restart still has them
        self._steered: dict[str, list[Incoming]] = {}
        # running turn -> the sends into it Tokenia hasn't answered yet: kept apart from those it took, and
        # waited for before the turn's end is dealt with
        self._sends: dict[str, set[asyncio.Future]] = {}
        self._closing = False  # Squads is stopping: no turn starts; new messages are kept for the restart
        # (squad, bot) -> the places (room, thread) where its running turn answers the user: where a
        # turn the user started answers, and where they wrote into it from. What it posts there
        # answers the user, so it doesn't count in a conversation.
        self._for_user: dict[tuple[str, str], set[tuple[str, str | None]]] = {}
        # running turn -> the places (room, thread) it posted in: the user's replies there go into
        # it; a turn that posted nowhere and answers NO_REPLY marks the user's message READ
        self._posted_in: dict[str, set[tuple[str, str | None]]] = {}
        # (running turn, room, thread): places told that the user's message waits for that turn
        self._told_waiting: set[tuple[str, str, str | None]] = set()
        self._reading: dict[str, asyncio.Future] = {}  # threads being read for their bots (_bots_in_thread)
        self._threads_read: set[str] = set()  # threads whose bots were read from the thread itself
        # bots being reset or removed (drop): [how many drops, set when the last ends]; one runs at a time
        self._dropping: dict[tuple[str, str], list] = {}
        self._drop_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._background: set[asyncio.Task] = set()
        self._progress: dict[str, tuple[Progress, asyncio.Task]] = {}  # response -> its progress message
        self.polls = Polls(registry, matrix, lambda squad: self.owner(self.registry.squad(squad)),
                           self._late_answer, self.governor.user_active)
        matrix.on_poll_vote = self.on_vote
        self.polls.on_change = lambda: self.on_change and self.on_change()
        # turns that carried a one-time note (JOINED_NOTE, GONE_NOTE): response -> [(key, value)], given
        # again if the turn is refused
        self._notes_in: dict[str, list[tuple[str, str]]] = {}
        # (room, thread) -> files the user sent, waiting for their next message: (when, its download,
        # its event, its mxc:// address)
        self._files: dict[tuple[str, str | None], list[tuple[float, asyncio.Future, str, str]]] = {}
        self._told_direct: set[str] = set()  # direct chats told once that they reach only their bot
        # Turns on a bot's session that Squads didn't start (a channel's: Telegram, email): response ->
        # (squad, bot). They make the bot busy and get a 📨 note.
        self._foreign: dict[str, tuple[str, str]] = {}

    # each squad's Tokenia

    def gateway_of(self, squad: Squad | str | None) -> Gateway | None:
        """A squad's Tokenia (a Squad or its name): the primary for an unknown squad; None if the
        squad names one that isn't in the config (any more)."""
        if isinstance(squad, str):
            squad = self.registry.squad(squad)
        return self.gateways.of(squad)

    def toolbox_of(self, squad: Squad | str | None) -> Toolbox:
        """A squad's Tokenia's tool servers (each has its own mcp.toml); the primary's if it's unknown."""
        return (self.gateway_of(squad) or self.gateways.primary).toolbox

    def _client(self, squad: Squad | str | None):
        """The client of a squad's Tokenia, for everything about its sessions and turns."""
        gateway = self.gateway_of(squad)
        if gateway is None:
            name = squad if isinstance(squad, str) else squad.name
            raise TokeniaGone(f"squad {name}'s Tokenia isn't in Squads' config any more")
        return gateway.client

    def plan_of(self, squad: Squad | str | None, vendor: str) -> str:
        """The key a squad's bots' plan is on hold under: the vendor on the primary,
        `<tokenia>/<vendor>` on another (Gateway.plan), even one gone from the config."""
        if isinstance(squad, str):
            squad = self.registry.squad(squad)
        gateway = self.gateways.of(squad)
        return gateway.plan(vendor) if gateway else f"{squad.tokenia}/{vendor}"

    async def _may_run(self, squad: Squad) -> bool:
        """Whether the squad's turns may start on its Tokenia: it's in the config, and the squad's
        owner may use it. If not, the squad pauses (once: a paused squad starts no turn); allowed again,
        it resumes by itself."""
        if self.gateways.may_use(self.registry, squad):
            return True
        gone = self.gateways.of(squad) is None
        log.warning("%s's Tokenia %s %s: pausing it", squad.name, squad.tokenia,
                    "isn't in the config" if gone else f"isn't allowed to {self.owner(squad)}")
        await self.governor.pause(squad, GONE if gone else NOT_ALLOWED, by_user=True)
        return False

    async def _tokenia_back(self) -> None:
        """At start: squads paused because their Tokenia had left the config go on if it's back and their
        owner may use it; back but not allowed, they wait for the admin to allow it instead."""
        for squad in self.registry.squads():
            if squad.paused != GONE or self.gateways.of(squad) is None:
                continue
            account = self.registry.account(self.owner(squad))
            if not self.gateways.may_use(self.registry, squad) or (account and account.suspended_at):
                # it waits on: for the admin to allow it, or for the account's unsuspend
                squad.paused = SUSPENDED if self.gateways.may_use(self.registry, squad) else NOT_ALLOWED
                self.registry.save_squad(squad)
                continue
            log.info("%s's Tokenia %s is back in the config: resuming it", squad.name, squad.tokenia)
            await self.governor.resume(squad)

    # incoming

    def owner(self, squad) -> str:
        """The account a squad belongs to: its user."""
        return self.config.owner_of(squad)

    async def on_vote(self, event: dict) -> None:
        await self.ready.wait()  # like messages: a vote from the downtime after the turns still running
        await self.polls.on_vote(event)

    async def on_message(self, evt: MessageEvent) -> None:
        await self.ready.wait()  # messages from the downtime wait for the turns still running
        squad = self.registry.squad_by_room(evt.room_id)
        direct = None if squad else self.registry.bot_by_dm(evt.room_id)  # a bot's direct chat
        if direct:
            squad = self.registry.squad(direct.squad)
        if not squad:
            link = self.registry.link_by_room(evt.room_id)  # a liaison room
            if link:
                await self._on_link_message(evt, link)
            return
        is_file = evt.content.msgtype in FILE_TYPES
        if evt.sender == self.config.bot_mxid or (evt.content.msgtype not in (MessageType.TEXT, MessageType.EMOTE)
                                                  and not is_file):
            return
        relates = evt.content.relates_to
        if relates and relates.rel_type == RelationType.REPLACE:
            return  # edits are not new messages
        owner = self.owner(squad)  # the squad's user
        account = self.registry.account(owner)
        if evt.sender == owner and account and account.suspended_at:
            return  # a suspended account's messages do nothing (Tuwunel's lock stops most of them)
        replying = relates.in_reply_to.event_id if (relates and relates.in_reply_to and not is_file
                                                    and not relates.is_falling_back) else None
        if evt.sender == owner and replying and self.registry.get(POLL + replying) is not None:
            words = "\n".join(line for line in (evt.content.body or "").splitlines() if not line.startswith(">"))
            if await self.polls.on_reply(replying, evt.sender, words, evt.event_id):
                return  # their own answer to a bot's poll
        if evt.sender == owner and self.on_command and not is_file and COMMAND_RE.match(evt.content.body or ""):
            reply = await self.on_command(evt.content.body, squad.name, owner)  # works in a paused squad too
            self.governor.user_active(squad.name)  # after it: `!squad pause` keeps what waits
            await self.matrix.notice(evt.room_id, reply)
            return
        thread = relates.event_id if relates and relates.rel_type == RelationType.THREAD else None

        members = {b.name: b for b in self.registry.bots(squad.name)}
        by_mxid = {b.mxid: b.name for b in members.values()}
        sender_bot = by_mxid.get(evt.sender)
        if sender_bot is None and evt.sender != owner:
            return  # only the squad's owner and its own bots are listened to
        if sender_bot is None:
            self.governor.user_active(squad.name)  # in a direct chat too, and even if it reaches no bot
        elif thread:  # it posted there, to someone or not: it's in the thread
            self.thread_bots.setdefault(thread, set()).add(sender_bot)
        body = evt.content.body or ""
        label = None  # a bot's message: where it stands in its conversation
        own = None  # a file the user sent with a caption: the caption is the message
        if is_file:
            if sender_bot is not None:
                return  # a bot's file (post_file): its caption says what it's for, if anything
            caption = file_caption(evt)
            if caption is None:  # no text with it: it goes with the user's next message here
                # Waiting before the download starts, so a message sent meanwhile waits for it.
                saving = asyncio.ensure_future(self._save_file(squad, evt))
                self._files.setdefault((evt.room_id, thread), []).append(
                    (time.monotonic(), saving, evt.event_id, str(evt.content.url or "")))
                await asyncio.wait([saving])
                return
            own = await self._save_file(squad, evt)
            if own is None:
                return
            body = caption
        if direct:  # everything the user writes there is for that bot
            if sender_bot is not None:
                return  # the bot's own messages
            others = self._mentioned(evt, by_mxid, set(members)) - {direct.name}
            if others and evt.room_id not in self._told_direct:
                self._told_direct.add(evt.room_id)
                await self.matrix.notice(evt.room_id, (
                    f"This is {direct.name}'s chat: only {direct.name} reads it. To ask "
                    + ", ".join(f"@{n}" for n in sorted(others)) + ", write in the squad room or in their own chat."))
            targets = {direct.name}
        else:
            targets = self._mentioned(evt, by_mxid, set(members), lead_only=sender_bot is not None) - {sender_bot}
            if sender_bot is not None:  # every exchange between bots is a conversation with a budget
                targets = await self._converse(squad, evt, members, sender_bot, thread, targets, body)
                label = self._labels.pop(evt.event_id, None)
            elif thread:
                await self._user_in_conversation(evt, thread)
        if not targets and thread and sender_bot is None and not direct:
            if thread not in self._threads_read:  # not read since Squads started (once, however many ask)
                reading = self._reading.get(thread)
                if reading is None:
                    reading = self._reading[thread] = asyncio.ensure_future(
                        self._bots_in_thread(evt.room_id, thread, by_mxid))
                    reading.add_done_callback(lambda _: self._reading.pop(thread, None))
                found, complete = await reading
                self.thread_bots.setdefault(thread, set()).update(found)  # with whoever joined meanwhile
                if complete:  # an unreadable thread is read again next time
                    self._threads_read.add(thread)
            targets = self.thread_bots.get(thread, set()) & set(members) - {sender_bot}
        if not targets and sender_bot is None:
            captain = next((b.name for b in members.values() if b.captain), None)
            if captain:
                targets = {captain}
            elif members:
                await self.matrix.notice(evt.room_id, "This squad has no captain, so nobody was asked. "
                                         "Mention a bot (`@name`), or make one captain: "
                                         "`!bot set <name> captain`.")
        if not targets:
            return

        passed = await self.governor.allow_message(squad, evt.room_id, sender_bot, body)
        if not passed and (sender_bot is None or self._paused(squad.name)):
            return

        if sender_bot and not thread:
            # Bots talk to each other in a thread on the first message, so their back-and-forth stays
            # out of the main room, and out of what the other bots read there.
            thread = evt.event_id
            self.thread_bots.setdefault(thread, set()).add(sender_bot)
        if sender_bot is None:  # files sent just before (or with) it go along
            body, kept = await self._with_files(squad, evt.room_id, thread, body, own if is_file else None)
            self._sent_files(squad.name, kept, targets)
        sender = sender_bot or localpart(evt.sender)
        incoming = Incoming(sender, body, evt.event_id, thread, from_user=sender_bot is None,
                            room=evt.room_id if direct else None, from_bot=sender_bot is not None, label=label)
        if not passed and self._keep_for_user(evt.room_id, {bot: (squad.name, bot) for bot in targets}, incoming):
            return
        for bot in sorted(targets):
            if thread:
                self.thread_bots.setdefault(thread, set()).add(bot)
            if sender_bot is None and await self._steer(squad, bot, incoming):
                continue
            self._enqueue(squad.name, bot, incoming)
            if sender_bot is None:
                await self._tell_waiting(squad, bot, incoming)

    def _paused(self, squad: str) -> bool:
        found = self.registry.squad(squad)
        return not found or bool(found.paused)

    def _keep_for_user(self, room: str, targets: dict[str, tuple[str, str]], incoming: Incoming) -> bool:
        """A bot's message in a room on hold waits for the user, for each bot it's for. False: the user
        came back meanwhile, so it goes on now."""
        if not self.governor.keep(room, [{"project": squad, "bot": bot, **incoming.saved()}
                                         for _, (squad, bot) in sorted(targets.items())]):
            return False
        if incoming.thread:
            self.thread_bots.setdefault(incoming.thread, set()).update(targets)
        return True

    # liaison rooms

    async def _steer(self, squad: Squad, bot_name: str, incoming: Incoming) -> bool:
        """The user wrote to a bot that is working where they wrote (the same thread, or the main room),
        or where its running turn posted (a reply to what it said meanwhile): the message goes into
        that turn, as typing into the CLI would, and the bot reacts to it. False: it
        queues for the next turn (no turn there, a captain's private question, or one the CLI
        can't take a message into)."""
        if self._closing:
            return False  # Squads is stopping: it waits for the restart, with the others
        room = incoming.room or squad.room_id
        place = (room, incoming.thread)
        mine = [t for t in self.registry.running_turns(squad.name, bot_name) if t.asker is None]
        running = ([t for t in mine if (t.room_id, t.thread) == place]
                   or [t for t in mine if place in self._posted_in.get(t.response, ())])
        bot = self.registry.bot(squad.name, bot_name)
        if not running or not bot or not agent(bot.agent, getattr(self.gateways.of(squad), "name", None)).input:
            return False
        turn = running[-1]
        text = ("[Squads · a new message from the user while you work. It may change what you're doing: "
                "follow the latest instruction, and say in your answer what you stopped or changed."
                + self._elsewhere(squad, turn, room, incoming.thread) + "]\n"
                + message_line(incoming.sender, incoming.text))
        # In flight until Tokenia answers; the turn's end waits for it (_sends_settled), so it's either taken
        # (and the end sends it again if unread) or not (and it queues here): never both.
        sending = asyncio.ensure_future(self._send_in(squad, turn.response, incoming, text))
        self._sends.setdefault(turn.response, set()).add(sending)
        sending.add_done_callback(lambda f: self._sent(turn.response, f))
        if not await asyncio.shield(sending):
            return False
        # Its answer there is to the user, if the turn still runs.
        if (turn.room_id, turn.thread) != place and any(
                t.response == turn.response for t in self.registry.running_turns(squad.name, bot_name)):
            self._for_user.setdefault((squad.name, bot_name), set()).add(place)
        log.info("%s/%s took a message mid-turn (%s)", squad.name, bot_name, turn.response)
        self.limits.release(squad.name, bot_name)
        if room and incoming.event_id:
            await self._react(bot, room, incoming.event_id, STEERED)
        return True

    async def _send_in(self, squad: Squad, response: str, incoming: Incoming, text: str) -> bool:
        """Send the user's message into a running turn; once Tokenia has taken it, it's recorded."""
        try:
            sent = await self._client(squad).send_input(response, text)
        except Exception as e:  # Tokenia down or confused: the message waits for the next turn instead
            log.warning("couldn't send a message into %s: %s", response, e)
            sent = False
        if sent:
            self._steered.setdefault(response, []).append(incoming)
            self._save_steered(response)
        return sent

    def _sent(self, response: str, sending: asyncio.Future) -> None:
        sends = self._sends.get(response)
        if sends is not None:
            sends.discard(sending)
            if not sends:
                del self._sends[response]

    async def _sends_settled(self, response: str) -> None:
        """Wait for the messages still being sent into a turn that has ended: they count once Tokenia has
        answered (taken, or refused and queued by their sender)."""
        sends = list(self._sends.get(response, ()))
        if sends:
            await asyncio.wait(sends)

    def _save_steered(self, response: str) -> None:
        steered = self._steered.get(response)
        if steered:
            self.registry.set(STEERED_IN + response, json.dumps([m.saved() for m in steered]))
        else:
            self.registry.unset(STEERED_IN + response)

    def _end_steered(self, turn: Turn) -> list[Incoming]:
        """The messages taken into a turn that is over, forgotten here. A turn still recorded as running
        (Squads stopping: it's picked up again at the restart) keeps them in the registry."""
        steered = self._steered.pop(turn.response, [])
        if not any(t.response == turn.response for t in self.registry.running_turns(turn.squad, turn.bot)):
            self.registry.unset(STEERED_IN + turn.response)
        return steered

    def _load_steered(self, response: str) -> list[Incoming]:
        try:
            return [Incoming.restored(m) for m in json.loads(self.registry.get(STEERED_IN + response) or "[]")]
        except (ValueError, TypeError):
            log.warning("the messages sent into %s couldn't be read", response)
            return []

    async def _bots_in_thread(self, room_id: str, thread: str,
                              by_mxid: dict[str, str]) -> tuple[set[str], bool]:
        """The bots in a thread, from the thread itself: those who posted or were named there, and its
        task's owner. (Squads remembers them as it goes, but only while it runs.) Also whether the
        thread could be read."""
        names = set(by_mxid.values())
        found: set[str] = set()
        task = self.registry.task_by_thread(thread)
        if task and task.owner in names:
            found.add(task.owner)
        doc = self.registry.doc_by_thread(thread)  # comments on a document go to whoever shared it
        if doc and doc.bot in names:
            found.add(doc.bot)
        try:
            events = await self.matrix.messages(room_id, thread, T.thread_lookback)
        except Exception as e:
            log.info("couldn't read thread %s: %s", thread, e)
            return found, False
        for e in events:
            if e.get("sender") in by_mxid:
                found.add(by_mxid[e["sender"]])
            content = e.get("content") or {}
            found |= {by_mxid[m] for m in (content.get("m.mentions") or {}).get("user_ids") or [] if m in by_mxid}
            if e.get("sender") != self.config.bot_mxid:  # Squads' notices quote others: only their m.mentions count
                found |= {n for n in mentions(content.get("body") or "") if n in names}
        return found, True

    def in_thread(self, squad: str, bot: str, thread: str) -> None:
        """Count a bot in a thread (the user's messages there without an @ go to it)."""
        self.thread_bots.setdefault(thread, set()).add(bot)

    # conversations between bots

    def _mentioned(self, evt: MessageEvent, by_mxid: dict[str, str], members: set[str],
                   lead_only: bool = False) -> set[str]:
        """The bots a message is for: those it starts with, else (unless `lead_only`) every bot it mentions."""
        lead, names = addressed(self._mention_text(evt, by_mxid))
        if lead_only:
            names = []
        elif not lead:
            mentions = (getattr(evt.content, "unrecognized_", None) or {}).get("m.mentions") or {}
            names += [by_mxid.get(mxid) for mxid in mentions.get("user_ids") or []]
        return {n for n in (lead or names) if n in members}

    @staticmethod
    def _mention_text(evt: MessageEvent, by_mxid: dict[str, str]) -> str:
        """The message as text, with each mention pill written as `@name` (a bot's name in its squad)."""
        formatted = evt.content.formatted_body if evt.content.format else None
        if not formatted:
            return evt.content.body or ""

        def pill(m: re.Match) -> str:
            mxid = m[1]
            return "@" + (by_mxid.get(mxid) or localpart(mxid))
        text = PILL_RE.sub(pill, REPLY_RE.sub("", formatted))
        return html.unescape(re.sub(r"<[^>]+>", " ", text))

    def deliver(self, squad: str, bot: str, incoming: Incoming) -> None:
        """Give a bot a message as if it had been sent to it (the page uses this for the user's actions)."""
        if incoming.thread:
            self.thread_bots.setdefault(incoming.thread, set()).add(bot)
        self._enqueue(squad, bot, incoming)

    def _turn_over(self, response: str) -> None:
        """Forget what was kept about a turn while it ran."""
        self._posted_in.pop(response, None)
        self._told_waiting = {told for told in self._told_waiting if told[0] != response}

    def _where_turn(self, squad: Squad, turn: Turn) -> str:
        """Where a turn runs, said to the user: "in the squad room", "on task #4", …"""
        if turn.asker:
            return f"answering @{turn.asker}'s question"
        if turn.room_id != squad.room_id:
            link = self.registry.link_by_room(turn.room_id)
            return f"in the liaison room with {link.other(squad.name)}" if link else "in our direct chat"
        task = self.registry.task_by_thread(turn.thread) if turn.thread else None
        return (f"on task #{task.id}" if task else "in a thread of the squad room" if turn.thread
                else "in the squad room")

    def _elsewhere(self, squad: Squad, turn: Turn, room: str, thread: str | None) -> str:
        """For a message sent into a turn from another place than the one it answers: where it came
        from, and how to answer there, since the turn's final answer goes to its own place."""
        if (turn.room_id, turn.thread) == (room, thread):
            return ""
        if (link := self.registry.link_by_room(room)) is not None:
            where, how = f"the liaison room with {link.other(squad.name)}", \
                f'`liaise` with squad="{link.other(squad.name)}"' + (f' and thread="{thread}"' if thread else "")
        elif room != squad.room_id:
            where, how = "your direct chat with them", '`post` with room="direct"'
        elif thread:
            where, how = f"thread {thread} of the squad room", f'`post` with thread="{thread}"'
        else:
            where, how = "the squad room (not in a thread)", '`post` with room="squad"'
        return (f" They wrote in {where}, not where this turn answers (your final answer goes there): "
                f"answer them in {where} with {how}.")

    async def _tell_waiting(self, squad: Squad, bot_name: str, incoming: Incoming) -> None:
        """The user's message waits while the bot works on a turn it couldn't go into (elsewhere, or a CLI
        that takes no messages mid-turn): they're told so, once per place and turn. A turn Squads
        didn't start has its own note (_busy_note); a bot on hold or in a terminal, theirs."""
        running = self.registry.running_turns(squad.name, bot_name)
        if not running:
            return
        turn = running[-1]
        room = incoming.room or squad.room_id
        told = (turn.response, room, incoming.thread)
        if told in self._told_waiting:
            return
        self._told_waiting.add(told)
        try:
            since = datetime.fromisoformat(turn.started_at).astimezone().strftime("%H:%M")
        except (TypeError, ValueError):
            since = None
        where = ("here" if (turn.room_id, turn.thread) == (room, incoming.thread) and not turn.asker
                 else self._where_turn(squad, turn))
        await self._post(squad.name, bot_name, room, incoming.thread, incoming.event_id,
                         f"⏳ Busy with a turn {where}" + (f" since {since}" if since else "")
                         + ": I'll read this when it ends.", notice=True)

    def _enqueue(self, squad: str, bot: str, incoming: Incoming | None = None, resume: Turn | None = None) -> None:
        worker = self.workers.setdefault((squad, bot), Worker())
        if incoming:
            worker.pending.append(incoming)
            if incoming.from_user and not incoming.again:  # the user wrote to it: it may go on after a limit
                self.limits.release(squad, bot)
        if resume:
            worker.resumes.append(resume)
        self._kick(squad, bot, worker)

    def _kick(self, squad: str, bot: str, worker: Worker) -> None:
        """Wake the bot's worker, starting it if it isn't running. Not while Squads stops: what waits is
        kept for the restart instead."""
        if self._closing:
            self._save_queues()
            return
        if worker.task is asyncio.current_task():
            return  # the bot's own worker: its loop takes them next
        worker.wake.set()
        if not worker.task or worker.task.done():
            worker.task = asyncio.create_task(self._work(squad, bot, worker), name=f"turns:{squad}:{bot}")

    # asks (crew tool)

    def busy(self, squad: str, bot: str) -> bool:
        worker = self.workers.get((squad, bot))
        return bool(self.registry.running_turns(squad, bot) or (worker and (worker.pending or worker.asks))
                    or (squad, bot) in self._foreign.values())

    # turns

    async def _work(self, squad_name: str, bot_name: str, worker: Worker) -> None:
        key = (squad_name, bot_name)
        while self.workers.get(key) is worker:  # stop() replaces or removes it: then this task ends
            if self._closing:  # nothing starts once Squads stops: what waits is kept
                self._save_queues()
                return
            await worker.wake.wait()
            worker.wake.clear()
            while worker.resumes:
                resumed = worker.resumes.pop(0)
                try:
                    await self._finish(resumed)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("resumed turn for %s in %s failed", bot_name, squad_name)
                finally:
                    self._end_steered(resumed)
                    self._for_user.pop(key, None)
                    self._turn_over(resumed.response)
            while (worker.asks or worker.pending or worker.chores) and not self._closing:
                if worker.chores:
                    try:
                        await worker.chores.pop(0)()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception("a chore for %s in %s failed", bot_name, squad_name)
                    continue
                if worker.asks:  # a captain is waiting on these: they go before queued messages
                    await self._run_ask(squad_name, bot_name, worker.asks.pop(0))
                    continue
                try:
                    blocked = await self._plan_gate(squad_name, bot_name, worker)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("checking %s/%s's usage limit failed", squad_name, bot_name)
                    blocked = None
                if blocked:  # the plan's limit, or waiting for the user: asks, chores or a message end the wait
                    worker.waiting, wait = blocked
                    try:
                        await self._wait_gate(worker, wait)
                    finally:
                        worker.waiting = None
                    continue
                place, settling = self._next_place(worker)
                if place is None:  # only other bots' messages, just in: more of theirs may come to go with them
                    await self._wait_for_more(worker, settling)
                    continue
                batch = [m for m in worker.pending if (m.room, m.thread) == place]
                worker.pending = [m for m in worker.pending if (m.room, m.thread) != place]
                thread = place[1]
                worker.starting = batch
                try:
                    await self._turn(squad_name, bot_name, batch)
                except asyncio.CancelledError:
                    raise
                except SessionDown as e:
                    worker.starting = None
                    if await self._session_retry(squad_name, bot_name, worker, batch, e):
                        continue
                    squad = self.registry.squad(squad_name)
                    if squad and (batch[0].room or squad.room_id):
                        await self._post(squad_name, bot_name, batch[0].room or squad.room_id, thread,
                                         batch[-1].event_id, f"⚠️ My turn failed: {e}", notice=True)
                except Exception as e:
                    log.exception("turn for %s in %s failed", bot_name, squad_name)
                    squad = self.registry.squad(squad_name)
                    if squad and (batch[0].room or squad.room_id):
                        await self._post(squad_name, bot_name, batch[0].room or squad.room_id, thread,
                                         batch[-1].event_id, f"⚠️ My turn failed: {e}", notice=True)
                worker.starting = None

    async def _session_retry(self, squad: str, bot: str, worker: Worker, batch: list[Incoming],
                             e: SessionDown) -> bool:
        """The bot's session couldn't be set up, Tokenia being down: its batch goes back first in line and
        is tried again after T.start_retry, for up to T.wait_give_up in a row, as a turn's start is.
        False: given up."""
        now = time.monotonic()
        worker.failing_since = worker.failing_since or now
        if now - worker.failing_since > T.wait_give_up:
            worker.failing_since = None
            return False
        log.warning("%s/%s's session: %s; trying again", squad, bot, e)
        worker.pending[:0] = batch
        worker.waiting = "for Tokenia, which doesn't answer"
        try:
            await asyncio.sleep(T.start_retry)
        finally:
            worker.waiting = None
        return True

    @staticmethod
    def _next_place(worker: Worker) -> tuple[tuple | None, float]:
        """Where the next turn answers: the first place (room, thread) with messages, in the order they
        came, unless all of a place's messages are other bots' and the first came less than T.bot_settle
        ago: those wait a little, so the replies that come meanwhile go in the same turn. The user's
        messages never wait. Returns (place, 0), or (None, seconds until the first place is due)."""
        groups: dict[tuple, list[Incoming]] = {}
        for m in worker.pending:
            groups.setdefault((m.room, m.thread), []).append(m)
        now, soonest = time.monotonic(), None
        for place, messages in groups.items():
            due = messages[0].at + T.bot_settle - now
            if due <= 0 or not all(m.from_bot for m in messages):
                return place, 0.0
            soonest = due if soonest is None else min(soonest, due)
        return None, soonest or 0.0

    @staticmethod
    async def _wait_for_more(worker: Worker, seconds: float) -> None:
        """Wait until a place is due, or the worker has something new (a message, an ask, a chore)."""
        worker.wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(worker.wake.wait(), seconds)

    async def _start(self, session: str, bot: Bot, text: str, priority: str, on_busy=None) -> str:
        """Start a turn. If we're cancelled while Tokenia is starting it, the turn is cancelled too,
        so no turn runs without Squads knowing about it."""
        key = (bot.squad, bot.name)
        await self._until_terminal_closed(key, session)
        joined = self.registry.get(JOINED + f"{bot.squad}/{bot.name}")
        gone_key = f"{GONE_FILES}{bot.squad}/{bot.name}"
        gone = self._gone_files(bot.squad, bot.name)
        if gone:  # files the user deleted after it got them
            text = GONE_NOTE.format(files=", ".join(f"`{n}`" for n in gone)) + "\n" + text
        if joined is not None:  # its first turn in Squads
            text = JOINED_NOTE.format(name=bot.name, squad=bot.squad) + "\n" + text
        note = TERMINAL_NOTE
        if key in self.was_in_terminal:  # opened in a terminal since its last turn
            self.was_in_terminal.discard(key)
            text, note = TERMINAL_NOTE + "\n" + text, None

        def on_terminal(is_open: bool) -> None:  # Tokenia said busy: the user has it open in a terminal
            self._set_in_terminal(key, is_open)
            if not is_open:
                self.was_in_terminal.discard(key)  # start_turn put the note in this turn itself
        client = self._client(bot.squad)  # its squad's Tokenia
        starting = asyncio.ensure_future(client.start_turn(session, bot.model or bot.agent, text,
                                                           bot.access, priority, note, on_terminal, on_busy))
        try:
            response = await asyncio.shield(starting)
        except asyncio.CancelledError:
            try:
                response = await asyncio.wait_for(starting, T.start_cancel_wait)
                await client.cancel_turn(response)
            except Exception:
                pass
            raise
        notes = []  # it has the notes now (unless the turn is refused: see _turn)
        if joined is not None:
            notes.append((JOINED + f"{bot.squad}/{bot.name}", joined))
        if gone:
            notes.append((gone_key, json.dumps(gone)))
        for key, _ in notes:
            self.registry.unset(key)
        if notes:
            self._notes_in[response] = notes
        return response

    def _notes_done(self, response: str, refused: bool) -> None:
        """A turn that carried one-time notes ended: if it was refused, the bot never saw them."""
        for key, value in self._notes_in.pop(response, []):
            if not refused:
                continue
            if key.startswith(GONE_FILES):  # with any deleted since
                squad, _, bot = key[len(GONE_FILES):].partition("/")
                value = json.dumps(json.loads(value) + self._gone_files(squad, bot))
            self.registry.set(key, value)

    async def _settled(self, key: tuple[str, str]) -> None:
        """Wait while the bot is being reset or removed: its next turn is on the new session, or none."""
        while (dropping := self._dropping.get(key)) is not None:
            await dropping[1].wait()

    async def _turn(self, squad_name: str, bot_name: str, batch: list[Incoming]) -> None:
        await self._settled((squad_name, bot_name))
        squad = self.registry.squad(squad_name)
        bot = self.registry.bot(squad_name, bot_name)
        if not squad or not bot:
            return
        if not bot.agent:
            return
        if not await self.governor.allow_turn(squad):
            return
        try:  # until it's recorded, a turn being started counts toward the squad's hourly limit
            if not await self._may_run(squad):
                return
            try:
                session = await self._ensure_session(squad, bot)
            except Exception as e:
                if transient(e):  # Tokenia down or failing: the batch waits and tries again
                    raise SessionDown(str(e) or type(e).__name__) from e
                raise
            if (worker := self.workers.get((squad_name, bot_name))) is not None:
                worker.failing_since = None
            thread = batch[0].thread
            # The user waiting on an answer goes first when Tokenia's run slots are all busy.
            priority = "high" if any(m.from_user for m in batch) else "normal"
            task = self.registry.task_by_thread(thread) if thread else None
            direct = batch[0].room
            user = localpart(self.owner(squad))
            for_user = all(m.from_user for m in batch)  # only the user's messages (no bot's): it answers them
            link = self.registry.link_by_room(direct) if direct else None  # a liaison room
            note = (self.conversation_note(bot, thread, for_user, me=squad.name if link else None)
                    if thread and (link or not direct) else None)
            c = self.registry.conversation_in(thread) if note and not for_user else None
            last = (talk.last_choice(c, squad.name if link else bot.name, user)
                    if c and c.state == "open" and c.used + 1 >= c.budget else None)
            text = turn_input(squad, batch, task, user if direct and not link else None, note,
                              self._liaison_where(squad, link, user) if link else None, last)
            response = await self._start(session, bot, text, priority, self._busy_note(squad_name, bot_name, batch))
            turn = Turn(response=response, squad=squad_name, bot=bot_name, room_id=direct or squad.room_id,
                        thread=thread, reply_to=batch[-1].event_id)
            self.registry.add_turn(turn)
        finally:
            self.governor.recorded(squad_name)
        key = (squad_name, bot_name)
        if (worker := self.workers.get(key)) is not None:
            worker.starting = None  # recorded: a restart resumes it
        if for_user:
            self._for_user.setdefault(key, set()).add((turn.room_id, thread))
        if any(m.again == "interrupted" for m in batch):
            self._carried.add(response)
        refused, steered = False, []
        try:
            refused = await self._finish(turn, batch) == "refused"
        finally:
            self._carried.discard(response)
            self._for_user.pop(key, None)  # one turn at a time: its worker runs them in turn
            steered = self._end_steered(turn)
            self._turn_over(response)
            self._notes_done(response, refused)
        if refused:  # opened in a terminal as it started: once it's closed (with what was sent into it)
            worker = self.workers.get((squad_name, bot_name))
            if worker:
                worker.pending[:0] = batch + steered

    async def _finish(self, turn: Turn, batch: list[Incoming] | None = None) -> str | None:
        """Wait for a running turn, then post its answer as the bot. (Normal turns, and any turn
        picked up again after a restart, a captain's private `ask` included.) `batch`: the messages
        it answers, known unless it was picked up after a restart."""
        result = await self._wait(turn)
        status = result.get("status")
        await self._sends_settled(turn.response)
        self._undelivered(turn, result)
        if turn.asker:  # an ask whose captain is gone (restart)
            await self._late_ask(turn, result)
            await self._after_turn(turn.squad, turn.bot, status)
            return status
        if status == "completed":
            text = output_text(result).strip()
            if text and not text.endswith(NO_REPLY):  # NO_REPLY: the bot said what it had to with tools
                if not await self._share_answer(turn, text):
                    await self._post(turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to, text)
            else:
                await self._read_only(turn, batch)
                await self._nothing_to_add(turn, batch)
        elif status == "failed":
            why = (result.get("error") or {}).get("message") or "unknown error"
            if TERMINAL_REFUSED in why:
                self._set_in_terminal((turn.squad, turn.bot), True)
                await self._after_turn(turn.squad, turn.bot, status)
                return "refused"
            code = (result.get("error") or {}).get("code")
            if code in ("usage_limited", "interrupted"):
                await self._cut_off(turn, batch, result["error"])
                await self._after_turn(turn.squad, turn.bot, status)
                return code
            await self._post(turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to,
                             f"⚠️ My turn failed: {why}", notice=True)
        # cancelled: stopped on purpose, nothing to say
        await self._after_turn(turn.squad, turn.bot, status)
        return status

    async def _share_answer(self, turn: Turn, text: str) -> bool:
        """A final answer whose first line is `📄 <title>` is shared as a document: the way for
        bots without tools (Cursor), and for any bot. False: post it as it is."""
        found = as_document(text) if self.documents else None
        if not found:
            return False
        try:
            await self.documents.share(turn.squad, turn.bot, found[0], found[1], turn.thread)
        except Exception as e:  # too long, the room gone, …: it's an answer all the same
            log.warning("couldn't share %s's answer as a document: %s", turn.bot, e)
            return False
        return True

    async def _read_only(self, turn: Turn, batch: list[Incoming] | None) -> None:
        """A turn that answered the user's message with nothing (NO_REPLY, say to an "ok") and posted
        nothing meanwhile: the bot reacts READ to it, so the user knows it was read."""
        if turn.response in self._posted_in:
            return
        mine = [m for m in batch or [] if m.from_user and m.event_id]
        bot = self.registry.bot(turn.squad, turn.bot)
        if mine and bot:
            await self._react(bot, mine[-1].room or turn.room_id, mine[-1].event_id, READ)

    def _undelivered(self, turn: Turn, result: dict) -> None:
        """Messages sent into the turn that Tokenia took but the agent never read (`undelivered_input`:
        the last n; the turn ended, or failed, first): they go in a new turn. A turn cut off or refused
        sends all of them again anyway (_cut_off, _turn); a stopped one, none."""
        n = result.get("undelivered_input")
        steered = self._steered.get(turn.response) or []
        if not isinstance(n, int) or n <= 0 or not steered or result.get("status") == "cancelled":
            return
        code = (result.get("error") or {}).get("code")
        why = (result.get("error") or {}).get("message") or ""
        if code in ("usage_limited", "interrupted") or TERMINAL_REFUSED in why:
            return
        unread, self._steered[turn.response] = steered[-n:], steered[:-n]
        self._save_steered(turn.response)
        log.info("%s/%s: %d message(s) sent into %s weren't read: a new turn", turn.squad, turn.bot, len(unread),
                 turn.response)
        worker = self.workers.setdefault((turn.squad, turn.bot), Worker())
        worker.pending += unread
        self._kick(turn.squad, turn.bot, worker)

    async def _wait(self, turn: Turn) -> dict:
        """Wait for a turn to end (with the bot shown as typing) and record how it ended.
        Always records an end, so no turn stays `running` in the registry."""
        typing = asyncio.create_task(self._typing(turn.squad, turn.bot, turn.room_id))
        if turn.asker is None:  # a private `ask` shows nothing in the room
            self._start_progress(turn)
        try:
            result = await self._client(turn.squad).wait_turn(turn.response)
        except asyncio.CancelledError:
            raise  # stop() records the cancel; close() leaves it to be resumed
        except Exception as e:
            result = {"status": "failed", "error": {"message": str(e)}}
        finally:
            typing.cancel()
            await self._set_typing(turn.squad, turn.bot, turn.room_id, False)
        status = result.get("status") or "failed"
        usage = result.get("usage") or {}
        self.registry.finish_turn(turn.response, status, usage)
        code = (result.get("error") or {}).get("code")
        await self._end_progress(turn.response, code if code in ("usage_limited", "interrupted") else status,
                                 result.get("still_running"))
        try:
            await self._note_context(turn.squad, turn.bot, usage, result.get("model"))
        except Exception:  # a gauge that can't be kept mustn't fail the turn
            log.exception("noting the context of %s failed", turn.response)
        log.info("turn %s %s/%s%s: %s, %s tokens", turn.response, turn.squad, turn.bot,
                 f" (ask from {turn.asker})" if turn.asker else "", status, usage.get("total_tokens"))
        return result

    # cut off: a plan's usage limit, or a Tokenia restart

    async def _cut_off(self, turn: Turn, batch: list[Incoming] | None, error: dict) -> None:
        """The turn stopped before it finished. Its work goes on in a turn of its own: after an
        interruption at once (only once in a row), after a limit once the plan's hold is over."""
        squad, bot = self.registry.squad(turn.squad), self.registry.bot(turn.squad, turn.bot)
        if not squad or not bot:
            return
        why = "limit" if error.get("code") == "usage_limited" else "interrupted"
        # What the user sent into the turn may not have been read before it stopped: it goes again.
        steered = [replace(m, again=why) for m in self._steered.get(turn.response, [])]
        if why == "limit":
            await self._plan_limited(squad, bot, error, hold_bot=True)
            again = [replace(m, again=why) for m in batch or []] + steered  # never seen, perhaps: again
        elif turn.response in self._carried:  # cut off again: no loop of restarts; the user decides
            if not steered:
                await self._post(turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to,
                                 "⚠️ My turn was cut off again: Tokenia restarted while it ran. Tell me when to go on.",
                                 notice=True)
                return
            # ...but what they wrote into it meanwhile is theirs to have read: it goes, without "Carry on."
            await self._post(turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to,
                             "⚠️ My turn was cut off again: Tokenia restarted while it ran. I'm taking up only what "
                             "you wrote to me meanwhile.", notice=True)
            again = steered
        else:
            await self._post(turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to,
                             "↻ My turn was cut off: Tokenia restarted while it ran. I'm carrying on where I left off.",
                             notice=True)
            again = [Incoming("squads", "Carry on.", turn.reply_to or "", turn.thread, again=why, carry_on=True,
                              room=self._direct_room(turn)),
                     *steered]  # the conversation has the batch already
        worker = self.workers.setdefault((turn.squad, turn.bot), Worker())
        worker.pending[:0] = again or [Incoming("squads", "Carry on.", turn.reply_to or "", turn.thread, again=why,
                                                room=self._direct_room(turn),
                                                carry_on=True)]
        self._kick(turn.squad, turn.bot, worker)

    # how full a bot's context is, and compacting it

    # posting

    # A long turn's progress message

    # control (service.Sessions)

    async def drop(self, squad: str, bot: str, remove: bool = False, keep: bool = False) -> str | None:
        """Stop the bot's work and delete its session, with its context (it starts over next time);
        with `remove`, the bot itself goes first, so nothing can wake it meanwhile. No turn starts
        while this runs (_settled). If Tokenia can't delete the session now (a turn still ending, the
        CLI refusing, Tokenia down), it waits in the registry and is retried until it's gone.
        With `keep`, the session isn't deleted: Tokenia keeps it under a name of its own, so a
        new bot of the same name doesn't run into it. Returns that session, or None."""
        key = (squad, bot)
        dropping = self._dropping.setdefault(key, [0, asyncio.Event()])
        dropping[0] += 1
        kept = None
        try:
            await self._drop_locks.setdefault(key, asyncio.Lock()).acquire()
        except BaseException:
            self._dropped(key, dropping)
            raise
        try:
            await self.stop(squad, bot)
            found = self.registry.bot(squad, bot)
            tokenia = self._erase_target(squad)  # where its session is
            if found and found.session and keep:  # before anything goes: if Tokenia can't, nothing does
                try:
                    await self._client(squad).rename_session(found.session, kept_name(squad, bot))
                    kept = found.session
                except TokeniaError as e:
                    if e.status != 404:
                        raise
                    log.info("%s/%s's session %s was gone already", squad, bot, found.session)
                except TokeniaGone as e:  # it stays there as it is, out of Squads' reach
                    log.warning("%s/%s's session %s is left as it is: %s", squad, bot, found.session, e)
            if found and remove:
                self.registry.delete_bot(squad, bot)
            elif found:  # its old session is off before a turn could start on it
                self.registry.set_session(squad, bot, None, None)
                self.registry.set_imported(squad, bot, None)
                self.registry.clear_mcp_token(squad, bot)
            self.registry.unset(JOINED + f"{squad}/{bot}")
            self.registry.unset(f"{GONE_FILES}{squad}/{bot}")  # a new conversation never had them
            self.registry.unset(f"{CONTEXT}{squad}/{bot}")  # a new conversation: its fill is unknown again
            if remove:
                self.limits.release(squad, bot)
            if found and found.session and not keep and not await self._erase(found.session, tokenia):
                log.warning("session %s (%s/%s) isn't deleted yet; Squads keeps trying", found.session, squad, bot)
                self.registry.set(ERASE + found.session, f"{squad}/{bot}" + (f"@{tokenia}" if tokenia else ""))
        finally:
            self._drop_locks[key].release()
            self._dropped(key, dropping)
        return kept

    def _dropped(self, key: tuple[str, str], dropping: list) -> None:
        dropping[0] -= 1
        if dropping[0] == 0:  # the last drop of this bot: turns may start again
            if self._dropping.get(key) is dropping:
                del self._dropping[key]
            dropping[1].set()

    async def stop(self, squad: str, bot: str, held: bool = True) -> int:
        """Cancel the bot's running turn and its queued messages, with those that wait for the user
        (`held`). Returns how many turns were stopped."""
        worker = self.workers.pop((squad, bot), None)
        had_pending = bool(worker and (worker.pending or worker.waiting))
        if held and self.governor.forget(squad, bot):
            had_pending = True
        self.limits.release(squad, bot)  # stopped: it doesn't wait for the user any more
        if worker:
            worker.pending.clear()
            for ask in worker.asks:
                if not ask.answer.done():
                    ask.answer.set_exception(RuntimeError(f"{bot}'s work was stopped."))
            worker.asks.clear()
            if worker.task and worker.task is not asyncio.current_task():
                worker.task.cancel()
        turns = self.registry.running_turns(squad, bot)
        rooms = {t.room_id for t in turns if t.room_id}
        for turn in turns:
            try:
                await self._client(squad).cancel_turn(turn.response)
            except Exception as e:  # Tokenia down or slow: recorded as cancelled all the same
                log.warning("couldn't cancel %s: %s", turn.response, e)
            self.registry.finish_turn(turn.response, "cancelled")
            await self._end_progress(turn.response, "cancelled")
        squad_row = self.registry.squad(squad)
        for room in sorted(rooms | ({squad_row.room_id} if squad_row and squad_row.room_id else set())):
            await self._set_typing(squad, bot, room, False)
        return len(turns) + (1 if had_pending else 0)

    async def stop_squad(self, squad: str) -> None:
        for bot in self.registry.bots(squad):
            await self.stop(squad, bot.name, held=False)  # a pause: what waits for the user still does

    # a bot's session open in the user's terminal: its turns wait

    # wakes

    def _late_answer(self, squad_name: str, bot: str, text: str, event: str, thread: str | None,
                     room: str | None = None) -> None:
        """The user answered a bot's poll after its turn moved on: it reaches the bot as a message."""
        squad = self.registry.squad(squad_name)
        user = localpart(self.owner(squad))
        direct = room if squad and room and room != squad.room_id else None
        self.deliver(squad_name, bot, Incoming(user, text, event, thread, from_user=True, room=direct))

    def _direct_room(self, turn: Turn) -> str | None:
        """The direct chat a turn answered in, or None for the squad room."""
        squad = self.registry.squad(turn.squad)
        return turn.room_id if squad and turn.room_id and turn.room_id != squad.room_id else None

    async def resume(self) -> None:
        """After a restart: go back to waiting for the turns that were still running, then let
        messages through (they wait in on_message until then)."""
        running = self.registry.running_turns()
        for key, _ in self.registry.keys(STEERED_IN):  # what was sent into them
            response = key[len(STEERED_IN):]
            if any(t.response == response for t in running):
                self._steered[response] = self._load_steered(response)
            else:  # a turn that ended meanwhile (stopped, say)
                self.registry.unset(key)
        for turn in running:
            log.info("resuming turn %s (%s/%s)", turn.response, turn.squad, turn.bot)
            self._enqueue(turn.squad, turn.bot, resume=turn)
        for key, _ in self.registry.keys(PROGRESS):  # turns Squads didn't start, shown when it stopped
            response = key[len(PROGRESS):]
            saved = self._saved_progress(response)
            if saved and saved.get("origin") and response not in self._foreign:
                self._follow_foreign(saved.get("project", ""), saved.get("bot", ""), response, saved["origin"])
        await self._tokenia_back()
        self._restore_queues()
        self.ready.set()
        if self._eraser is None:
            self._eraser = asyncio.create_task(self._erase_loop(), name="erase-sessions")
        if not self._watchers:  # one per Tokenia
            self._watchers = [asyncio.create_task(self._watch_terminals(g), name=f"terminal-watch:{g.name}")
                              for g in self.gateways]
        if self._waker is None:
            self._waker = asyncio.create_task(self._wake_loop(), name="wakes")

    async def close(self) -> None:
        """Squads stops: no turn starts from here on, the workers end (running turns go on in Tokenia, and
        are picked up again at the restart), and the messages that wait are kept. Called again on the way
        down, it adds to what was kept."""
        self._closing = True
        for task in (self._eraser, self._waker, *self._watchers):
            if task:
                task.cancel()
        self._eraser = self._waker = None
        self._watchers = []
        for worker in self.workers.values():
            if worker.task:
                worker.task.cancel()
        self._save_queues()

    def _save_queues(self) -> None:
        """Messages that wait for a bot's next turn (settling, or behind its running turn) are only in
        memory: on the way down they're saved, and given again when Squads is back. A message whose
        turn had begun to start is kept too, unless the turn is recorded (then it resumes). So is a cut-off
        turn's carry-on."""
        kept = []
        for (squad, bot), worker in self.workers.items():
            starting = worker.starting if worker.starting and not self.registry.running_turns(squad, bot) else []
            kept += [{"project": squad, "bot": bot, **m.saved()} for m in starting + worker.pending]
            worker.pending, worker.starting = [], None
        if not kept:
            return
        try:  # added to what an earlier call kept, each message once
            before = json.loads(self.registry.get(QUEUES) or "[]")
        except ValueError:
            before = []
        seen, new = {self._queued_key(m) for m in before}, []
        for m in kept:
            if (key := self._queued_key(m)) not in seen:
                seen.add(key)
                new.append(m)
        self.registry.set(QUEUES, json.dumps(before + new))
        log.info("kept %s waiting message%s for after the restart", len(new), "s" * (len(new) != 1))

    @staticmethod
    def _queued_key(m: dict) -> str:
        """The same message for the same bot: by its event, or (Squads' own, with none) all it says."""
        if m.get("event_id"):
            return json.dumps([m.get("project"), m.get("bot"), m["event_id"], bool(m.get("carry_on"))])
        return json.dumps(m, sort_keys=True)

    def _restore_queues(self) -> None:
        raw = self.registry.get(QUEUES)
        if not raw:
            return
        self.registry.unset(QUEUES)
        try:
            kept = json.loads(raw)
        except ValueError:
            return
        self._give_back(kept)
        log.info("gave %s message%s kept over the restart", len(kept), "s" * (len(kept) != 1))

    def _give_back(self, kept: list[dict]) -> None:
        """Give bots messages that were kept for them (over a restart, or until the user was back)."""
        for m in kept:
            m = dict(m)
            squad, bot = m.pop("project", None), m.pop("bot", None)
            if not self.registry.bot(squad or "", bot or ""):
                continue
            try:
                self._enqueue(squad, bot, Incoming.restored(m))
            except TypeError:
                log.warning("a kept message for %s/%s couldn't be read", squad, bot)

