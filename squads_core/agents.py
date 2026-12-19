"""What Squads knows about each kind of agent Tokenia runs (Claude Code, Codex, Cursor, OpenCode), in
one place: the rest of Squads asks `agent(bot.agent).tools` rather than checking names.

Tokenia's /v1/models says, for each agent model, whether it compacts on request and takes messages
mid-turn (Tokenia `b045f1f`). What it says wins over this table: `learn()` records it, for that
Tokenia, each time its models are read, since two Tokenias may run different versions of an agent. An
agent this table doesn't know gets the defaults, so a new Tokenia adapter works in Squads without a
change here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Agent:
    label: str
    tools: bool = True  # takes MCP servers per session: Squads' tools, so it can also lead a squad
    gate: bool = False  # its permission prompts and questions can come to Squads as polls
    asks: bool = False  # asks before running a command (rather than running it in a sandbox)
    compact: bool = True  # compacts its conversation on request
    compact_keep: bool = False  # …and takes what the summary must keep
    input: bool = True  # takes a message into a running turn
    context: bool = True  # reports how full its context is
    folder: bool = True  # records where a conversation ran, so importing one needs no folder
    quota: bool = False  # Tokenia reports its plan's usage windows (GET /v1/quota)
    resume: str | None = None  # how to carry on with a conversation in the CLI itself, `{id}`


AGENTS = {
    "claude": Agent("Claude", gate=True, asks=True, compact_keep=True, quota=True, resume="claude --resume {id}"),
    "codex": Agent("Codex", quota=True, resume="codex resume {id}"),
    "cursor": Agent("Cursor", tools=False, compact=False, input=False, context=False),
    "opencode": Agent("OpenCode", folder=False),
}
LIVE = ("compact", "input")  # what Tokenia's /v1/models reports, per model
_learned: dict[str, dict[str, dict[str, bool]]] = {}  # {tokenia: {vendor: {flag: bool}}}


def agent(name: str | None, tokenia: str | None = None) -> Agent:
    """What Squads knows about an agent (a Tokenia vendor, e.g. "claude"), with what Tokenia said: the
    Tokenia named, else every Tokenia that said something (it can only when it can on all of them)."""
    name = name or ""
    known = AGENTS.get(name) or Agent(name.capitalize() or "Unknown agent")
    said = [_learned.get(tokenia, {})] if tokenia is not None else list(_learned.values())
    flags: dict[str, bool] = {}
    for one in said:
        for key, value in one.get(name, {}).items():
            flags[key] = flags.get(key, True) and value
    return replace(known, **flags) if flags else known


def learn(models: list[dict], tokenia: str = "main") -> None:
    """Record what a Tokenia's /v1/models says each agent can do. An agent can only when all its
    models can."""
    seen: dict[str, dict[str, bool]] = {}
    for model in models:
        vendor = model.get("vendor")
        if model.get("type") != "agent" or not vendor:
            continue
        flags = seen.setdefault(vendor, {})
        for key in LIVE:
            if isinstance(model.get(key), bool):
                flags[key] = flags.get(key, True) and model[key]
    _learned[tokenia] = {vendor: flags for vendor, flags in seen.items() if flags}


def forget() -> None:
    """Back to this table alone, as if no Tokenia had said anything."""
    _learned.clear()


def leaders() -> str:
    """The agents that can lead a squad, for messages: "Claude, Codex or OpenCode"."""
    names = [a.label for a in AGENTS.values() if a.tools]
    return ", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else "".join(names)
