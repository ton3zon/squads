"""A long turn's progress message: posted once a turn runs a while, edited as Tokenia's live events
come in, and left as a one-line summary when it ends."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from mautrix.types import EventType

from .. import markdown
from ..errors import TokeniaError, TokeniaGone
from ..keys import PROGRESS
from ..progress import Progress
from ..progress import edit_every as progress_every
from ..registry import Turn
from ..tuning import T

log = logging.getLogger("squads.router")


class ProgressMessages:
    """Progress messages of long turns (a part of the Router: router/core.py)."""

    def _start_progress(self, turn: Turn, origin: str = "") -> None:
        """`origin`: a turn Squads didn't start, shown at once as who started it."""
        old = self._progress.pop(turn.response, None)
        if old:
            old[1].cancel()
        saved = self._saved_progress(turn.response)
        progress = (Progress(started=saved["started"], origin=saved.get("origin") or origin) if saved
                    else Progress(origin=origin))
        task = asyncio.create_task(self._show_progress(turn, progress, saved), name=f"progress-{turn.response}")
        self._progress[turn.response] = (progress, task)

    def _saved_progress(self, response: str) -> dict | None:
        raw = self.registry.get(PROGRESS + response)
        try:
            saved = json.loads(raw) if raw else None
        except ValueError:
            return None
        return saved if isinstance(saved, dict) and saved.get("event") and saved.get("room") else None

    async def _show_progress(self, turn: Turn, progress: Progress, saved: dict | None) -> None:
        """Post the progress message once the turn has run a while, then keep it up to date. The turn's
        stream is read only from then (it replays from the start), so short turns hold no connection."""
        reader = None
        try:
            if saved:  # resumed after a restart: the message is there already
                event = saved["event"]
                reader = asyncio.create_task(self._read_progress(turn.squad, turn.response, progress))
            else:
                # The stream is read from a little before, so the first look has what it has done so far.
                # A channel's turn is shown at once: the user hasn't heard of it otherwise.
                after = 0.0 if progress.origin else T.progress_after
                await asyncio.sleep(max(0.0, after - T.progress_read_first - (time.time() - progress.started)))
                reader = asyncio.create_task(self._read_progress(turn.squad, turn.response, progress))
                await asyncio.sleep(max(0.0, after - (time.time() - progress.started)))
                # Posted and saved together, even if the turn ends meanwhile: _end_progress waits for it,
                # so the message never stays "working".
                sending = self._sending[turn.response] = asyncio.ensure_future(self._post_progress(turn, progress))
                event = await asyncio.shield(sending)
                if not event:
                    return
            shown = progress.version
            while True:
                await asyncio.sleep(progress_every(time.time() - progress.started))
                if progress.version != shown:
                    shown = progress.version
                    await self._edit_progress(turn.squad, turn.bot, turn.room_id, event, progress.render())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("progress message for %s", turn.response)
        finally:
            if reader:
                reader.cancel()

    async def _post_progress(self, turn: Turn, progress: Progress) -> str | None:
        try:
            event = await self._send_progress(turn, progress.render())
            if event:
                self.registry.set(PROGRESS + turn.response, json.dumps(
                    {"room": turn.room_id, "event": event, "bot": turn.bot, "project": turn.squad,
                     "started": progress.started, **({"origin": progress.origin} if progress.origin else {})}))
            return event
        finally:
            self._sending.pop(turn.response, None)

    async def _read_progress(self, squad: str, response: str, progress: Progress) -> None:
        """Follow the turn's live events (on its squad's Tokenia) into `progress`, picking up after a break
        in the stream."""
        last: int | None = None
        while True:
            try:
                async for event in self._client(squad).follow_turn(response, last):
                    if isinstance(event.get("sequence_number"), int):
                        last = event["sequence_number"]
                    progress.following = True
                    progress.feed(event)
                progress.following = False
                return  # the turn ended
            except asyncio.CancelledError:
                progress.following = False
                raise
            except TokeniaError as e:
                progress.following = False
                if e.status < 500:
                    return  # Tokenia doesn't know it (any more): the message keeps what it had
                await asyncio.sleep(T.progress_retry)  # Tokenia's own trouble: try again shortly, not at once
            except TokeniaGone:
                progress.following = False
                return
            except Exception as e:
                progress.following = False
                log.debug("following %s: %s; trying again", response, e)
                await asyncio.sleep(T.progress_retry)

    async def _end_progress(self, response: str, status: str, still_running: list | None = None) -> None:
        """The turn ended: its progress message becomes a one-line summary."""
        progress, task = self._progress.pop(response, (None, None))
        if task:
            task.cancel()
        sending = self._sending.get(response)
        if sending:  # being posted right now: it's saved once it's there
            with contextlib.suppress(Exception):
                await sending
        saved = self._saved_progress(response)
        if not saved:
            return
        self.registry.unset(PROGRESS + response)
        progress = progress or Progress(started=saved.get("started") or time.time())
        await self._edit_progress(saved.get("project", ""), saved.get("bot", ""), saved["room"], saved["event"],
                                  progress.summary(status, still_running))

    def _progress_content(self, text: str) -> dict:
        return {"msgtype": "m.notice", "body": text, "format": "org.matrix.custom.html",
                "formatted_body": markdown.render(text), "m.mentions": {}}  # never pings anyone

    async def _send_progress(self, turn: Turn, text: str) -> str | None:
        found = self.registry.bot(turn.squad, turn.bot)
        if not found:
            return None
        content = self._progress_content(text)
        if turn.thread:
            content["m.relates_to"] = {"rel_type": "m.thread", "event_id": turn.thread, "is_falling_back": True,
                                       "m.in_reply_to": {"event_id": turn.reply_to or turn.thread}}
        try:
            return await self.matrix.appservice.intent.user(found.mxid).send_message_event(
                turn.room_id, EventType.ROOM_MESSAGE, content)
        except Exception as e:
            log.warning("couldn't post %s's progress: %s", turn.bot, e)
            return None

    async def _edit_progress(self, squad: str, bot: str, room: str, event: str, text: str) -> None:
        found = self.registry.bot(squad, bot)
        new = self._progress_content(text)
        content = {**new, "body": f"* {text}", "m.new_content": new,
                   "m.relates_to": {"rel_type": "m.replace", "event_id": event}}
        if not found:  # removed meanwhile: only its sender may edit a message, so it stays as it was
            return
        try:
            await self.matrix.appservice.intent.user(found.mxid).send_message_event(room, EventType.ROOM_MESSAGE, content)
        except Exception as e:
            log.warning("couldn't update %s's progress: %s", bot, e)
