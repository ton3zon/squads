"""The text bots read and write: who a message is addressed to, a message as a bot's turn gets it, the
turn's input, and how members are described in the squad lists.

A message's leading @names are who it's for; a bot's further lines are indented in a turn's input, so
no message can fake a line from someone else.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from . import toolbox
from .agents import agent
from .registry import Bot, Squad, Task

AGAIN_NOTE = {  # a turn that carries on one that was cut off
    "interrupted": "[Squads · your last turn was cut off: Tokenia restarted while it ran. The conversation keeps "
                   "what you did until then. Check the current state first (files, commands still running, "
                   "tasks), then carry on where you left off; don't redo finished steps.]",
    "limit": "[Squads · your last turn on this was stopped by the plan's usage limit, which has reset now. It may "
             "have stopped before you did anything, or midway: check the current state first, then carry on; "
             "don't redo finished steps.]",
}
NO_REPLY = "NO_REPLY"  # a final answer that is not posted
# @names in any case: names are kept lowercase, and `@Dev` is `dev`
MENTION_RE = re.compile(r"(?<![\w@/.])@([a-z0-9][a-z0-9-]{0,31})\b", re.I)
LEADING_RE = re.compile(r"\s*@([a-z0-9][a-z0-9-]{0,31})\b[\s,:;&]*(?:and\s+)?", re.I)
PILL_RE = re.compile(r'<a\s[^>]*href="https://matrix\.to/#/(@[^"/?]+)[^"]*"[^>]*>.*?</a>', re.S)
REPLY_RE = re.compile(r"<mx-reply>.*?</mx-reply>", re.S)
# the user's commands in a squad room
COMMAND_RE = re.compile(r"^\s*!\s*(help|bot|squad|usage|cost|context|compact|liaison)\b", re.I)


def lead_split(text: str) -> tuple[str, str]:
    """A message's leading @names (with what separates them), and the rest."""
    pos = 0
    while m := LEADING_RE.match(text, pos):
        pos = m.end()
    return text[:pos], text[pos:]


def mentions(text: str) -> list[str]:
    """Every @name a text mentions, lowercase."""
    return [n.lower() for n in MENTION_RE.findall(text)]


def addressed(text: str) -> tuple[list[str], list[str]]:
    """The names a message starts with (`@a, @b: …`), and every name it mentions; lowercase."""
    lead, pos = [], 0
    while m := LEADING_RE.match(text, pos):
        lead.append(m[1].lower())
        pos = m.end()
    return lead, mentions(text)


@dataclass
class Incoming:
    sender: str  # display name: a bot name, or the user's localpart
    text: str
    event_id: str
    thread: str | None
    from_user: bool = False
    again: str | None = None  # it carries on a turn that was cut off: "interrupted" or "limit" (AGAIN_NOTE)
    carry_on: bool = False  # Squads' own "Carry on." after a cut-off: only its AGAIN_NOTE goes in the turn
    room: str | None = None  # the bot's direct chat it came from; None: the squad room
    from_bot: bool = False  # another bot's message: its turn may wait a little for more (T.bot_settle)
    at: float = field(default_factory=time.monotonic)  # when it came
    label: str | None = None  # where it stands in its conversation: "message 2 of 3 in 💬 #8"
    note: str | None = None  # Squads' word on it for the bot that reads it (a liaison message to both)

    def saved(self) -> dict:
        """What a restart keeps of it: it waited, so it's given again when Squads is back. A cut-off
        turn's carry-on too (`again`, `carry_on`): that turn is over, so nothing else brings it back, and a
        plan's hold, kept in the registry, still applies."""
        return {k: v for k, v in dict(sender=self.sender, text=self.text, event_id=self.event_id,
                                       thread=self.thread, from_user=self.from_user, again=self.again,
                                       carry_on=self.carry_on, room=self.room, from_bot=self.from_bot,
                                       label=self.label, note=self.note).items()
                if v not in (None, False)}

    @classmethod
    def restored(cls, saved: dict) -> Incoming:
        """One kept by `saved`. Its thread is None if it had none (not kept: a message in the main room)."""
        return cls(**{"thread": None, **saved})


def tools_line(bot: Bot, catalog) -> str | None:
    """`tools: search, image` for the squad list, so work goes to the member that has the tool."""
    if not bot.agent or not agent(bot.agent).tools:
        return None
    names = toolbox.shown(bot.tools, bot.model, catalog)
    if names is None:
        return None
    return "tools: " + (", ".join(names) if names else "none")


def abilities(bot: Bot | None) -> str | None:
    """What a hosted bot can do in its workspace, from its agent and Tokenia access level (Tokenia /help)."""
    if not bot or not bot.agent:
        return None
    if bot.access == "yolo":
        return "can run any command (no sandbox)"
    if agent(bot.agent).asks:
        return "edits files; asks the user before running commands" + (", reads the web" if bot.access == "ro" else "")
    return "can run commands in a sandbox"


def turn_input(squad: Squad, batch: list[Incoming], task: Task | None = None, direct: str | None = None,
               conversation: str | None = None, liaison: str | None = None, last: str | None = None) -> str:
    """The turn's text: a header saying where its messages were posted, then the messages. `direct`: the
    user's name, for messages from the bot's direct chat with them. `conversation`: where the
    thread's conversation between bots stands. `liaison`: where, for a liaison room. `last`: the
    reminder after the messages when the answer is a conversation's last message."""
    thread = batch[0].thread
    where = (liaison if liaison else
             f"squad {squad.name}, your direct chat with {direct} (private: no other bot sees it)" if direct
             else f"squad {squad.name}, its room")
    if task:
        where += f", thread {thread} of task {task.line()}"
    elif thread:
        where += f", thread {thread}"
    lines = [f"[Squads · {where} · your answer goes there]"]
    if conversation:
        lines.append(f"[Squads · {conversation}]")
    lines += [AGAIN_NOTE[why] for why in dict.fromkeys(m.again for m in batch if m.again in AGAIN_NOTE)]
    lines += [f"[Squads · {note}]" for note in dict.fromkeys(m.note for m in batch if m.note)]
    lines += [message_line(f"{m.sender} ({m.label})" if m.label else m.sender, m.text)
              for m in batch if not m.carry_on]
    if last:
        lines.append(f"[Squads · {last}]")
    return "\n".join(lines)


def link_mentions(html: str, links: dict[str, str]) -> str:
    """Turn @name into a link to that user, in the text only: never inside a tag's attributes, an
    existing link, or code (where @dev is just text)."""
    if not links:
        return html
    pattern = re.compile(r"(?<![\w@/.])@(" + "|".join(re.escape(n) for n in links) + r")\b", re.I)
    out, skip = [], 0
    for part in re.split(r"(<[^>]*>)", html):
        if part.startswith("<"):
            tag = re.match(r"</?\s*(\w+)", part)
            if tag and tag[1].lower() in ("a", "code", "pre"):
                skip += -1 if part.startswith("</") else 1
                skip = max(skip, 0)
            out.append(part)
        elif skip:
            out.append(part)
        else:
            out.append(pattern.sub(lambda m: f'<a href="https://matrix.to/#/{links[m[1].lower()]}">{m[1]}</a>', part))
    return "".join(out)


def message_line(sender: str, text: str) -> str:
    """`sender: text`, with the text's further lines indented, so a message can't fake a line from
    someone else (a bot writing "\\nalice: …"). The Squads skill tells bots how to read this."""
    return f"{sender}: " + "\n    ".join(text.splitlines() or [""])
