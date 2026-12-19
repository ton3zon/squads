"""Bots open in the user's terminal (tokenia open), and turns Squads didn't start (a channel's, or
the user's in a terminal): messages wait, and the user is told who the bot is busy with."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from ..errors import TokeniaError
from ..gateways import Gateway
from ..keys import ERASE
from ..messages import Incoming
from ..registry import Bot, Turn
from ..tokenia import ORIGIN
from ..tuning import T

log = logging.getLogger("squads.router")


class Terminals:
    """Terminals and turns from elsewhere (a part of the Router: router/core.py)."""

    def _busy_note(self, squad_name: str, bot_name: str, batch: list[Incoming]):
        """Told when the bot has been busy a while with a turn Squads didn't start: the user's
        message waits for it, however long, and they're told so once."""
        if not any(m.from_user for m in batch):
            return None

        def on_busy() -> None:
            origin = next((self._origin(r) for r, key in self._foreign.items() if key == (squad_name, bot_name)),
                          None)
            what = f"a message from `{origin}`" if origin and origin != "?" else "another turn"
            squad = self.registry.squad(squad_name)
            room = batch[0].room or (squad.room_id if squad else None)
            if room:
                task = asyncio.create_task(self._post(squad_name, bot_name, room, batch[0].thread, batch[-1].event_id,
                                                      f"⏳ Busy with {what}; yours is next.", notice=True))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
        return on_busy

    def _origin(self, response: str) -> str | None:
        saved = self._saved_progress(response)
        return saved.get("origin") if saved else None

    def _set_in_terminal(self, key: tuple[str, str], is_open: bool) -> None:
        if (key in self.in_terminal) != is_open and self.on_change:
            self.on_change()
        if is_open and key not in self.in_terminal:
            log.info("%s/%s is open in a terminal: its messages wait", *key)
            self.in_terminal.add(key)
            self.was_in_terminal.add(key)
        elif not is_open and key in self.in_terminal:
            log.info("%s/%s is back from the terminal", *key)
            self.in_terminal.discard(key)
            self._terminal_closed.setdefault(key, asyncio.Event()).set()

    async def _until_terminal_closed(self, key: tuple[str, str], session: str) -> None:
        """While the bot is open in a terminal, wait until it's closed. Tokenia's events say so at once;
        without them, Tokenia is asked every `T.back_check`, so a lost event can't hold a bot for good."""
        while key in self.in_terminal:
            back = self._terminal_closed.setdefault(key, asyncio.Event())
            back.clear()
            try:
                await asyncio.wait_for(back.wait(), T.back_check)
            except TimeoutError:
                if await self._client(key[0]).in_terminal(session) is False:  # None: Tokenia couldn't say; keep waiting
                    self._set_in_terminal(key, False)

    async def _on_session_event(self, event: dict, gateway: Gateway | None = None) -> None:
        """An event of a Tokenia's (`gateway`; the primary if not given): only its own squads' bots count."""
        session = event.get("session")
        if not session:
            return
        gateway = gateway or self.gateways.primary
        if event.get("type") == "session.released" and self.registry.get(ERASE + session) is not None:
            # a delete refused while it was open can go now (no bot has it); events keep flowing meanwhile
            task = asyncio.create_task(self.erase_pending())
            self._background.add(task)
            task.add_done_callback(self._background.discard)
        bot = self.registry.bot_by_session(session)
        if bot is None or self.gateway_of(bot.squad) is not gateway:
            return  # not one of Squads' sessions on this Tokenia
        if event.get("type") == "session.turn.started":
            self._turn_seen(bot, event)
            return  # (its end is seen by the task that waits for it)
        key = (bot.squad, bot.name)
        if event.get("type") == "session.opened":
            self._set_in_terminal(key, True)
        elif event.get("type") == "session.released":
            self._set_in_terminal(key, False)

    def _turn_seen(self, bot: Bot, event: dict) -> None:
        """A turn began on a bot's session (or was running when the events were joined). One Squads
        didn't start, a channel's, gets a 📨 note in the bot's direct chat."""
        response, origin = event.get("response"), event.get("origin")
        if not isinstance(response, str) or response in self._foreign:
            return
        if isinstance(origin, str) and (origin == ORIGIN or origin.startswith(ORIGIN + ":")):
            return  # one of ours
        if not origin and any(t.response == response for t in self.registry.running_turns(bot.squad, bot.name)):
            return  # ours too: a turn from before turns had origins
        self._follow_foreign(bot.squad, bot.name, response, origin if isinstance(origin, str) and origin else "?")

    def _follow_foreign(self, squad: str, bot: str, response: str, origin: str) -> None:
        self._foreign[response] = (squad, bot)
        task = asyncio.create_task(self._foreign_turn(squad, bot, response, origin), name=f"foreign-{response}")
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        if self.on_change:
            self.on_change()

    async def _foreign_turn(self, squad_name: str, bot_name: str, response: str, origin: str) -> None:
        """Show a turn Squads didn't start until it ends: live like any long turn, then one line. Its
        answer isn't posted: the bot answers the channel through the channel's own tools."""
        try:
            squad, bot = self.registry.squad(squad_name), self.registry.bot(squad_name, bot_name)
            saved = self._saved_progress(response)  # shown already, before a restart
            room = (saved["room"] if saved else None) or (bot.dm_room if bot else None) or (
                squad.room_id if squad else None)
            if not room:
                return
            log.info("turn %s on %s/%s from %s", response, squad_name, bot_name, origin)
            turn = Turn(response=response, squad=squad_name, bot=bot_name, room_id=room)
            self._start_progress(turn, origin)
            try:
                result = await self._client(squad_name).wait_turn(response)
            except asyncio.CancelledError:
                raise  # Squads stopping: picked up again at start (resume)
            except TokeniaError as e:
                result = {"status": "failed", "error": {"message": e.message}}
            except Exception as e:
                result = {"status": "failed", "error": {"message": str(e)}}
            status = result.get("status") or "failed"
            code = (result.get("error") or {}).get("code")
            await self._end_progress(response, code if code in ("usage_limited", "interrupted") else status,
                                     result.get("still_running"))
            log.info("turn %s on %s/%s from %s: %s", response, squad_name, bot_name, origin, status)
            if usage := result.get("usage"):
                with contextlib.suppress(Exception):
                    await self._note_context(squad_name, bot_name, usage, result.get("model"))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("following %s's turn %s", bot_name, response)
        finally:
            if self._foreign.get(response) == (squad_name, bot_name):
                del self._foreign[response]
                if self.on_change:
                    self.on_change()

    async def _watch_terminals(self, gateway: Gateway | None = None) -> None:
        """Follow a Tokenia's session events (each has a watcher) for as long as Squads runs,
        reconnecting when they stop."""
        gateway = gateway or self.gateways.primary
        while True:
            try:
                # It starts with what's open now; a terminal closed while it was down: _until_terminal_closed.
                async for event in gateway.client.session_events():
                    await self._on_session_event(event, gateway)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("Tokenia %s's session events: %s; trying again shortly", gateway.name, e)
            await asyncio.sleep(T.watch_retry)
