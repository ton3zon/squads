"""Conversations between bots: opening them, counting their messages against the budget, and closing
them (conversations.py has the rules)."""

from __future__ import annotations

import logging

from mautrix.types import MessageEvent

from .. import conversations as talk
from ..errors import UserError
from ..messages import Incoming, lead_split
from ..mxids import localpart
from ..registry import Bot, Conversation, Link, Squad, Task, Turn
from ..tuning import T

log = logging.getLogger("squads.router")


class Talks:
    """Conversations between bots (a part of the Router: router/core.py)."""

    async def _converse(self, squad: Squad, evt: MessageEvent, members: dict[str, Bot], sender: str,
                        thread: str | None, targets: set[str], body: str) -> set[str]:
        """A bot's message in the squad room, under the conversation rules: it opens its thread's
        conversation, counts in it, or closes, extends or holds it. Returns the bots it still wakes."""
        flags = getattr(evt.content, "unrecognized_", None) or {}
        if flags.get(talk.BYPASS):
            return targets  # a late answer to a captain's `ask`: not part of any conversation
        if squad.paused:
            return targets  # nothing is passed on (the governor says so): nothing to record
        # Events are handled concurrently: each conversation is read, changed and saved with no await in
        # between, so two messages at once are both counted. The awaits (tags, notices) come after.
        _, rest = lead_split(body)
        c = self.registry.conversation_in(thread) if thread else None
        if c and c.room_id != evt.room_id:
            # A thread from another room (its root isn't here): not counted in that room's conversation,
            # and none is opened, which would take that thread's over.
            log.warning("%s/%s posted %s under thread %s of another room", squad.name, sender, evt.event_id,
                        thread)
            return targets
        if flags.get(talk.STATUS):  # a task's state change: it wakes whom it names and never counts
            self._labels[evt.event_id] = "a task update: not counted"
            if not targets:
                return targets
            if c and c.state == "open":
                for name in targets:
                    c.counts.setdefault(name, 0)
                self.registry.update_conversation(c)
            elif flags.get(talk.HANDOFF) and thread and (c is None or c.state == "closed"):
                task = self.registry.task_by_thread(thread)
                c = self._open(squad, evt.room_id, thread, sender, rest, talk.opening("", False), targets, task, c)
                await self._tag(evt.room_id, evt.event_id, f"0/{c.budget}")
            return targets
        if flags.get(talk.FOR_USER) and not targets:
            return targets  # its answer to the user, where they asked: no bot's, and not counted
        if not targets and c and c.state == "open":
            targets = {n for n in c.counts if n in members} - {sender}  # naming nobody: the others in it
        if c is None or c.state == "closed":
            if not targets:
                return targets
            asked_again = talk.OPENING_RE.match(rest)
            if c and not asked_again:  # a closed conversation's thread: only a new budget opens it again
                log.info("%s/%s: conversation #%s is closed, so %s wakes nobody", squad.name, sender, c.id,
                         evt.event_id)
                await self._say(evt.room_id, (
                    f"💬 Conversation #{c.id} is closed, so this woke nobody. To ask again here, add a budget: "
                    f"`@{sorted(targets)[0]} [2] …`."), thread=thread)
                return set()
            opening = talk.opening(rest, members[sender].captain)
            task = self.registry.task_by_thread(thread) if thread else None
            c = self._open(squad, evt.room_id, thread or evt.event_id, sender, rest, opening, targets, task, c)
            self._labels[evt.event_id] = (f"opening 💬 #{c.id}: up to {c.budget} message{'s' * (c.budget != 1)} may "
                                          "follow, all of you together")
            await self._tag(evt.room_id, evt.event_id, f"0/{c.budget}")
            if opening.note:
                await self._say(evt.room_id, f"💬 Conversation #{c.id} may take {c.budget} "
                                         f"message{'s' * (c.budget != 1)}: {opening.note}.", thread=c.thread)
            return targets
        if c.state == "held":
            return set()  # it waits for the user
        c.used += 1
        c.counts[sender] = c.counts.get(sender, 0) + 1
        for name in targets:
            c.counts.setdefault(name, 0)
        kind, after = talk.decision(rest, anywhere=True)
        last = c.used >= c.budget
        tag, used, budget = f"{c.used}/{c.budget}", c.used, c.budget
        if kind == "extend" and last and not c.extended_by(sender):
            why = talk.summary_of(next((line for line in after.splitlines() if line.strip()), ""), T.talk_why)
            c.extended.append({"bot": sender, "why": why or "no reason given"})
            c.budget += T.talk_extend
            wakes = targets
        elif kind == "ask":
            c.state, c.by, c.summary = "held", sender, talk.summary_of(after) or "(no reason given)"
            wakes = set()
        elif kind == "close" or last:
            c.state, c.by = "closed", sender if kind == "close" else "squads"
            c.summary = talk.summary_of(after if kind == "close" else rest) or "(closed without a summary)"
            log.info("%s: conversation #%s closed by %s after %s of %s", squad.name, c.id, c.by, c.used, c.budget)
            wakes = {c.opener} - {sender} if c.opener in members else set()  # it goes on with its own work
        else:
            wakes = targets
        self._labels[evt.event_id] = talk.label(c, used, budget, kind)
        self.registry.update_conversation(c)
        await self._tag(evt.room_id, evt.event_id, tag)
        if c.state == "closed":
            await self._say(evt.room_id, (
                f"💬 Conversation #{c.id} closed by {c.by} after {c.used} of {c.budget} messages." if c.by != "squads"
                else f"💬 Conversation #{c.id} closed: its {c.budget} messages are used."), thread=c.thread)
        if c.state != "open":
            self._changed()
        if c.state == "held":
            await self._tell_held(squad, c)
        return wakes

    def _open(self, squad: Squad, room_id: str, thread: str, opener: str, rest: str, opening: talk.Opening,
              targets: set[str], task: Task | None, closed: Conversation | None) -> Conversation:
        """Open a thread's conversation: a new one, or (`closed`) the same one again for another round."""
        if closed is None:
            c = self.registry.add_conversation(squad.name, room_id, thread, opener, talk.topic_of(rest),
                                               opening.budget, sorted(targets), opening.reason,
                                               task=task.id if task else None)
            log.info("%s: %s opened conversation #%s (%s messages)", squad.name, opener, c.id, c.budget)
        else:
            c = closed
            c.budget, c.used, c.extended, c.reason = opening.budget, 0, [], opening.reason
            c.state, c.by, c.summary = "open", None, None
            # This round's: its close wakes the bot that asked again, and the headers name it.
            c.opener, c.topic = opener, talk.topic_of(rest)
            for name in (opener, *targets):
                c.counts.setdefault(name, 0)
            self.registry.update_conversation(c)
            log.info("%s: %s opened conversation #%s again (%s messages)", squad.name, opener, c.id, c.budget)
        self._changed()
        return c

    async def task_ended(self, task: Task) -> Conversation | None:
        """A task is done or cancelled: its thread's conversation closes with it, if it's still open
        or waiting for the user. Returns the conversation it closed."""
        c = self.registry.conversation_in(task.thread) if task.thread else None
        if not c or c.state == "closed":
            return None
        c.state, c.by = "closed", "task"
        c.summary = talk.summary_of(f"task #{task.id} {task.state}" + (f": {task.note}" if task.note else ""))
        self.registry.update_conversation(c)
        log.info("%s: conversation #%s closed: task #%s is %s", c.squad, c.id, task.id, task.state)
        self._changed()
        await self._say(c.room_id, f"💬 Conversation #{c.id} closed: task #{task.id} is {task.state}.",
                                 thread=c.thread)
        return c

    async def _user_in_conversation(self, evt: MessageEvent, thread: str) -> None:
        """The user wrote in a conversation's thread: a closed or held one opens again, with a fresh budget."""
        c = self.registry.conversation_in(thread)
        if c and c.state != "open" and c.room_id == evt.room_id:
            self.reopen(c, T.talk_default)
            await self._tag(evt.room_id, evt.event_id, f"0/{c.budget}")

    def reopen(self, c: Conversation, budget: int, more: bool = False) -> None:
        """Open a conversation again: a fresh budget, or (`more`) that many messages more."""
        if more:
            c.budget = c.used + budget
        else:
            c.budget, c.used, c.extended = budget, 0, []
        c.state, c.by, c.summary = "open", None, None
        self.registry.update_conversation(c)
        self._changed()

    async def user_conversation(self, owner: str, conversation_id: int, action: str) -> str:
        """The user's answer to a conversation that asked them (Needs you): `reset` (a fresh budget),
        `more` (T.talk_extend more messages) or `close`. The bot that asked goes on, unless it's closed."""
        c = self.registry.conversation(conversation_id)
        if not c or c.state != "held":
            raise UserError("That conversation doesn't wait for you any more.")
        user = localpart(owner)
        if action == "close":
            c.state, c.by = "closed", user
            c.summary = talk.summary_of(f"closed by {user}; it had asked: {c.summary or ''}")
            self.registry.update_conversation(c)
            self._changed()
            await self.matrix.notice(c.room_id, f"💬 {user} closed conversation #{c.id}.", thread=c.thread)
            return f"Closed conversation #{c.id}."
        if action not in ("reset", "more"):
            raise UserError("Unknown action.")
        asked = c.by
        self.reopen(c, T.talk_default if action == "reset" else T.talk_extend, more=action == "more")
        what = (f"a fresh budget of {c.budget} messages" if action == "reset" else
                f"{T.talk_extend} more messages ({c.budget - c.used} left)")
        event = await self.matrix.notice(c.room_id, f"💬 {user} gave conversation #{c.id} {what}.", thread=c.thread)
        link = self.registry.link_by_room(c.room_id) if asked else None
        # Not as the user's message (whose answer would be to them: not counted, waking nobody): the bot's
        # answer goes on in the conversation, counted, to the others in it.
        if link:  # a liaison room: `asked` is a squad, spoken for by its captain
            captain = self.link_voices(link).get(asked)
            if captain:
                self.limits.release(asked, captain.name)  # the user's word: it may go on after a limit
                self.deliver(asked, captain.name, Incoming(user, f"@{asked} I gave this conversation {what}: go on.",
                                                           event, c.thread, room=c.room_id))
        elif asked and self.registry.bot(c.squad, asked):
            self.limits.release(c.squad, asked)
            self.deliver(c.squad, asked, Incoming(user, f"@{asked} I gave this conversation {what}: go on.",
                                                    event, c.thread))
        return f"Gave conversation #{c.id} {what}" + (f"; {asked} goes on." if asked else ".")

    def conversation_note(self, bot: Bot, thread: str, for_user: bool = False, me: str | None = None) -> str | None:
        """Where the thread's conversation stands, for a bot's turn there. `me`: the name it speaks under
        (its squad's, in a liaison room)."""
        c = self.registry.conversation_in(thread)
        if not c:
            return None
        me = me or bot.name
        about = f'conversation 💬 #{c.id} "{c.topic}", opened by {c.opener}'
        if for_user:
            return (f"This thread is {about} ({c.state}). This turn answers the user: what you say here doesn't "
                    "count in it and wakes no bot, unless you start with @names.")
        if c.state == "closed":
            how = ("it ran out of messages" if c.by == "squads" else "its task ended" if c.by == "task"
                   else f"by {c.by}")
            return (f"This {about}, is closed ({how}). Nothing you post in this thread wakes anyone now: go on with "
                    "your own work. To ask someone here again, start with their @names and a new budget "
                    "(`@name [2] …`, or `post` with `replies`): that opens it for another round.")
        if c.state == "held":
            return f"This {about}, waits for the user. Nothing you post in this thread wakes anyone until they answer."
        # the same words as the tools' answers and the message labels, so a bot always knows what's left.
        n, others = c.used + 1, ", ".join(n for n in c.counts if n != me) or "nobody"
        where = (f"This {about}, between you and {others}: {c.used} of {c.budget} messages used. Your answer here "
                 f"would be message {n} of {c.budget}")
        if n >= c.budget:  # the choice it has to make is the reminder after the messages
            return f"{where}, the last: see the reminder after the messages. {talk.NOT_COUNTED}"
        return (f"{where}; {talk.after_message(c.budget - n)}. It goes to the others in it (no @names needed). If it "
                "settles it, start it (after any @names) with ✅ and a short summary: that closes it now. "
                f"{talk.NOT_COUNTED}")

    async def _tell_held(self, squad: Squad, c: Conversation) -> None:
        link = f"https://matrix.to/#/{c.room_id}/{c.thread}?via={self.config.server_name}"
        try:
            await self.governor.alert(f"🙋 **{c.by}** in **{squad.name}** needs you in conversation 💬 #{c.id} "
                                      f"\"{c.topic}\": {c.summary} [Open it]({link}). Answer in its thread, or "
                                      "use Needs you on the Squads page.", squad)
        except Exception as e:
            log.warning("couldn't tell the user about conversation #%s: %s", c.id, e)

    async def _say(self, room: str, text: str, thread: str | None = None) -> str | None:
        """A notice about a conversation, as Squads. Only a sign: a Matrix error is logged, never the
        failure of the message or turn it comes after."""
        try:
            return await self.matrix.notice(room, text, thread=thread)
        except Exception as e:
            log.warning("couldn't post a conversation notice in %s: %s", room, e)
            return None

    def _changed(self) -> None:
        if self.on_change:
            self.on_change()

    async def _nothing_to_add(self, turn: Turn, batch: list[Incoming] | None) -> None:
        """A bot that answered other bots in an open conversation with nothing (NO_REPLY) and posted
        nothing meanwhile has nothing to add: the conversation closes, rather than stay open with nobody
        to go on. Not a task's: its end closes that one, and its owner may still be at work."""
        if not turn.thread or not any(m.from_bot for m in batch or []):
            return
        c = self.registry.conversation_in(turn.thread)
        if not c or c.state != "open" or c.task is not None or c.room_id != turn.room_id:
            return
        if (c.room_id, c.thread) in self._posted_in.get(turn.response, ()):
            return  # it said something there after all (posting elsewhere doesn't count)
        link = self.registry.link_by_room(turn.room_id)
        me = turn.squad if link else turn.bot
        if me not in c.counts or self._still_talking(c, link):
            return
        c.state, c.by, c.summary = "closed", me, f"{me} had nothing to add"
        self.registry.update_conversation(c)
        log.info("%s: conversation #%s closed: %s had nothing to add", c.squad, c.id, me)
        self._changed()
        event = await self._say(c.room_id, f"💬 Conversation #{c.id} closed: {me} had nothing to add.",
                                         thread=c.thread)
        if c.opener == me:
            return
        # The opener goes on with its own work, as after any close.
        text = f"💬 Conversation #{c.id} closed: {me} had nothing to add."
        if link:
            captain = self.link_voices(link).get(c.opener)
            if captain:
                self.deliver(c.opener, captain.name, Incoming("squads", text, event or "", c.thread, room=c.room_id))
        elif self.registry.bot(c.squad, c.opener):
            self.deliver(c.squad, c.opener, Incoming("squads", text, event or "", c.thread))

    def _still_talking(self, c: Conversation, link: Link | None) -> bool:
        """Whether a bot in the conversation still has a turn running in its thread, or a message there
        waiting for its next turn: its answer is still to come, so one bot's NO_REPLY doesn't close it.
        """
        voices = self.link_voices(link) if link else {}
        for name in c.counts:
            if link:
                key = (name, voices[name].name) if name in voices else None
            else:
                key = (c.squad, name)
            if key is None:
                continue
            if any((t.room_id, t.thread) == (c.room_id, c.thread) for t in self.registry.running_turns(*key)):
                return True
            if any(m.get("thread") == c.thread for m in self.governor.kept_for(*key)):
                return True  # one waits for the user
            worker = self.workers.get(key)
            squad = self.registry.squad(key[0])
            here = squad.room_id if squad else None
            if worker and any(m.thread == c.thread and (m.room or here) == c.room_id
                              for m in worker.pending + (worker.starting or [])):
                return True
        return False
