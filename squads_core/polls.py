"""Polls: a bot asks the user something in the room, and waits for the vote.

Three uses, one mechanism:
- `choose`, the bot tool: a question with options. It waits up to `T.choose_wait` in the turn; a vote
  after that reaches the bot as a message.
- Claude's own question tool (`AskUserQuestion`), which Tokenia sends to Squads' permission tool:
  the same.
- Approvals, for Claude bots without yolo: Allow / Deny. No answer within `T.approve_wait` means
  no, and the poll ends.

Polls use the event types Element itself sends (`org.matrix.msc3381.poll.*`, MSC3381); votes are
accepted in that form and in the stable one (`m.poll.response`, `m.selections`). Only the squad's user
may answer: with a vote, or by replying to the poll with their own words (or, to a question, with
option numbers: "1, 3"). Element lets a vote pick one option only, and changes it with each click; a
poll that takes several (`multi`) waits `T.multi_settle` after the last vote, and says how to pick more.
Every open poll is kept in the registry (`poll:<event>`), so a vote after a
restart still reaches the bot (or, for an approval, says it came too late).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from mautrix.types import EventType

from .keys import POLL
from .tuning import T

log = logging.getLogger("squads.polls")

START = EventType.find("org.matrix.msc3381.poll.start", EventType.Class.MESSAGE)
END = EventType.find("org.matrix.msc3381.poll.end", EventType.Class.MESSAGE)
RESPONSES = ("org.matrix.msc3381.poll.response", "m.poll.response")  # unstable and stable event types
TEXT = "org.matrix.msc1767.text"

REPLY_HINT = "(reply to this poll with your answer)"  # an option that only says how to answer: no vote
MULTI_HINT = "(Several? Reply to this poll with their numbers, counting from the top, like: 1, 3)"
# "2", "1, 3", "1 and 3", "1;3." on the stripped reply; no overlapping spaces, so it can't backtrack long.
NUMBERS_RE = re.compile(r"\d{1,2}(?:(?:\s*[,;]\s*|\s+and\s+|\s+)\d{1,2})*\.?", re.I)


@dataclass
class Waiting:
    squad: str
    bot: str
    room: str
    thread: str | None
    question: str
    answers: dict[str, str]  # answer id -> label
    kind: str  # "choose" (late votes reach the bot) or "approval" (late ones are too late)
    future: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


def start_content(question: str, labels: list[str], multi: bool, thread: str | None) -> tuple[dict, dict]:
    """A poll's content, as Element sends it, and its answers by id."""
    answers = {f"a{i + 1}": label for i, label in enumerate(labels)}
    question = question if len(question) <= T.max_question else question[:T.max_question - 1] + "…"
    if multi:
        question += "\n" + MULTI_HINT
    fallback = question + "\n" + "\n".join(f"{i + 1}. {label}" for i, label in enumerate(labels))
    content = {
        "org.matrix.msc3381.poll.start": {
            "question": {TEXT: question},
            "kind": "org.matrix.msc3381.poll.disclosed",
            "max_selections": len(labels) if multi else 1,
            "answers": [{"id": key, TEXT: label} for key, label in answers.items()],
        },
        TEXT: fallback,
        "body": fallback,  # for clients that don't know polls
    }
    if thread:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread, "is_falling_back": True,
                                   "m.in_reply_to": {"event_id": thread}}
    return content, answers


def end_content(poll: str, text: str) -> dict:
    return {"m.relates_to": {"rel_type": "m.reference", "event_id": poll},
            "org.matrix.msc3381.poll.end": {}, TEXT: text, "body": text}


def vote_of(event: dict) -> tuple[str | None, list[str]]:
    """The poll a vote is for, and the answer ids chosen."""
    content = event.get("content") or {}
    poll = (content.get("m.relates_to") or {}).get("event_id")
    response = next((content[k] for k in RESPONSES if content.get(k)), None) or {}
    answers = response.get("answers") if isinstance(response, dict) else None
    if answers is None:
        answers = content.get("m.selections")  # the stable form (Matrix 1.7)
    return poll, [a for a in answers if isinstance(a, str)] if isinstance(answers, list) else []


class Polls:
    def __init__(self, registry, matrix, owner_of, deliver, user_active):
        self.registry, self.matrix = registry, matrix
        self.owner_of = owner_of  # squad name -> the squad's user (mxid)
        self.deliver = deliver  # (project, bot, text, event, thread, room): a late answer, as a message
        self.user_active = user_active  # squad -> None: the user did something there (the governor)
        self.waiting: dict[str, Waiting] = {}  # poll event -> who waits for it
        self.on_change: Callable[[], None] | None = None  # a poll was asked or ended (for Needs you)
        self._settling: dict[str, asyncio.Task] = {}  # a multi poll's latest vote, until no other follows

    async def ask(self, squad: str, bot: str, mxid: str, room: str, thread: str | None, question: str,
                  labels: list[str], multi: bool, kind: str, wait: float) -> list[str] | str | None:
        """Post a poll as the bot and wait for the user: the labels chosen, their own words (a reply), or
        None after `wait` (a `choose` poll stays open: a later vote reaches the bot as a message)."""
        content, answers = start_content(question, labels, multi, thread)
        intent = self.matrix.appservice.intent.user(mxid)
        await intent.ensure_joined(room)
        poll = await intent.send_message_event(room, START, content)
        waiting = Waiting(squad, bot, room, thread, question, answers, kind)
        self.waiting[poll] = waiting
        self.registry.set(POLL + poll, json.dumps({"project": squad, "bot": bot, "room": room, "thread": thread,
                                                 "question": question, "answers": answers, "kind": kind,
                                                 "multi": multi, "asked": time.time()}))
        self._changed()
        try:
            return await asyncio.wait_for(asyncio.shield(waiting.future), wait)
        except TimeoutError:
            if kind == "approval":
                await self._end(poll, "No answer in time: not allowed.")
            return None
        finally:
            self.waiting.pop(poll, None)

    async def on_vote(self, event: dict) -> None:
        """A poll response: the squad's user answering one of the bots' polls."""
        poll, ids = vote_of(event)
        if not poll or not ids:
            return
        saved = self._saved(poll)
        if not saved or event.get("sender") != self.owner_of(saved["project"]):
            return
        labels = [saved["answers"][i] for i in ids if i in saved["answers"] and saved["answers"][i] != REPLY_HINT]
        if not labels:
            return
        if not saved.get("multi"):
            await self._answer(poll, saved, labels, event.get("event_id") or "")
            return
        old = self._settling.pop(poll, None)  # another click: the vote so far is replaced
        if old:
            old.cancel()
        self._settling[poll] = asyncio.create_task(self._settle(poll, labels, event.get("event_id") or ""))

    async def _settle(self, poll: str, labels: list[str], event_id: str) -> None:
        await asyncio.sleep(T.multi_settle)
        self._settling.pop(poll, None)
        saved = self._saved(poll)
        if saved:
            try:
                await self._answer(poll, saved, labels, event_id)
            except Exception:
                log.exception("answering poll %s", poll)

    async def on_reply(self, poll: str, sender: str, text: str, event_id: str) -> bool:
        """The user replied to a poll with their own words: that's the answer. True if it was one."""
        saved = self._saved(poll)
        if not saved or sender != self.owner_of(saved["project"]) or not text.strip():
            return False
        await self._answer(poll, saved, picked(saved, text) or text.strip(), event_id)
        return True

    async def _answer(self, poll: str, saved: dict, answer: list[str] | str, event_id: str) -> None:
        settling = self._settling.pop(poll, None)
        if settling and settling is not asyncio.current_task():
            settling.cancel()  # replied in words after a vote: the reply is the answer
        self.registry.unset(POLL + poll)
        self.user_active(saved["project"])
        shown = answer if isinstance(answer, str) else ", ".join(answer)
        waiting = self.waiting.get(poll)
        if waiting and not waiting.future.done():  # the bot is waiting in its turn
            waiting.future.set_result(answer)
            await self._end(poll, f"Answered: {shown}", saved)
        elif saved["kind"] == "approval":  # its turn moved on: Squads restarted, or no in time
            await self._end(poll, "This came too late: the request had already ended. Ask the bot again.", saved)
        else:  # a question whose turn moved on: the answer reaches the bot as a message
            await self._end(poll, f"Answered: {shown}", saved)
            self.deliver(saved["project"], saved["bot"], f"(your question \"{saved['question']}\") {shown}",
                         event_id, saved.get("thread"), saved.get("room"))

    def open_polls(self) -> dict[str, dict]:
        """Every open poll: event -> what's saved of it. An approval counts only while its turn waits
        for it (after a restart its request is gone, and a late answer only says so)."""
        found = {}
        for key, _ in self.registry.keys(POLL):
            poll = key[len(POLL):]
            saved = self._saved(poll)
            if saved and (saved.get("kind") != "approval" or poll in self.waiting):
                found[poll] = saved
        return found

    async def dismiss(self, poll: str) -> None:
        """The user closes a question without answering it (Needs you): a bot still waiting for it
        gets no answer, as when nobody answers in time."""
        waiting = self.waiting.get(poll)
        if waiting and not waiting.future.done():
            waiting.future.set_result(None)
        await self._end(poll, "Closed without an answer.")

    def _changed(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                log.exception("telling about a poll's change")

    def _saved(self, poll: str) -> dict | None:
        """What's kept of an open poll. One whose squad or bot is gone is dropped: it isn't
        listed on Needs you, a vote on it reaches nobody, and a squad or bot made again under that name
        doesn't inherit it."""
        raw = self.registry.get(POLL + poll)
        try:
            saved = json.loads(raw) if raw else None
        except ValueError:
            return None
        if not isinstance(saved, dict) or not isinstance(saved.get("answers"), dict):
            return None
        if self._gone(saved):
            log.info("poll %s of %s/%s: its squad or bot is gone; dropped", poll, saved.get("project"),
                     saved.get("bot"))
            self.registry.unset(POLL + poll)
            self._changed()
            return None
        return saved

    def _gone(self, saved: dict) -> bool:
        """The poll's squad or bot no longer exists, or exists anew: made after the poll was asked."""
        squad = self.registry.squad(saved.get("project") or "")
        bot = self.registry.bot(squad.name, saved.get("bot") or "") if squad else None
        if not bot:
            return True
        asked = saved.get("asked")
        return isinstance(asked, (int, float)) and any(made(x.created_at) > asked for x in (squad, bot))

    async def _end(self, poll: str, text: str, saved: dict | None = None) -> None:
        """Close the poll, as the bot that asked (only its sender may), with a line saying how it ended."""
        saved = saved or self._saved(poll) or {}
        waiting = self.waiting.get(poll)
        squad = saved.get("project") or (waiting.squad if waiting else None)
        bot = saved.get("bot") or (waiting.bot if waiting else None)
        room = saved.get("room") or (waiting.room if waiting else None)
        self.registry.unset(POLL + poll)
        self._changed()
        found = self.registry.bot(squad, bot) if squad and bot else None
        if not found or not room:
            return
        try:
            await self.matrix.appservice.intent.user(found.mxid).send_message_event(room, END, end_content(poll, text))
        except Exception as e:
            log.warning("couldn't end poll %s: %s", poll, e)


def made(iso: str | None) -> float:
    """A registry time (`created_at`) as Unix time; 0 if there's none."""
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0
    except ValueError:
        return 0


def picked(saved: dict, text: str) -> list[str] | None:
    """A reply to a question that names options by number ("1, 3"): their labels. None if it's not
    that (an approval, a question without options to pick, other words, a number out of range), or if
    the options are numbers themselves ("4" of 1, 2, 4, 8 is the option 4, not the fourth)."""
    answers = list(saved["answers"].values())
    text = text.strip()
    if text in answers:
        return [text]  # an option's own words
    if (saved.get("kind") != "choose" or REPLY_HINT in answers or len(text) > T.max_numbers
            or any(a.strip().isdigit() for a in answers) or not NUMBERS_RE.fullmatch(text)):
        return None
    numbers = [int(n) for n in re.findall(r"\d+", text)]
    if not numbers or any(not 1 <= n <= len(answers) for n in numbers):
        return None
    numbers = list(dict.fromkeys(numbers))
    if len(numbers) > 1 and not saved.get("multi"):
        return None  # one to pick: their words go as they are
    return [answers[n - 1] for n in numbers]
