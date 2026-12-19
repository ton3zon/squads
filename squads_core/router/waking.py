"""Wakes: the turns bots asked for at a time, started when they're due."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from ..messages import Incoming
from ..tuning import T
from ..wakes import next_due, wake_message

log = logging.getLogger("squads.router")


class Waking:
    """Starting the turns of wakes (a part of the Router: router/core.py)."""

    def fire_wakes(self, now: float | None = None) -> int:
        """Start the turns of the wakes that are due. A paused or closed squad's wait until it's open again
        (still due then, they go off once). Returns how many went off."""
        now = time.time() if now is None else now
        fired = 0
        for wake in self.registry.wakes():
            if wake.due > now:
                break  # in order of when they're due
            squad = self.registry.squad(wake.squad)
            if not squad or squad.paused or not squad.room_id:
                continue
            bot = self.registry.bot(squad.name, wake.bot)
            room = wake.room if bot and wake.room and wake.room == bot.dm_room else None  # its chat, if open
            self.deliver(squad.name, wake.bot, Incoming("squads", wake_message(wake), "", wake.thread, room=room))
            self.registry.wake_fired(wake.id, next_due(wake, now))
            log.info("wake #%s of %s/%s went off", wake.id, wake.squad, wake.bot)
            fired += 1
        return fired

    def _next_look(self, now: float | None = None) -> float:
        """Seconds until the wake loop looks again: the next wake or limit end, at most T.wake_check. Wakes
        due already wait for their squad to open (they'd have gone off otherwise): the regular check finds
        them then, so they don't make the loop spin."""
        now = time.time() if now is None else now
        upcoming = [w for w in self.registry.wakes() if w.due > now][:1]
        ends = [e for e in [self.limits.next_end()] if e]
        return min([T.wake_check] + [max(1.0, w.due - now) for w in upcoming] + [max(1.0, e - now) for e in ends])

    async def _wake_loop(self) -> None:
        while True:
            try:
                self.fire_wakes()
            except Exception:
                log.exception("starting wakes failed")
            try:
                await self._limits_ended()
            except Exception:
                log.exception("announcing the end of a usage limit failed")
            self.wakes_changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wakes_changed.wait(), self._next_look())
