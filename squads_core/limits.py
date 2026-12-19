"""Plan usage limits.

A turn that ends `usage_limited` puts that plan on hold: every bot on it, in
every squad, waits until the limit resets. Then a squad set to `on_limit=continue` carries on by
itself; in any other squad, the bots that had work wait for the user to write to them.

Saved in the registry, so a hold outlives a restart:
- `limit:<plan>`: {"until", "window", "rooms"}: the hold, and the rooms told about it;
- `held:<squad>/<bot>`: the plan whose limit this bot's work waits behind, until the user writes to it.

A plan's key is its vendor (`claude`), `<tokenia>/<vendor>` for another Tokenia's plans, and
`<plan>+<model>` for a window only one model is under, such as Claude's weekly one for Fable
(`week_fable`): that hold stops only the bots on that model (`"models"`: their model ids).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time

from .agents import agent
from .keys import HELD, LIMIT
from .tuning import T
from .wakes import clock

CONTINUE = "continue"
WINDOWS = {"5h": "5-hour", "weekly": "weekly"}


MODEL_WINDOW = "week_"  # a weekly window only one model is under: week_fable (Tokenia's /v1/quota)


def split_plan(key: str) -> tuple[str, str, str]:
    """"work/claude+fable" → ("work", "claude", "fable"); "claude" → ("", "claude", "")."""
    key, _, model = key.partition("+")
    tokenia, _, vendor = key.rpartition("/")
    return tokenia, vendor, model


def model_label(model: str) -> str:
    """A model window's model as people say it: "fable" → "Fable"."""
    return model.replace("_", " ").title()


def plan_label(plan: str) -> str:
    """"Claude"; a plan on another Tokenia than the primary (`<tokenia>/<vendor>`): "Claude on work"."""
    tokenia, vendor, _ = split_plan(plan)
    return agent(vendor).label + (f" on {tokenia}" if tokenia else "")


def limit_name(plan: str, window: str | None) -> str:
    """"Claude's 5-hour limit"; "Claude's weekly usage limit for Fable"."""
    model = split_plan(plan)[2]
    return (f"{plan_label(plan)}'s {WINDOWS[window] + ' ' if window in WINDOWS else ''}usage limit"
            + (f" for {model_label(model)}" if model else ""))


def same_model(window_model: str, native: str) -> bool:
    """Whether a model window (`week_<window_model>`) is the one a model is under: "fable" and "fable",
    or "fable" and "claude-fable-5-2"."""
    native = "_" + "_".join(p for p in re.split(r"[^a-z0-9]+", native.lower()) if p) + "_"
    return bool(window_model) and f"_{window_model}_" in native


def model_window(windows: list[dict], native: str) -> dict | None:
    """When a turn met its plan's limit: the used-up window, if it's only its model's
    (`week_<model>`) and every window all models are under still has room; else None (the whole plan
    waits, as before)."""
    out = [w for w in windows if w.get("budget_left_pct", 100) <= 0 or w.get("used_pct", 0) >= 100]
    if not out or any(not str(w.get("name", "")).startswith(MODEL_WINDOW) for w in out):
        return None
    for w in out:
        if same_model(w["name"].removeprefix(MODEL_WINDOW), native):
            return w
    return None


def continues(squad) -> bool:
    """The squad's bots carry on by themselves after a limit resets (`on_limit=continue`)."""
    return bool(squad and (squad.limits or {}).get("on_limit") == CONTINUE)


class Limits:
    def __init__(self, registry):
        self.registry = registry
        self._changed = asyncio.Event()

    # the hold on a plan

    def _load(self, plan: str) -> dict | None:
        raw = self.registry.get(LIMIT + plan)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def active(self, plan: str | None, now: float | None = None) -> dict | None:
        """The plan's hold, while it lasts."""
        if not plan:
            return None
        saved = self._load(plan)
        now = time.time() if now is None else now
        return saved if saved and saved.get("until", 0) > now else None

    def active_for(self, plan: str, model: str | None, now: float | None = None) -> tuple[str, dict] | None:
        """What holds a bot on this plan and model: the plan's hold, or one of its models' that
        names the model; (its key, the hold), or None."""
        if not plan:
            return None
        if hold := self.active(plan, now):
            return plan, hold
        for key, _ in self.registry.keys(f"{LIMIT}{plan}+"):
            key = key.removeprefix(LIMIT)
            if (hold := self.active(key, now)) and model and model in hold.get("models", []):
                return key, hold
        return None

    def hit(self, plan: str, window: str | None, resets_at: float | None, now: float | None = None,
            models: list[str] | None = None) -> dict:
        """A turn ended `usage_limited`: hold the plan until it resets. `models`: for a model's own
        window (`<plan>+<model>`), the model ids it stops."""
        now = time.time() if now is None else now
        until = max(float(resets_at), now + T.min_hold) if resets_at else now + T.unknown_reset
        saved = self.active(plan, now) or {}  # one already on: keep the later reset, and who was told
        hold = {"until": max(until, saved.get("until", 0)), "window": window or saved.get("window"),
                "known": bool(resets_at) or saved.get("known", False), "rooms": saved.get("rooms", [])}
        if models is not None:
            hold["models"] = sorted(set(saved.get("models", [])) | set(models))
        self.registry.set(LIMIT + plan, json.dumps(hold))
        self._wake()
        return hold

    def told(self, plan: str, room: str) -> bool:
        """Note that the room was told about the hold. False if it already was."""
        saved = self._load(plan)
        if not saved or room in saved.get("rooms", []):
            return False
        saved.setdefault("rooms", []).append(room)
        self.registry.set(LIMIT + plan, json.dumps(saved))
        return True

    def ended(self, now: float | None = None) -> list[tuple[str, dict]]:
        """Holds whose reset time has come: forgotten here, for the caller to announce."""
        now = time.time() if now is None else now
        done = []
        for key, raw in self.registry.keys(LIMIT):
            try:
                saved = json.loads(raw)
            except ValueError:
                saved = {}
            if saved.get("until", 0) <= now:
                self.registry.unset(key)
                done.append((key.removeprefix(LIMIT), saved))
        return done

    def next_end(self) -> float | None:
        ends = []
        for _, raw in self.registry.keys(LIMIT):
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                ends.append(float(json.loads(raw).get("until", 0)))
        return min(ends) if ends else None

    # the bots that wait for the user once it resets

    def hold(self, squad: str, bot: str, plan: str) -> None:
        self.registry.set(f"{HELD}{squad}/{bot}", plan)

    def held(self, squad: str, bot: str) -> str | None:
        return self.registry.get(f"{HELD}{squad}/{bot}")

    def release(self, squad: str, bot: str) -> None:
        if self.held(squad, bot) is not None:
            self.registry.unset(f"{HELD}{squad}/{bot}")
            self._wake()

    def held_bots(self, squad: str, plan: str | None = None) -> list[str]:
        prefix = f"{HELD}{squad}/"
        return [key.removeprefix(prefix) for key, v in self.registry.keys(prefix) if plan in (None, v)]

    # waiting

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def changed(self) -> None:
        """Something that a waiting bot depends on changed (a squad's setting, say): look again."""
        self._wake()

    async def until_changed(self, timeout: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), max(0.05, timeout))


def hold_notice(plan: str, hold: dict, keeps_on: bool) -> str:
    """What a room is told when a plan's limit stops its bots."""
    when = (f"it resets at {clock(hold['until'])}" if hold.get("known")
            else f"when it resets isn't known; trying again at {clock(hold['until'])}")
    tokenia, name, model = split_plan(plan)  # a plan on another Tokenia: its squads only
    who = (f"{agent(name).label} bots" + (f" on {model_label(model)}" if model else "")
           + " wait, in every squad" + (f" on {tokenia}" if tokenia else ""))
    then = ("Then they carry on by themselves." if keeps_on else
            "Then write to them (for example `@name go on`) and they carry on; with `!squad set on_limit=continue`, "
            "they would by themselves.")
    return f"⏸️ {limit_name(plan, hold.get('window'))} is reached: {when}. Until then {who}. {then}"


def reset_notice(plan: str, waiting: list[str], keeps_on: bool) -> str:
    name = limit_name(plan, None)
    if keeps_on or not waiting:
        return f"▶️ {name} has reset" + (": the bots carry on." if keeps_on and waiting else ".")
    who = ", ".join("@" + b for b in waiting)
    return f"▶️ {name} has reset. {who} {'is' if len(waiting) == 1 else 'are'} waiting: write to them to carry on."
