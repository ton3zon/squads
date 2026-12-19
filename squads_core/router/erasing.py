"""Sessions to delete in Tokenia: a removed bot's, retried until Tokenia lets them go."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

from ..errors import TokeniaError
from ..keys import ERASE, SCOPE, TOOLS
from ..tuning import T

log = logging.getLogger("squads.router")


class Erasing:
    """Deleting sessions in Tokenia (a part of the Router: router/core.py)."""

    def _erase_target(self, squad: str) -> str | None:
        """Which Tokenia a squad's sessions are on, as a session to delete records it: None for the
        primary."""
        found = self.registry.squad(squad)
        gateway = self.gateways.of(found)
        if gateway is None:
            return found.tokenia  # gone from the config: still that one's
        return None if gateway.primary else gateway.name

    async def _erase(self, session: str, tokenia: str | None = None) -> bool:
        """Delete a session in its Tokenia (`tokenia`: None for the primary), which erases its conversation
        too. False if it couldn't now. A Tokenia gone from the config: it's left there."""
        gateway = self.gateways.get(tokenia)
        if gateway is None:
            log.warning("session %s is on Tokenia %s, which isn't in the config any more: left there", session, tokenia)
            return False
        for attempt in range(T.erase_tries):
            try:
                await gateway.client.delete_session(session)
                self.registry.unset(SCOPE + session)
                self.registry.unset(TOOLS + session)
                return True
            except (TokeniaError, aiohttp.ClientError, TimeoutError) as e:
                log.info("deleting session %s: %s", session, e)
                if attempt < T.erase_tries - 1:
                    await asyncio.sleep(T.erase_wait)  # e.g. a cancelled turn still ending
        return False

    async def erase_pending(self) -> int:
        """Retry the sessions that couldn't be deleted. Returns how many are still left."""
        left = 0
        for key, owner in self.registry.keys(ERASE):
            session = key.removeprefix(ERASE)
            if self.registry.get(key) is None:  # called off meanwhile (taken over again by an import)
                continue
            _, _, tokenia = owner.partition("@")  # "squad/bot@tokenia"; none: the primary
            if await self._erase(session, tokenia or None):
                self.registry.unset(key)
                log.info("deleted session %s (%s), left over from before", session, owner)
            else:
                left += 1
        return left

    async def _erase_loop(self) -> None:
        while True:
            try:
                await self.erase_pending()
            except Exception:
                log.exception("retrying session deletes failed")
            await asyncio.sleep(T.erase_every)
