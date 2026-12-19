"""Conversations between bots: every exchange between bots is recorded, with a message budget.

One thread, one conversation. A bot's message that asks other bots (it starts with their @names)
opens the *conversation* of its thread; a task's brief opens its task thread's. The opener sets how many
messages may follow: T.talk_default by default, more only with a reason, up to T.talk_cap
(T.talk_captain_cap for the captain). The opening is tagged `0/budget`, and each bot message after it
counts and is tagged `n/budget`. In an open conversation a bot's message that names nobody goes to the
others in it. The bot whose message is the last must close it (`✅ <summary>`), extend it once
(`➕ <why>`: T.talk_extend more), or ask the user (`🙋 <why>`); choosing nothing closes it as it is. Any bot
in it may close it or ask the user at any time. Squads posts a line in the thread when it closes.

Not counted: a task's state changes (STATUS: they wake whom they name; handing a task to a new owner
opens the conversation if none is open), and a bot's answer to the user (FOR_USER: posted where a turn
the user started answers; naming nobody, it wakes no bot).

After a close, the opener gets one turn to go on with its own work; bots' messages in that thread wake
nobody, unless one asks again with a budget (`@dev [2] …`): the same conversation opens for another
round. The user writing in the thread, or the page's Needs you actions, reopen it too. The rules are
enforced here, on the messages, whatever the agent does: the tools only add the markers (and refuse
when one is missing).

The captain's private `ask` is recorded as a conversation of one message that closes itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .tuning import T

BYPASS = "squads.bypass"  # content key: a message the conversation rules leave alone (a late `ask` answer)
STATUS = "squads.status"  # a task's state change: wakes whom it names, never counts
HANDOFF = "squads.handoff"  # with STATUS: the task went to a new owner (opens the conversation if none is open)
FOR_USER = "squads.for_user"  # a bot's answer where a turn the user started answers: never counts

OPENING_RE = re.compile(r"\[\s*(\d{1,3})\s*(?::\s*([^\]\n]{1,300}?))?\s*\]\s*")
CLOSE_RE = re.compile(r"✅️?\s*")
EXTEND_RE = re.compile(r"➕️?\s*(?:\d+\b)?\s*")
ASK_RE = re.compile(r"🙋[‍♀♂️\U0001F3FB-\U0001F3FF]*\s*")
# A paragraph further on that starts with a marker: the agent's notes from before it often come first.
LATER_MARK_RE = re.compile(r"\n[ \t]*\n\s*(?=✅|➕|🙋)")
# A line that starts with a status-like sign: a later marker counts only on the message's one such line, so
# a status list ("✅ build passes" / "❌ tests fail") is never read as a decision.
STATUS_LINE_RE = re.compile(r"[ \t]*(?:✅|❌|❎|⚠|☑|✔|✓|✗|✘|✖|➕|➖|🙋|🟢|🟡|🟠|🔴|⛔|🚫|⏳|⌛|🔄|❗|❓|🆗|💯)")

NOT_COUNTED = "NO_REPLY posts nothing and counts nothing; task updates (`task_update`) don't count either."


@dataclass
class Opening:
    budget: int
    reason: str | None
    note: str | None  # what was changed, if the opener asked for more than it may


def cap_for(captain: bool) -> int:
    return T.talk_captain_cap if captain else T.talk_cap


def opening(rest: str, captain: bool) -> Opening:
    """The budget a message after its @names asks for (`[5: why]`), within the rules."""
    m = OPENING_RE.match(rest)
    if not m:
        return Opening(T.talk_default, None, None)
    asked, reason = int(m[1]), (m[2] or "").strip() or None
    budget, note = max(1, min(asked, cap_for(captain))), None
    if budget < asked:
        note = f"{asked} is more than the {budget} allowed"
    if budget > T.talk_default and not reason:
        budget, note = T.talk_default, f"more than {T.talk_default} needs a reason"
    return Opening(budget, reason if budget > T.talk_default else None, note)


def strip_opening(rest: str) -> str:
    m = OPENING_RE.match(rest)
    return rest[m.end():] if m else rest


def decision(rest: str, anywhere: bool = False) -> tuple[str | None, str]:
    """What a message in a conversation decides: ("close" | "extend" | "ask" | None, the text after it).
    `anywhere`: a marker may also start a later paragraph: an agent's final answer often begins with
    its notes from before its last step ("Now the edits…"), and the decision comes after them. Only if it's
    the one line in the message that starts with a status-like sign: a checklist decides nothing."""
    for kind, pattern in (("close", CLOSE_RE), ("extend", EXTEND_RE), ("ask", ASK_RE)):
        m = pattern.match(rest)
        if m:
            return kind, rest[m.end():]
    if anywhere and sum(1 for line in rest.splitlines() if STATUS_LINE_RE.match(line)) == 1:
        m = LATER_MARK_RE.search(rest)
        if m:
            kind, after = decision(rest[m.end():])
            if kind:
                return kind, after
    return None, rest


def after_message(left: int) -> str:
    """What is left of a conversation after a message, said the same way everywhere a bot reads it."""
    if left <= 0:
        return "it's the last"
    if left == 1:
        return ("1 is left after it: the next message is the last, and it has to close it (✅), extend it (➕) "
                "or ask the user (🙋)")
    return f"{left} are left after it"


def last_choice(c, me: str, user: str) -> str:
    """The reminder that ends the turn of the bot whose answer is a conversation's last message:
    right before it writes, the choice it has to make. Sign off, extend (once per bot), or call it
    unresolved, which goes to the user; with its extension used, only the first and the last."""
    ways = ["✅ to sign off, with a short summary (what was agreed, what's left, who acts next)"]
    if not c.extended_by(me):
        ways.append(f"➕ to extend it by {T.talk_extend} messages, with why one more exchange settles it (your one "
                    "extension here)")
    ways.append(f"🙋 if it's unresolved, with what's open and what you need from {user}: it goes to them and waits")
    used = "" if len(ways) == 3 else " You've used your extension here, so it's one of these two."
    return (f"Reminder: your answer is message {c.budget} of {c.budget} in 💬 #{c.id}, the last. Start it (after any "
            "@names) with your choice: " + "; ".join(ways) + "." + used + " Without one, it closes as it is, "
            "with your answer as its summary.")


def label(c, used: int, budget: int, kind: str | None) -> str:
    """How a counted message shows in the turn of the bot that reads it: `message 2 of 3 in 💬 #8`."""
    what = f"message {used} of {budget} in 💬 #{c.id}"
    if kind == "close":
        return what + ", closing it"
    if kind == "ask":
        return what + ", asking the user"
    if kind == "extend" and c.budget > budget:
        return what + f", extending it to {c.budget}"
    if used >= budget:
        return what + ", the last: it closed"
    return what + f"; {budget - used} left"


def summary_of(text: str, limit: int | None = None) -> str:
    """A message as one line: what the page shows for a closed conversation."""
    limit = limit or T.talk_summary
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def topic_of(rest: str) -> str:
    """A conversation's topic: the start of its opening message's first line."""
    first = next((line for line in strip_opening(rest).splitlines() if line.strip()), "")
    return summary_of(first, T.talk_topic) or "(no text)"


def opening_rule(captain: bool) -> str:
    return (f"{T.talk_default} by default; fewer is better (1 for a plain question); above {T.talk_default} needs a reason; "
            f"at most {cap_for(captain)}")
