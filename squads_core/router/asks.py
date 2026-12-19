"""A captain's private question to a member (crew tool `ask`): run as the member's turn and answered
within the captain's, or later in the task's thread."""

from __future__ import annotations

import asyncio
import logging

from .. import conversations as talk
from ..errors import ToolError
from ..limits import limit_name
from ..messages import message_line
from ..registry import Bot, Conversation, Squad, Task, Turn
from ..tokenia import output_text
from ..wakes import clock
from .state import TERMINAL_REFUSED, Ask, Worker

log = logging.getLogger("squads.router")


class Asks:
    """Captains' private questions (a part of the Router: router/core.py)."""

    async def ask(self, squad: str, bot: str, asker: str, prompt: str, timeout: float,
                  task: Task | None = None) -> str | None:
        """Run one turn on the member's session and return its answer, or None if it takes longer
        than `timeout`: then the answer is posted in the squad room, to the asker, when it comes.
        The question and its answer are recorded in the squad room as a conversation of one message:
        in `task`'s thread, or a thread of their own."""
        if self._closing:
            raise ToolError("Squads is stopping: ask again once it's back.")
        answer = asyncio.get_running_loop().create_future()
        answer.add_done_callback(lambda f: f.cancelled() or f.exception())  # read even if nobody waits
        worker = self.workers.setdefault((squad, bot), Worker())
        worker.asks.append(Ask(asker, prompt, answer, task))
        self._enqueue(squad, bot)
        try:
            return await asyncio.wait_for(asyncio.shield(answer), timeout)
        except TimeoutError:
            answer.cancel()  # nobody waits any more: the turn posts its answer in the room instead
            return None
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if answer.cancelled() and not (me and me.cancelling()):  # the member was stopped
                raise ToolError(f"{bot}'s work was stopped before it answered.") from None
            answer.cancel()  # the asker's call went away: the turn posts its answer in the room
            raise

    async def _ask_turn(self, squad_name: str, bot_name: str, ask: Ask) -> None:
        await self._settled((squad_name, bot_name))
        squad = self.registry.squad(squad_name)
        bot = self.registry.bot(squad_name, bot_name)
        if not squad or not bot:
            raise ToolError(f"{bot_name} can't take questions now.")
        if not await self.governor.allow_turn(squad):
            raise ToolError(f"squad {squad_name} is paused.")
        try:  # until the answer's turn is recorded, it counts toward the squad's hourly limit
            if not await self._may_run(squad):
                raise ToolError(f"squad {squad_name} is paused.")
            if found := self._hold_of(squad, bot):  # its Tokenia's plan, or its model's window
                plan, hold = found
                raise ToolError(f"{bot_name} can't answer now: {limit_name(plan, hold.get('window'))} is "
                                f"reached, until {clock(hold['until'])}.")
            session = await self._ensure_session(squad, bot)
            record = await self._record_ask(squad, bot_name, ask)
        except BaseException:
            self.governor.recorded(squad_name)
            raise
        try:
            await self._ask_answer(squad, bot, session, ask, record)
        except BaseException as e:
            if (isinstance(e, asyncio.CancelledError) and self._closing
                    and any(t.asker == ask.asker for t in self.registry.running_turns(squad_name, bot_name))):
                raise  # Squads stopping: the turn goes on, and is picked up again at the restart
            if record and record.state != "closed":  # no answer is coming: the record says so
                record.state, record.by = "closed", "squads"
                record.summary = talk.summary_of(f"no answer: {str(e) or 'stopped'}")
                self.registry.update_conversation(record)
                self._changed()
            raise

    async def _ask_answer(self, squad: Squad, bot: Bot, session: str, ask: Ask,
                          record: Conversation | None) -> None:
        squad_name, bot_name = squad.name, bot.name
        text = (f"[Squads · squad {squad.name} · a private question from your captain {ask.asker}. "
                f"Your answer goes back to {ask.asker} only, not to the chat: answer it directly.]\n"
                + message_line(ask.asker, ask.prompt))
        try:  # allowed by the governor in ask: counted from the check until it's recorded
            response = await self._start(session, bot, text, "high")
            turn = Turn(response=response, squad=squad_name, bot=bot_name, room_id=squad.room_id,
                        asker=ask.asker)
            self.registry.add_turn(turn)
        finally:
            self.governor.recorded(squad_name)
        result = {}
        try:
            result = await self._wait(turn)
        finally:
            why = (result.get("error") or {}).get("message") or ""
            self._joined_done(response, squad_name, bot_name, TERMINAL_REFUSED in why, bot.imported or session)
            self._turn_over(response)  # what was kept about it while it ran
        status = result.get("status")
        await self._after_turn(squad_name, bot_name, status)
        error = result.get("error") or {}
        if status == "failed" and error.get("code") == "usage_limited":
            plan, hold = await self._plan_limited(squad, bot, error, hold_bot=False)  # nothing to carry on: an error
            limit = limit_name(plan, hold.get("window"))
            raise ToolError(f"{bot_name} can't answer now: {limit} is reached, until {clock(hold['until'])}.")
        if status != "completed":
            why = error.get("message") or status
            raise ToolError(f"{bot_name}'s turn {why}.")
        text = output_text(result).strip() or "(no answer)"
        late = ask.answer.done()
        if not late:
            ask.answer.set_result(text)
        await self._answer_ask(squad, bot_name, ask, record, text, late)

    async def _record_ask(self, squad: Squad, bot: str, ask: Ask) -> Conversation | None:
        """Post a captain's private question in the squad room as a notice (it wakes nobody), and record
        it as a conversation of one message."""
        thread = ask.task.thread if ask.task else None
        event = await self._post(squad.name, ask.asker, squad.room_id, thread, None,
                                 f"❓ Private question to @{bot} (answered within {ask.asker}'s turn):\n\n{ask.prompt}",
                                 notice=True)
        if not event:
            return None
        return self.registry.add_conversation(squad.name, squad.room_id, thread or event, ask.asker,
                                              talk.topic_of(ask.prompt), 1, [bot], kind="ask",
                                              task=ask.task.id if ask.task else None)

    async def _answer_ask(self, squad: Squad, bot: str, ask: Ask, record: Conversation | None, text: str,
                          late: bool) -> None:
        """Its answer goes in the same thread. A late one (the asker stopped waiting) is a message to the
        asker, which wakes it; otherwise a notice, since the asker has it already."""
        thread = record.thread if record else None
        if late:
            await self._post(squad.name, bot, squad.room_id, thread, None,
                             f"@{ask.asker} (the answer to your question)\n\n{text}", extra={talk.BYPASS: True})
        else:
            await self._post(squad.name, bot, squad.room_id, thread, None, text, notice=True)
        if record:
            record.used, record.counts[bot] = 1, 1
            record.state, record.by, record.summary = "closed", bot, talk.summary_of(text)
            self.registry.update_conversation(record)
            self._changed()

    async def _run_ask(self, squad_name: str, bot_name: str, ask: Ask) -> None:
        try:
            await self._ask_turn(squad_name, bot_name, ask)
        except asyncio.CancelledError:
            if not ask.answer.done():
                ask.answer.cancel()
            raise
        except Exception as e:
            log.exception("ask for %s in %s failed", bot_name, squad_name)
            if not ask.answer.done():
                ask.answer.set_exception(e)
            elif (squad := self.registry.squad(squad_name)) and squad.room_id:
                # the asker was told the answer would come in the room: it won't
                await self._post(squad_name, bot_name, squad.room_id, None, None,
                                 f"@{ask.asker} I couldn't finish answering your question: {e}", notice=True)

    async def _late_ask(self, turn: Turn, result: dict) -> None:
        """A captain's `ask` picked up after a restart has ended: its answer goes to the asker in the ask's
        thread, outside the conversation rules (BYPASS), and its record is closed."""
        record = self._ask_record(turn)
        thread = record.thread if record else None
        if result.get("status") == "completed":
            text = output_text(result).strip() or "(no answer)"
            await self._post(turn.squad, turn.bot, turn.room_id, thread, None,
                             f"@{turn.asker} (the answer to your question)\n\n{text}", extra={talk.BYPASS: True})
            summary, by = talk.summary_of(text), turn.bot
        else:
            why = (result.get("error") or {}).get("message") or result.get("status") or "unknown error"
            if result.get("status") == "failed":
                await self._post(turn.squad, turn.bot, turn.room_id, thread, None,
                                 f"@{turn.asker} I couldn't finish answering your question: {why}", notice=True)
            summary, by = talk.summary_of(f"no answer: {why}"), "squads"
        if record:
            if by == turn.bot:
                record.used, record.counts[turn.bot] = 1, 1
            record.state, record.by, record.summary = "closed", by, summary
            self.registry.update_conversation(record)
            self._changed()

    def _ask_record(self, turn: Turn) -> Conversation | None:
        """The record of the `ask` a turn answers: the asker's latest still open to that bot."""
        return next((c for c in self.registry.conversations(turn.squad, states=("open",))
                     if c.kind == "ask" and c.opener == turn.asker and turn.bot in c.counts
                     and c.room_id == turn.room_id), None)
