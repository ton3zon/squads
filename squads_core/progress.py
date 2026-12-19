"""A long turn's progress message: what the bot is doing, edited in place while it works.

Fed by Tokenia's response stream: `agent_activity` items (commands, edits, reads, sub-agents,
the agent's plan) and the reply's text as it's written. Squads posts the message once a turn has run
for `T.progress_after` seconds, edits it when something changed (less often as the turn goes on, so a
three-hour task makes a few hundred edits, not thousands), and leaves a one-line summary at the end.
The reply itself still comes as a new message, so the user is notified of it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .tuning import T

ICONS = {"command": "▸", "edit": "✎", "read": "🔍", "web": "🌐", "mcp": "⚙", "subagent": "🤖", "other": "·"}


def edit_every(elapsed: float) -> float:
    """Seconds between edits after `elapsed` seconds: progress_min_every at first, slowing to progress_max_every."""
    return max(T.progress_min_every, min(T.progress_max_every, elapsed / 20))


def duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s" if minutes < 10 else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def one_line(text: str, limit: int | None = None) -> str:
    limit = limit or T.progress_line
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit - 1] + "…"


def code(text: str) -> str:
    """Inline code that survives backticks in the text."""
    text = one_line(text)
    fence = "``" if "`" in text else "`"
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


@dataclass
class Progress:
    started: float = field(default_factory=time.time)  # wall clock: it outlives a restart
    running: dict[str, dict] = field(default_factory=dict)  # activity id -> item, steps under way
    steps: int = 0  # steps finished
    failed: int = 0
    subagents: int = 0
    plan: str = ""  # the latest plan's summary, e.g. "3 of 7 done; now: …"
    text: str = ""  # the reply's text so far
    version: int = 0  # bumped on every change worth showing
    active: float = 0.0  # when the agent last did something (text, a step begun or done): the watchdog
    following: bool = False  # the turn's stream is being read, so `active` means something
    origin: str = ""  # a turn Squads didn't start: who did, as Tokenia says (telegram:alice), or "?"

    def feed(self, event: dict) -> None:
        """One event of Tokenia's response stream."""
        kind = event.get("type")
        if kind in ("response.output_text.delta", "response.output_item.added", "response.output_item.done"):
            self.active = time.time()
        if kind == "response.output_text.delta":
            self.text += event.get("delta") or ""
            self.version += 1
            return
        item = event.get("item") or {}
        if item.get("type") == "message" and kind == "response.output_item.added" and self.text:
            self.text += "\n"  # each reply is an item of its own (Tokenia f24938d): don't run them together
            return
        if item.get("type") != "agent_activity":
            return
        if item.get("kind") == "plan":
            if kind == "response.output_item.done" and item.get("summary"):
                self.plan = item["summary"]
                self.version += 1
            return
        key = item.get("id") or ""
        if kind == "response.output_item.added":
            self.running[key] = item
            if item.get("kind") == "subagent":
                self.subagents += 1
        elif kind == "response.output_item.done":
            self.running.pop(key, None)
            self.steps += 1
            if item.get("status") == "failed":
                self.failed += 1
        else:
            return
        self.version += 1

    def quiet_for(self) -> float | None:
        """Seconds since the agent last did something; None if nobody is reading its stream."""
        return time.time() - max(self.active, self.started) if self.following else None

    def step(self) -> str:
        """What it's doing now, for the watchdog: the latest step under way, if any."""
        for item in reversed(list(self.running.values())):
            what = item.get("summary") or item.get("kind") or ""
            if what:
                icon = ICONS.get(item.get("kind") or "other", "·")
                return f"{icon} {code(what) if item.get('kind') == 'command' else one_line(what, T.progress_step)}"
        return ""

    def came(self) -> str:
        return f"a message from {code(self.origin)}" if self.origin != "?" else "a turn Squads didn't start"

    def latest_line(self) -> str:
        """The last line the agent wrote, if any (often what it's about to do)."""
        for line in reversed(self.text.strip().splitlines()):
            if line.strip():
                return one_line(line.strip().lstrip("#>*- ").strip())
        return ""

    def counts(self) -> str:
        parts = [f"{self.steps} step{'s' * (self.steps != 1)}"] if self.steps else []
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.subagents:
            parts.append(f"{self.subagents} sub-agent{'s' * (self.subagents != 1)}")
        return ", ".join(parts)

    def render(self) -> str:
        """The message while the turn runs."""
        head = f"⏳ working since {time.strftime('%H:%M', time.localtime(self.started))}"
        if self.origin:
            head = f"📨 handling {self.came()} · since {time.strftime('%H:%M', time.localtime(self.started))}"
        if counts := self.counts():
            head += f" · {counts}"
        lines = [head]
        subagents = {k: v for k, v in self.running.items() if v.get("kind") == "subagent"}
        shown = [v for v in self.running.values() if v.get("kind") != "subagent"][-T.progress_shown:]
        for item in shown:
            icon = ICONS.get(item.get("kind") or "other", "·")
            parent = subagents.get(item.get("parent") or "")
            where = f" _(in {one_line(parent.get('summary') or 'sub-agent', T.progress_parent)})_" if parent else ""
            what = item.get("summary") or item.get("kind") or "working"
            lines.append(f"{icon} {code(what) if item.get('kind') == 'command' else one_line(what)}{where}")
        for item in list(subagents.values())[-T.progress_shown:]:
            lines.append(f"🤖 sub-agent: {one_line(item.get('summary') or '…')}")
        if self.plan:
            lines.append(f"☑ {one_line(self.plan)}")
        if latest := self.latest_line():
            lines.append(f"💬 _{latest}_")
        return "\n".join(lines)

    def summary(self, status: str, still_running: list[dict] | None = None) -> str:
        """The one line it ends as."""
        took = duration(time.time() - self.started)
        head = {"completed": f"✓ worked {took}", "cancelled": f"⏹ stopped after {took}",
                "usage_limited": f"⏸ stopped by the usage limit after {took}",
                "interrupted": f"↻ cut off after {took} (Tokenia restarted)"}.get(status, f"✗ failed after {took}")
        if counts := self.counts():
            head += f" · {counts}"
        if self.origin:
            head = f"📨 {self.came()}: {head}"
        if still_running:
            jobs = ", ".join(code(j.get("summary") or j.get("kind") or "?") for j in still_running[:T.progress_shown])
            head += f"\n⚠ still running after the turn: {jobs}"
        return head
