"""The router's shared pieces: a bot's worker and its queue, the notes Squads adds to turns, and what
a bot's session is called."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import aiohttp

from ..errors import TokeniaError
from ..messages import Incoming
from ..paths import SKILLS
from ..registry import Task, Turn

TERMINAL_NOTE = ("[Squads · before this turn, the user continued your conversation in a terminal (tokenia open). "
             "What happened there is in your history but not in the squad room: if it matters to the squad, "
             "say so.]")
TERMINAL_REFUSED = "open in a terminal"  # in a failed turn's error: a Codex window opened as it started
STEERED = "📨"  # the reaction on a message of the user's that went into a bot's running turn
READ = "👍"  # the reaction on the user's message a turn read and answered with nothing to post
JOINED_NOTE = ("[Squads · from here on, this conversation goes on in Squads: you are now \"{name}\", a bot in "
               "the squad \"{squad}\". Your instructions say how Squads works and who is in the squad. "
               "Carry on with your work from where you were.]")

GONE_NOTE = ("[Squads · the user deleted {files}, which they sent you earlier: it's gone from the squad's "
             "files folder. Leave it out of your work from here on, and don't quote from it.]")

# Squads' own skill files; a squad's sessions get its Tokenia's (Gateway.skill: a copy under its root)
SKILL = SKILLS / "squads" / "SKILL.md"
CREW_SKILL = SKILL.parent.parent / "crew" / "SKILL.md"


@dataclass
class Ask:
    """A captain's private question to a member (crew tool `ask`): answered within the captain's turn."""
    asker: str
    prompt: str
    answer: asyncio.Future
    task: Task | None = None  # the task it's about: recorded in its thread


@dataclass
class Worker:
    """One per bot (squad, name): runs its turns, one at a time."""
    pending: list[Incoming] = field(default_factory=list)
    starting: list[Incoming] | None = None  # the batch of a turn being started, until it is recorded
    asks: list[Ask] = field(default_factory=list)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    resumes: list[Turn] = field(default_factory=list)  # turns still running at the last restart
    chores: list[Callable[[], Awaitable[None]]] = field(default_factory=list)  # e.g. compacting: before turns
    waiting: str | None = None  # why its next turn waits (a plan's usage limit), for the page
    failing_since: float | None = None  # its session couldn't be set up since then: Tokenia down


MCP_SETUP = 2  # bump when the MCP servers sessions get change: each session is updated on its next turn
KEEP = object()  # leave a session's tools as they are


def transient(e: BaseException) -> bool:
    """Tokenia unreachable or not ready (connection errors, timeouts, 502/503/504): worth trying again
    later. Not a 500: Tokenia answered, with an error of its own (a folder its user can't reach, say),
    which trying again for half an hour won't mend: the turn fails and says why."""
    return (isinstance(e, (aiohttp.ClientError, TimeoutError))
            or (isinstance(e, TokeniaError) and e.status >= 500 and e.status != 500))


def kept_name(squad: str, bot: str) -> str:
    """What a removed bot's kept session is called in Tokenia: out of the way of a new bot."""
    return f"kept-{bot}@{squad}-{time.strftime('%Y%m%d-%H%M%S')}"


def session_name(squad: str, bot: str) -> str:
    """The bot's session name in Tokenia. `@` is in no squad's or bot's name, so no two bots share one
    (with `-` between them, squad web's api-dev and squad web-api's dev both had sq-web-api-dev)."""
    return f"sq-{bot}@{squad}"



