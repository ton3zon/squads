"""How full each bot's context is, and compacting it (Tokenia's compact)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from ..errors import TokeniaError
from ..governor import tokens
from ..keys import CONTEXT
from ..registry import Bot, Squad, Turn
from ..tuning import T
from .state import Worker

log = logging.getLogger("squads.router")


class Contexts:
    """Bots' contexts (a part of the Router: router/core.py)."""

    def context_of(self, squad: str, bot: str) -> dict | None:
        """The bot's context as its last turn left it: {"used", "window", "model", "at", "warned"}."""
        raw = self.registry.get(f"{CONTEXT}{squad}/{bot}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    async def _note_context(self, squad_name: str, bot_name: str, usage: dict, model: str | None = None,
                            warn: bool = True) -> None:
        used, window = usage.get("context_tokens"), usage.get("context_window")
        if not used or not window:
            return  # unknown (Cursor), or not given yet (OpenCode just after compacting)
        before = self.context_of(squad_name, bot_name) or {}
        full = used / window >= T.context_warn
        record = {"used": used, "window": window, "model": model or before.get("model"), "at": time.time(),
                  "warned": full and (before.get("warned", False) or warn)}
        self.registry.set(f"{CONTEXT}{squad_name}/{bot_name}", json.dumps(record))
        squad = self.registry.squad(squad_name)
        if warn and full and not before.get("warned") and squad and squad.room_id:
            await self.matrix.notice(squad.room_id, (
                f"📦 @{bot_name}'s context is {used / window:.0%} full ({tokens(used)} of {tokens(window)} tokens). "
                f"`!compact {bot_name}` summarizes it now, to free room; otherwise its CLI compacts on its own "
                "once it's full."))

    async def context(self, squad: Squad, bot: Bot) -> dict | None:
        """The bot's context, from Tokenia when it can say (terminal use included), else as last noted."""
        if bot.session:
            try:
                found = (await self._client(squad).get_session(bot.session)).get("context") or {}
            except Exception as e:
                log.warning("couldn't read %s's context: %s", bot.name, e)
                found = {}
            if found.get("used_tokens") and found.get("window"):
                await self._note_context(squad.name, bot.name, {
                    "context_tokens": found["used_tokens"], "context_window": found["window"]},
                    found.get("model"), warn=False)
        return self.context_of(squad.name, bot.name)

    def compact(self, squad: Squad, bot: Bot, keep: str | None = None) -> bool:
        """Compact the bot's conversation, once what it's doing now is done. Its result is posted in the
        room. True: it waits behind the bot's work."""
        worker = self.workers.setdefault((squad.name, bot.name), Worker())
        busy = self.busy(squad.name, bot.name)
        worker.chores.append(lambda: self._compact(squad.name, bot.name, keep))
        self._kick(squad.name, bot.name, worker)
        return busy

    async def _compact(self, squad_name: str, bot_name: str, keep: str | None) -> None:
        squad, bot = self.registry.squad(squad_name), self.registry.bot(squad_name, bot_name)
        if not squad or not squad.room_id or not bot or not bot.session:
            return

        def say(text: str):
            return self.matrix.notice(squad.room_id, text)
        await self._until_terminal_closed((squad_name, bot_name), bot.session)  # not while it's open in a terminal
        before = self.context_of(squad_name, bot_name) or {}
        try:
            client = self._client(squad)
            response = await client.compact(bot.session, keep)
        except TokeniaError as e:
            await say(f"⚠️ Couldn't compact @{bot_name}'s conversation: {e.message}")
            return
        except Exception as e:  # Tokenia unreachable, say
            log.warning("compacting %s/%s: %s", squad_name, bot_name, e)
            await say(f"⚠️ Couldn't compact @{bot_name}'s conversation: Tokenia didn't answer "
                      f"({e or type(e).__name__}).")
            return
        turn = Turn(response=response, squad=squad_name, bot=bot_name, room_id=squad.room_id)
        try:
            result = await client.wait_turn(response)
        except asyncio.CancelledError:
            if not self._closing:  # stop(): compacting stops too; Squads stopping lets it finish
                with contextlib.suppress(Exception):
                    await client.cancel_turn(response)
            raise
        except Exception as e:
            result = {"status": "failed", "error": {"message": str(e)}}
        usage = result.get("usage") or {}
        self.registry.add_turn(turn)  # what it cost is counted, as for any turn
        self.registry.finish_turn(response, result.get("status") or "failed", usage)
        if result.get("status") != "completed":
            why = (result.get("error") or {}).get("message") or result.get("status")
            await say(f"⚠️ Couldn't compact @{bot_name}'s conversation: {why}")
            return
        await self._note_context(squad_name, bot_name, usage, result.get("model"), warn=False)
        after = usage.get("context_tokens")
        was = f"{tokens(before['used'])} → " if before.get("used") else ""
        size = (f": {was}{tokens(after)} tokens" + (f" of {tokens(usage['context_window'])}"
                if usage.get("context_window") else "")) if after else "; its new size shows after its next turn"
        await say(f"🗜️ Compacted @{bot_name}'s conversation{size}.")
