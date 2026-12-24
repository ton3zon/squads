"""Needs you: what waits on the user, one list per account, and a watchdog for quiet turns.

Needs you lists only what the user has to decide or do: approvals, questions, conversations that ask
for them, documents, blocked tasks, requests for a bot, bots whose messages wait for them and paused
squads. What's only worth knowing (a quiet turn, a task nothing moves, a bot open in their terminal)
goes under Worth a look, after it: it's never counted on the page's tab.

The list is worked out each time from what Squads already records, so an answered poll, a resumed squad
or a turn that does something again simply drops off. Only a captain's request for a new bot is
recorded for it (`request:` in the registry), since nothing else remembers one.

It shows in two places: a pinned message in the account's control room, edited only when the list
changes (so it never notifies), and the page's Needs you tab, where items can be acted on. The watchdog
adds one thing: a running turn with no activity for T.stall seconds is listed, and one still quiet after
T.stall_tell is told to the user once, with a mention in the control room. It never stops anything by
itself: a long build is quiet too.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime

from .errors import UserError
from .keys import NEEDS, NUDGED, REQUEST
from .mxids import localpart
from .progress import one_line
from .service import tokenia_refusal
from .tuning import T

log = logging.getLogger("squads.attention")

DECIDE = ("approval", "question", "talk", "doc", "blocked", "request", "held", "paused")  # the user's to decide or do
LOOK = ("quiet", "idle", "terminal")  # worth a look: never counted, never a mention but a long-quiet turn's
ORDER = DECIDE + LOOK


def needing(items: list) -> list:
    """The items that need the user, without those only worth a look."""
    return [i for i in items if i.kind in DECIDE]


@dataclass
class Item:
    kind: str  # one of DECIDE or LOOK
    squad: str
    text: str  # one line of Markdown
    key: str  # what the page's actions name: "<kind>:<id>"
    room: str | None = None
    event: str | None = None  # what it's about: a poll, a task's thread, a progress message
    bot: str | None = None  # the bot it's about, if one
    since: float | None = None
    actions: tuple[str, ...] = ()  # what the page offers: stop, dismiss, resume, nudge, go_on
    page: str | None = None  # a view of the page it's best seen in, e.g. "#/squad/web/doc/3"


def stamp(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except ValueError:
        return None


def clock(when: float | None) -> str:
    if not when:
        return ""
    then = time.localtime(when)
    same_day = time.strftime("%Y%m%d", then) == time.strftime("%Y%m%d")
    return time.strftime("%H:%M" if same_day else "%b %d %H:%M", then)


class Attention:
    def __init__(self, config, registry, matrix, router, tools):
        self.config, self.registry, self.matrix = config, registry, matrix
        self.router, self.tools = router, tools
        self.polls = router.polls
        self._told: set[str] = set()  # quiet turns the user has been told about (their item keys)
        self._shown: dict[str, str] = {}  # account -> the pinned message's text
        self._poke = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # the list

    def items(self, owner: str) -> list[Item]:
        """Everything waiting on this account: what needs it, most urgent first, then what's worth a look."""
        squads = {p.name: p for p in self.registry.squads() if self.router.owner(p) == owner}
        if not squads:
            return []
        user = localpart(owner)
        found: list[Item] = []
        found += self._quiet_turns(squads)
        found += self._polls(squads)
        found += self._conversations(squads)
        found += self._tasks(squads, user)
        found += self._requests(squads)
        found += self._docs(squads)
        found += self._holds(squads)
        for p in squads.values():
            if p.paused:
                why = self._blocked(p)  # its owner may not resume it
                found.append(Item("paused", p.name, f"⏸️ **{p.name}** is paused: {p.paused}" + (f". {why}" if why else ""),
                                  f"paused:{p.name}", p.room_id, actions=() if why else ("resume",)))
        for squad, bot in sorted(self.router.in_terminal):
            if squad in squads:
                worker = self.router.workers.get((squad, bot))
                waiting = len(worker.pending) if worker else 0
                found.append(Item("terminal", squad, f"🖥 **{bot}** in **{squad}** is open in your terminal"
                                  + (f": {waiting} message{'s' * (waiting != 1)} wait" if waiting else ""),
                                  f"terminal:{squad}/{bot}", bot=bot))
        return sorted(found, key=lambda i: (ORDER.index(i.kind), i.since or 0))

    def _holds(self, squads: dict) -> list[Item]:
        """Rooms where the bots went on too long without the user: their next messages wait."""
        found = []
        for room, hold in self.router.governor.holds().items():
            squad, where = self.registry.squad_by_room(room), ""
            if not squad:
                link = self.registry.link_by_room(room)
                squad = self.registry.squad(link.a) if link and link.state == "open" else None
                where = f" (liaison room with {link.b})" if link else ""
            if not squad or squad.name not in squads or squad.paused:  # paused: that's the line to act on
                continue
            waiting = len({m.get("event_id") for m in hold["messages"]})
            wait = (f"{waiting} message{'s' * (waiting != 1)} wait{'s' * (waiting == 1)}" if waiting else
                    "their next messages wait")
            found.append(Item("held", squad.name, f"⏸️ The bots in **{squad.name}**{where} went on a long time "
                              f"without you: {wait} until you write to them", f"held:{room}", room,
                              hold.get("event"), since=hold.get("since"), actions=("go_on",)))
        return found

    def _blocked(self, squad) -> str | None:
        """Why its owner can't resume it: its Tokenia isn't theirs to use."""
        return tokenia_refusal(self.config, self.registry, self.router.gateways, squad)

    def _quiet_turns(self, squads: dict) -> list[Item]:
        asking = {(w.squad, w.bot) for w in self.polls.waiting.values()}  # waiting on the user: a question
        found = []
        for turn in self.registry.running_turns():
            progress = (self.router._progress.get(turn.response) or (None, None))[0]
            quiet = progress.quiet_for() if progress else None
            if turn.squad not in squads or quiet is None or quiet < T.stall or (turn.squad, turn.bot) in asking:
                continue
            step = progress.step()
            saved = self.router._saved_progress(turn.response) or {}
            found.append(Item("quiet", turn.squad, f"⏰ **{turn.bot}** in **{turn.squad}** has shown no "
                              f"activity for {int(quiet // 60)} min" + (f" · {step}" if step else ""),
                              f"quiet:{turn.response}", saved.get("room") or turn.room_id,
                              saved.get("event") or turn.reply_to, bot=turn.bot, since=time.time() - quiet,
                              actions=("stop",)))
        return found

    def _polls(self, squads: dict) -> list[Item]:
        found = []
        for poll, saved in self.polls.open_polls().items():
            squad = saved.get("project")
            if squad not in squads:
                continue
            question = one_line(saved.get("question") or "", T.needs_question)
            if saved.get("kind") == "approval":
                found.append(Item("approval", squad, f"🔐 **{saved.get('bot')}** in **{squad}** asks: {question}",
                                  f"approval:{poll}", saved.get("room"), poll, bot=saved.get("bot"),
                                  since=saved.get("asked")))
            else:
                found.append(Item("question", squad, f"❓ **{saved.get('bot')}** in **{squad}** asks: {question}",
                                  f"question:{poll}", saved.get("room"), poll, bot=saved.get("bot"),
                                  since=saved.get("asked"), actions=("dismiss",)))
        return found

    def _conversations(self, squads: dict) -> list[Item]:
        """Conversations between bots that asked the user: held until the user answers in the thread,
        or acts here."""
        found = []
        for c in self.registry.conversations(states=("held",)):
            if c.squad not in squads:
                continue
            found.append(Item("talk", c.squad, f"🙋 **{c.by}** in **{c.squad}** needs you in conversation "
                              f"💬 #{c.id} ({one_line(c.topic, T.needs_short)}): {one_line(c.summary or '', T.needs_summary)}",
                              f"talk:{c.id}", c.room_id, c.thread, bot=c.by, since=stamp(c.updated_at),
                              actions=("reset", "more", "close")))
        return found

    def stalled(self, squads: dict) -> list[tuple]:
        """Tasks waiting on a bot that does nothing about them: (task, the bot, since). Assigned or
        working, on its owner; in review, on the bot that gave it out (only bots open tasks)."""
        found = []
        for name, p in squads.items():
            if p.paused:
                continue
            for task in self.registry.tasks(name, ("review", "assigned", "working")):
                bot = task.created_by if task.state == "review" else task.owner
                if task.state == "review" and not self.registry.bot(name, bot or ""):
                    continue
                updated = stamp(task.updated_at)
                if self._idle(name, bot, updated):
                    found.append((task, bot, updated))
        return found

    def nudged(self, task) -> bool:
        """Squads nudged the task's bot since the task last moved."""
        return self.registry.get(f"{NUDGED}{task.id}") == task.updated_at

    async def nudge_stalled(self, squads: dict, user: str) -> None:
        """Nudge each stalled task's bot once, as Squads: only if that doesn't move it does it go on
        Needs you, where the user can nudge it again. A task that moved forgets its nudge."""
        for key, value in self.registry.keys(NUDGED):
            task = self.registry.task(int(key[len(NUDGED):])) if key[len(NUDGED):].isdigit() else None
            if not task or task.updated_at != value or task.state not in ("review", "assigned", "working"):
                self.registry.unset(key)
        for task, bot, since in self.stalled(squads):
            if self.nudged(task):
                continue
            self.registry.set(f"{NUDGED}{task.id}", task.updated_at)
            try:
                await self.tools.remind(task, bot, clock(since))
            except Exception as e:
                log.warning("couldn't nudge %s about task #%s: %s", bot, task.id, e)

    def _tasks(self, squads: dict, user: str) -> list[Item]:
        found = []
        for task, bot, since in self.stalled(squads):
            if not self.nudged(task):
                continue  # Squads nudges it first
            name = task.squad
            what = (f"has waited for **{bot}**'s review since {clock(since)}" if task.state == "review" else
                    f"is `{task.state}` for **{bot}**, but nothing has moved it since {clock(since)}")
            found.append(Item("idle", name, f"💤 Task #{task.id} in **{name}** {what}, even after a nudge from "
                              "Squads", f"idle:{task.id}", squads[name].room_id, task.thread, bot=bot, since=since,
                              actions=("nudge",)))
        # Every blocked task, whoever opened it: only bots open tasks, and what blocks one
        # may be the user's to give. Reviews wait on the bot that gave the task out: the nudge above.
        for name, p in squads.items():
            for task in self.registry.tasks(name, ("blocked",)):
                what = f"#{task.id} in **{name}** ({one_line(task.title, T.needs_title)})"
                head = f"**{task.owner}** is blocked on task {what}" if task.owner else f"Task {what} is blocked"
                why = one_line(task.note, T.needs_summary) if task.note else "no reason given"
                found.append(Item("blocked", name, f"⛔ {head}: {why}", f"blocked:{task.id}", p.room_id, task.thread,
                                  bot=task.owner, since=stamp(task.updated_at)))
        return found

    def _idle(self, squad: str, bot: str | None, updated: float | None) -> bool:
        """Nothing is running, queued or due for the bot, and the task hasn't changed in a while."""
        if not bot or not updated or time.time() - updated < T.idle_task:
            return False
        if self.registry.running_turns(squad, bot) or self.registry.wakes(squad, bot):
            return False
        if self.router.governor.kept_for(squad, bot):  # its work waits for the user, on Needs you
            return False
        worker = self.router.workers.get((squad, bot))
        return not (worker and (worker.pending or worker.waiting)) and (squad, bot) not in self.router.in_terminal

    def _docs(self, squads: dict) -> list[Item]:
        """Documents shared for the user to read, until they comment, approve or dismiss."""
        found = []
        for name, p in squads.items():
            for doc in self.registry.docs(name, ("review",)):
                found.append(Item("doc", name, f"📄 **{doc.bot}** in **{name}** shared {one_line(doc.title, T.needs_title)}"
                                  f" (v{doc.version}) for you to read", f"doc:{doc.id}", doc.room or p.room_id,
                                  doc.card,
                                  bot=doc.bot, since=stamp(doc.updated_at), actions=("dismiss",),
                                  page=f"#/squad/{name}/doc/{doc.id}"))
        return found

    def _requests(self, squads: dict) -> list[Item]:
        found = []
        for key, raw in self.registry.keys(REQUEST):
            squad = key[len(REQUEST):].rsplit(":", 1)[0]
            try:
                saved = json.loads(raw)
            except ValueError:
                saved = None
            if not isinstance(saved, dict) or not self.registry.squad(squad):
                self.registry.unset(key)  # unreadable, or its squad is gone
                continue
            joined = [b for b in self.registry.bots(squad) if (stamp(b.created_at) or 0) > saved.get("at", 0)]
            if joined:  # a bot came after the request: it's answered
                self.registry.unset(key)
                continue
            if squad in squads:
                found.append(Item("request", squad, f"🙋 **{saved.get('bot')}**, captain of **{squad}**, asks for "
                                  f"a new bot: {one_line(saved.get('role') or 'member', T.needs_short)}",
                                  f"request:{key[len(REQUEST):]}", bot=saved.get("bot"), since=saved.get("at"),
                                  actions=("dismiss",)))
        return found

    # the pinned message, and the watchdog

    def poke(self) -> None:
        """Something changed: look again soon."""
        self._poke.set()

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.create_task(self._run(), name="needs-you")
            self.poke()  # a first look right away: the pinned lists are brought up to date at start

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._poke.wait(), T.needs_patrol)
            await asyncio.sleep(T.needs_settle)
            self._poke.clear()
            try:
                await self.patrol()
            except Exception:
                log.exception("looking at what needs the user")

    async def patrol(self) -> None:
        """Tell each account about quiet turns, once, and bring its pinned list up to date."""
        async with self._lock:
            running = {f"quiet:{t.response}" for t in self.registry.running_turns()}
            self._told &= running  # a turn that ended: forgotten
            for account in self.registry.accounts():
                if not account.control_room or account.suspended_at:
                    continue
                await self.nudge_stalled({p.name: p for p in self.registry.squads()
                                          if self.router.owner(p) == account.mxid},
                                         localpart(account.mxid))
                items = self.items(account.mxid)
                for item in items:
                    if (item.kind == "quiet" and item.key not in self._told
                            and time.time() - (item.since or time.time()) >= T.stall_tell):
                        self._told.add(item.key)
                        await self._tell(account, item)
                await self._pin(account, items)

    async def _tell(self, account, item: Item) -> None:
        link = f" [Its progress]({self.link(item)})." if item.event else ""
        try:
            await self.matrix.notice(account.control_room, (
                f"@{account.mxid.split(':')[0].lstrip('@')} {item.text}.{link} It may just be a long step; if "
                f"it's stuck, `bot stop {item.squad} {item.bot}` here, or Stop under Needs you on the Squads page."),
                mention=account.mxid)
        except Exception as e:
            log.warning("couldn't tell %s about a quiet turn: %s", account.mxid, e)

    async def _pin(self, account, items: list[Item]) -> None:
        text = self.render(items)
        if self._shown.get(account.mxid) == text:
            return
        key = NEEDS + account.mxid
        event = self.registry.get(key)
        try:
            if event:
                try:
                    await self.matrix.edit_notice(account.control_room, event, text)
                except Exception as e:  # the message is gone (deleted, or the room changed): a new one
                    log.info("Needs you message of %s: %s; posting a new one", account.mxid, e)
                    event = None
            if not event:
                event = await self.matrix.notice(account.control_room, text)
                self.registry.set(key, event)
                await self.matrix.pin(account.control_room, event)
            self._shown[account.mxid] = text
        except Exception as e:  # a convenience: never in the way of anything else
            log.warning("Needs you message of %s: %s", account.mxid, e)

    def render(self, items: list[Item]) -> str:
        if not items:
            return "📌 **Needs you** · nothing right now."
        needs, look = needing(items), [i for i in items if i.kind in LOOK]
        lines = ["📌 **Needs you**", ""] + [self._line(i) for i in needs] if needs else [
            "📌 **Needs you** · nothing right now."]
        if look:
            lines += ["", "**Worth a look**", ""] + [self._line(i) for i in look]
        lines += ["", "_Also on the Squads page, under Needs you._"]
        return "\n".join(lines)

    def _line(self, item: Item) -> str:
        line = f"- {item.text}"
        if item.since and item.kind not in ("quiet", "idle"):  # theirs say how long already
            line += f" · since {clock(item.since)}"
        if item.page and self.config.page_address:
            line += f" · [open]({self.config.page_address.rstrip('/')}/{item.page})"
        elif item.room and item.event:
            line += f" · [open]({self.link(item)})"
        return line

    def link(self, item: Item) -> str:
        return f"https://matrix.to/#/{item.room}/{item.event}?via={self.config.server_name}"

    # the page's actions

    async def act(self, owner: str, key: str, action: str) -> str:
        """Do what the page asked for one of this account's items; refuses anything not in its list."""
        item = next((i for i in self.items(owner) if i.key == key), None)
        if item and item.kind == "paused" and action == "resume" and (why := self._blocked(
                self.registry.squad(item.squad))):  # its Tokenia allowed, also when the list was shown before
            raise UserError(why)
        if not item or action not in item.actions:
            raise UserError("That's no longer waiting on you.")
        kind, _, ident = key.partition(":")
        if action == "dismiss" and kind == "question":
            await self.polls.dismiss(ident)
            text = "Closed the question without an answer."
        elif action == "dismiss" and kind == "doc":
            self.tools.documents.dismiss(self.registry.doc(int(ident)))
            text = "Dismissed it: it's back on the list with its next version."
        elif action == "dismiss" and kind == "request":
            self.registry.unset(REQUEST + ident)
            text = "Dismissed the request."
        elif action == "stop":
            await self.router.stop(item.squad, item.bot)
            text = f"Stopped {item.bot}."
        elif action == "resume":
            await self.router.governor.resume(self.registry.squad(item.squad))
            text = f"Resumed {item.squad}."
        elif action == "go_on":
            self.router.governor.user_wrote(ident)
            text = f"The bots in {item.squad} go on."
        elif action == "nudge":
            text = await self.tools.user_task(item.squad, int(ident), "nudge")
        elif kind == "talk":
            text = await self.router.user_conversation(owner, int(ident), action)
        else:
            raise UserError("That's no longer waiting on you.")
        self.router.governor.user_active(item.squad)
        self.poke()
        return text
