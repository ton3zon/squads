"""Plans' usage limits as turns meet them: the hold on every bot on that plan (or that model), the
turns that wait behind it, and the quota check after each turn."""

from __future__ import annotations

import asyncio
import logging
import time

from ..agents import agent
from ..limits import MODEL_WINDOW, continues, hold_notice, limit_name, model_window, reset_notice, same_model
from ..registry import Bot, Squad
from ..tuning import T
from ..wakes import clock
from .state import Worker

log = logging.getLogger("squads.router")


class PlanLimits:
    """Plans' usage limits (a part of the Router: router/core.py)."""

    def _hold_of(self, squad: Squad, bot: Bot) -> tuple[str, dict] | None:
        """What a bot's turns wait behind: its plan's hold (its Tokenia's), or its model's."""
        return self.limits.active_for(self.plan_of(squad, bot.agent), bot.model)

    async def _limit_scope(self, squad: Squad, bot: Bot) -> tuple[str, dict | None, list[str] | None]:
        """Which plan a turn's usage limit holds: the whole plan, or, when the window used up is
        only its model's (Claude's weekly one for Fable) and the plan's other windows have room, just
        that model: (key, that window or None, the model ids it stops or None)."""
        plan = self.plan_of(squad, bot.agent)  # its Tokenia's plan
        gateway = self.gateway_of(squad)
        if not gateway or not bot.model or not agent(bot.agent).quota:
            return plan, None, None
        natives = await gateway.natives()
        if bot.model not in natives:
            return plan, None, None
        try:
            entries = await gateway.client.quota()
        except Exception as e:
            log.warning("quota, for %s's usage limit: %s", plan, e)
            return plan, None, None
        windows = next((q.get("windows") or [] for q in entries
                        if q.get("vendor") == bot.agent and not q.get("error")), [])
        window = model_window(windows, natives[bot.model][1])
        if not window:
            return plan, None, None
        model = window["name"].removeprefix(MODEL_WINDOW)
        ids = {i for i, (vendor, native) in natives.items() if vendor == bot.agent and same_model(model, native)}
        for other in self.gateways:  # Tokenias on the same plans may name that model otherwise
            if other is not gateway and other.plans == gateway.plans:
                ids |= {i for i, (vendor, native) in (await other.natives()).items()
                        if vendor == bot.agent and same_model(model, native)}
        return f"{plan}+{model}", window, sorted(ids)

    async def _plan_limited(self, squad: Squad, bot: Bot, error: dict, hold_bot: bool) -> tuple[str, dict]:
        """A turn met its plan's usage limit: every bot on that plan waits until it resets (or, for a
        window only its model is under, every bot on that model). In a squad that doesn't carry
        on by itself, this bot then waits for the user too. (The hold's key, the hold.)"""
        plan, window, models = await self._limit_scope(squad, bot)
        resets_at = error.get("resets_at") or (window or {}).get("resets_at")
        hold = self.limits.hit(plan, error.get("window"), resets_at, models=models)
        log.warning("%s's usage limit (%s) reached by %s/%s: on hold until %s", plan, error.get("window"),
                    squad.name, bot.name, clock(hold["until"]))
        if hold_bot and not continues(squad):
            self.limits.hold(squad.name, bot.name, plan)
        await self._tell_hold(squad, plan, hold)
        return plan, hold

    async def _tell_hold(self, squad: Squad, plan: str, hold: dict) -> None:
        if squad.room_id and self.limits.told(plan, squad.name):
            await self.matrix.notice(squad.room_id, hold_notice(plan, hold, continues(squad)))

    async def _plan_gate(self, squad_name: str, bot_name: str, worker: Worker) -> tuple[str, float] | None:
        """Before the bot's next turn: None if it may start; else why it waits (for the page) and how long
        to wait before looking again. It waits while its plan is on hold, and then, unless its squad
        carries on by itself, until the user writes to it (any of their messages waiting for it counts)."""
        squad, bot = self.registry.squad(squad_name), self.registry.bot(squad_name, bot_name)
        if not squad or not bot or not bot.agent:
            return None  # the turn sees to it
        plan, hold = self._hold_of(squad, bot) or (None, None)  # its Tokenia's, its model's
        if any(m.from_user and not m.again for m in worker.pending):
            self.limits.release(squad_name, bot_name)  # they wrote to it: it goes on once it can
        elif hold and not continues(squad):
            self.limits.hold(squad_name, bot_name, plan)
        if hold:
            await self._tell_hold(squad, plan, hold)
            return (f"until {clock(hold['until'])}, {limit_name(plan, hold.get('window'))}",
                    hold["until"] - time.time())
        if self.limits.held(squad_name, bot_name) and not continues(squad):
            return "for you, since the usage limit", T.held_check
        self.limits.release(squad_name, bot_name)
        return None

    async def _wait_gate(self, worker: Worker, wait: float) -> None:
        """Wait until the limits change, `wait` is up, or the worker has something new (a message, an
        ask, a chore)."""
        woken = asyncio.ensure_future(worker.wake.wait())
        changed = asyncio.ensure_future(self.limits.until_changed(wait))
        try:
            await asyncio.wait([woken, changed], return_when=asyncio.FIRST_COMPLETED)
        finally:
            woken.cancel()
            changed.cancel()
        worker.wake.clear()

    async def _limits_ended(self) -> None:
        """Tell the squads that heard of a hold that it's over, and who still waits for the user."""
        for plan, hold in self.limits.ended():
            log.info("%s's usage limit is over", plan)
            for name in hold.get("rooms", []):
                squad = self.registry.squad(name)
                if not squad or not squad.room_id:
                    continue
                waiting = [] if continues(squad) else self.limits.held_bots(name, plan)
                await self.matrix.notice(squad.room_id, reset_notice(plan, waiting, continues(squad)))

    async def _after_turn(self, squad_name: str, bot_name: str, status: str | None) -> None:
        if status not in ("completed", "failed"):
            return
        bot = self.registry.bot(squad_name, bot_name)
        try:
            gateway = self.gateway_of(squad_name)  # only its Tokenia's plans
            await self.governor.check_quota(bot.agent if bot else None, now=status == "failed",
                                            tokenia=gateway.plans if gateway else None)  # shared plans
        except Exception:  # an alert that can't be sent mustn't turn a good turn into a failed one
            log.exception("quota check failed")
