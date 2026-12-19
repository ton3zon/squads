"""The governor: keeps bots from running away with a squad, and tells the user when it steps in.

Three checks, with limits per squad (`squad set <name> key=value`):
- **Bot-only chains:** bot-to-bot messages passed on in a room without the user writing. Past
  `chain`, the room holds bot messages until the user writes there again.
- **Repeats:** a bot sending the same message again within one chain means no progress.
  The second repeat pauses the squad.
- **Pace:** turns per hour (`turns_per_hour`). Over it, the squad pauses.
A paused squad starts no turns; its running turns are stopped. `squad resume` lifts it; a squad paused
because its owner may not use its Tokenia, or is suspended, resumes by itself once that changes.

It also watches the plans' usage windows (Tokenia's `/v1/quota`, Claude Code and Codex) after each
turn, and alerts the user once per window when one runs low or runs out. It doesn't count tokens or
act on the quota itself: how to spend a plan is the user's choice. (A plan's usage limit, once met,
is limits.py's.)
"""

from __future__ import annotations

import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from .agents import agent
from .config import Config
from .gateways import GONE, NOT_ALLOWED
from .keys import RESUMED, ROOM_HELD
from .limits import MODEL_WINDOW, model_label
from .mxids import localpart
from .registry import Registry, Squad
from .tuning import T

log = logging.getLogger("squads.governor")

# 0 means no limit.
LIMIT_KEYS = ("chain", "turns_per_hour")  # a squad's own limits; their defaults are in tuning (T.chain, …)
LIMIT_HELP = {
    "chain": "bot-to-bot messages in a row without you",
    "turns_per_hour": "bot turns per hour",
}


def since(delta: timedelta) -> str:
    return (datetime.now(UTC) - delta).isoformat(timespec="seconds")


def normalize(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def when(ts: int | None) -> str:
    if not ts:
        return "soon"
    at = datetime.fromtimestamp(ts).astimezone()
    return at.strftime("%H:%M") if at.date() == datetime.now().astimezone().date() else at.strftime("%a %H:%M")


def tokens(n: int | float) -> str:
    """12,345 → '12k'; 1,000,000 → '1M'."""
    if n >= 999_500:  # what would round to 1000k is 1M
        return f"{n / 1_000_000:.1f}".removesuffix(".0") + "M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(int(n))


def on_tokenias(q: dict) -> str:
    """" on work" for a plan entry from another Tokenia; " on main and lab" for plans they
    share; "" with one Tokenia."""
    names = q.get("tokenias") or ([q["tokenia"]] if q.get("tokenia") else [])
    return " on " + " and ".join(names) if names else ""


def quota_lines(entries: list[dict]) -> list[str]:
    """One line per vendor: each window's budget left and when it resets."""
    lines = []
    for q in entries:
        name = q["vendor"] + (f" ({q['plan']})" if q.get("plan") else "") + on_tokenias(q)
        if q.get("error"):
            lines.append(f"- {name}: unknown ({q['error']})")
            continue
        windows = [f"{w['name']} {w['budget_left_pct']:.0f}% left, resets {when(w.get('resets_at'))}"
                   for w in q.get("windows") or []]
        lines.append(f"- {name}: " + ("; ".join(windows) or "no windows"))
    return lines


class Governor:
    def __init__(self, config: Config, registry: Registry, matrix):
        self.config = config
        self.registry = registry
        self.matrix = matrix  # needs notice() and control_room_of()
        self.stop_squad: Callable[[str], Awaitable[None]] | None = None  # set by the router
        self.quota: Callable[[], Awaitable[list[dict]]] | None = None  # set by the router: Tokenia.quota
        self.on_change: Callable[[], None] = lambda: None  # a squad paused or resumed (for Needs you)
        self.quota_checked: dict[str, float] = {}  # vendor -> when it was last checked
        self.quota_alerted: set[tuple] = set()  # (vendor, window, resets_at, level) already told
        self.chain: dict[str, int] = defaultdict(int)  # room -> bot messages since the user wrote
        # rooms holding bot messages until the user writes; kept in kv over a restart
        self.held: set[str] = {k.removeprefix(ROOM_HELD) for k, _ in registry.keys(ROOM_HELD)}
        self.recent: dict[str, deque[tuple[str, str]]] = defaultdict(lambda: deque(maxlen=T.repeat_memory))
        self.repeats: dict[str, list[str]] = defaultdict(list)  # room -> the bots that repeated, in order
        # turns let start but not recorded yet (Tokenia may be slow to start them), so that bots starting
        # at once can't all pass the hourly limit: each counts until recorded, or for an hour at most
        self.starting: dict[str, list[float]] = defaultdict(list)

    @staticmethod
    def limits(squad: Squad) -> dict[str, int]:
        return {k: squad.limits.get(k, getattr(T, k)) for k in LIMIT_KEYS}

    def _hold(self, room: str) -> None:
        self.held.add(room)
        self.registry.set(ROOM_HELD + room, "1")

    # checks

    def user_wrote(self, room: str) -> None:
        """The user wrote in the room (to a bot or not): a new chain starts."""
        self.chain[room] = 0
        if room in self.held:
            self.held.discard(room)
            self.registry.unset(ROOM_HELD + room)
        self.recent[room].clear()
        self.repeats[room].clear()

    async def allow_message(self, squad: Squad, room: str, sender_bot: str | None, text: str) -> bool:
        """Called for each squad-room message that would wake bots. False: don't pass it on."""
        if sender_bot is None:  # the user wrote: a new chain starts
            self.user_wrote(room)
            if squad.paused:
                await self.matrix.notice(room, f"⏸️ This squad is paused ({squad.paused}), so no bot "
                                               f"was asked. Resume it with `!squad resume`.")
                return False
            return True
        if squad.paused or room in self.held:
            return False

        key = normalize(text)
        if key and (sender_bot, key) in self.recent[room]:
            self.repeats[room].append(sender_bot)
            if len(self.repeats[room]) >= T.repeats_to_pause:
                bots = list(dict.fromkeys(self.repeats[room]))
                who = (f"{bots[0]} kept repeating itself" if len(bots) == 1
                       else f"{' and '.join(bots)} kept repeating themselves")
                await self.pause(squad, who)
                return False
        self.recent[room].append((sender_bot, key))

        self.chain[room] += 1
        chain = self.limits(squad)["chain"]
        if chain and self.chain[room] > chain:
            self._hold(room)
            await self.matrix.notice(room, f"⏸️ The bots have messaged each other {chain} times without you, "
                                           "so I've stopped passing their messages on (they stay here). "
                                           "Write anything here to let them go on.")
            await self.alert(f"⏸️ **{squad.name}**: the bots messaged each other {chain} times without you. "
                             "They're waiting for you in the squad room.", squad)
            return False
        return True

    async def allow_turn(self, squad: Squad) -> bool:
        """Called before each turn starts. False: don't start it (the squad is or gets paused)."""
        if squad.paused:
            return False
        limits = self.limits(squad)
        # Only turns since the squad was last resumed count, or resuming would pause it again at once
        #. Both are UTC ISO stamps of the same form, so the later is the larger.
        start = max(since(timedelta(hours=1)), self.registry.get(RESUMED + squad.name) or "")
        starting = self.starting[squad.name]
        starting[:] = [t for t in starting if t > time.monotonic() - 3600]
        if limits["turns_per_hour"] and \
                self.registry.turns_since(squad.name, start) + len(starting) >= limits["turns_per_hour"]:
            await self.pause(squad, f"{limits['turns_per_hour']} turns in the last hour")
            return False
        starting.append(time.monotonic())
        return True

    def recorded(self, squad: str) -> None:
        """A turn allow_turn let start is recorded now (it counts as a turn from here), or didn't start."""
        if self.starting[squad]:
            self.starting[squad].pop(0)

    async def check_quota(self, vendor: str | None, now: bool = False, tokenia: str | None = None) -> None:
        """After a turn: alert once per window that runs low (behind its pace) or runs out. `tokenia`:
        the squad's, whose plans only are checked; None: every Tokenia's."""
        if not self.quota or not vendor or not agent(vendor).quota:
            return
        checked = f"{tokenia}/{vendor}" if tokenia else vendor
        if not now and time.monotonic() - self.quota_checked.get(checked, -T.quota_every) < T.quota_every:
            return
        self.quota_checked[checked] = time.monotonic()
        try:
            entries = await self.quota()
        except Exception as e:
            log.warning("quota: %s", e)
            return
        for q in entries:
            if q.get("vendor") != vendor or q.get("error"):
                continue
            if tokenia and q.get("tokenia") not in (None, tokenia):  # another Tokenia's plan
                continue
            where = on_tokenias(q)
            plan = vendor + where  # "claude on work", "claude on main and lab" (shared plans)
            for w in q.get("windows") or []:
                left, pace = w.get("budget_left_pct", 100), w.get("time_left_pct", 0)
                model = str(w.get("name", "")).removeprefix(MODEL_WINDOW) if str(w.get("name", "")).startswith(MODEL_WINDOW) else ""
                if left <= 0:
                    level = "out"
                    who = (f"{vendor} bots on {model_label(model)}{where} will fail until then: move them to "
                           f"another model (`bot set <squad> <bot> model=…`)" if model else  # only that model's
                           f"{vendor} bots{where} will fail until then: pause their squads, or add bots "
                           f"on another agent (`bot add <squad> <bot> agent=…`)")
                    text = (f"⛽ **{plan}**'s `{w['name']}` window is used up until {when(w.get('resets_at'))}. "
                            f"Turns of {who}.")
                elif left < T.quota_low and left < pace:
                    level = "low"
                    text = (f"⛽ **{plan}**'s `{w['name']}` window has {left:.0f}% left with {pace:.0f}% of "
                            f"its time to go (resets {when(w.get('resets_at'))}), so it will run out early "
                            f"at this pace. `usage` shows every window.")
                else:
                    continue
                key = (q.get("tokenia"), vendor, w["name"], w.get("resets_at"), level)
                if key not in self.quota_alerted:
                    self.quota_alerted.add(key)
                    await self.alert(text)

    # pausing

    async def pause(self, squad: Squad, reason: str, by_user: bool = False) -> None:
        squad = self.registry.squad(squad.name) or squad
        if squad.paused:
            return
        squad.paused = reason
        self.registry.save_squad(squad)
        log.warning("paused %s: %s", squad.name, reason)
        self.on_change()
        if self.stop_squad:
            await self.stop_squad(squad.name)
        if squad.room_id and reason == NOT_ALLOWED:  # only the admin lets it go on
            await self.matrix.notice(squad.room_id, f"⏸️ Paused: {reason}. The bots stopped; they go on "
                                     "when the admin allows its Tokenia for this account again.")
        elif squad.room_id and reason == GONE:
            await self.matrix.notice(squad.room_id, f"⏸️ Paused: {reason}. The bots stopped; they go on "
                                     "when the admin puts it back in the config and restarts Squads.")
        elif squad.room_id:
            await self.matrix.notice(squad.room_id, f"⏸️ Paused: {reason}. The bots stopped; "
                                     f"resume with `!squad resume` here, or `squad resume {squad.name}` in the control room.")
        if not by_user:
            await self.alert(f"⏸️ Paused **{squad.name}**: {reason}. Its bots stopped. "
                             f"`squad resume {squad.name}` lets them go on; `squad set {squad.name} …` "
                             "changes the limits.", squad)

    async def resume(self, squad: Squad) -> None:
        squad.paused = None
        self.registry.save_squad(squad)
        # The pace starts over. To the microsecond, so a turn of the same second before it sorts first.
        self.registry.set(RESUMED + squad.name, datetime.now(UTC).isoformat())
        self.on_change()
        # A fresh start in every room of the squad: its own and its liaison rooms.
        for room in [squad.room_id] + [link.room_id for link in self.registry.links(squad.name)]:
            if room:
                self.user_wrote(room)
        if squad.room_id:
            await self.matrix.notice(squad.room_id, "▶️ Resumed. Messages go to the bots again.")

    async def alert(self, text: str, squad: Squad | None = None) -> None:
        """A message that mentions the user, so it notifies: in the squad owner's control room, or for
        the plans (shared by everyone), in the admin's."""
        owner = (squad.owner if squad else None) or self.config.admin
        room = self.matrix.control_room_of(owner)
        if room:
            user = localpart(owner)
            await self.matrix.notice(room, f"@{user} {text}", mention=owner)
