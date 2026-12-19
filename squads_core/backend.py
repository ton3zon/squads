"""What Squads needs from the gateway that runs its bots' agents: today Tokenia (tokenia.TokeniaClient, which
matches this). Persistent sessions, one per bot, and turns in them that can be followed, steered,
cancelled and compacted. A second gateway would implement this and be passed to the Router in its
place; what each kind of agent can do is in agents.py.

Errors are `tokenia.TokeniaError` (an HTTP status, a message and a code such as `import_unavailable`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol


class AgentBackend(Protocol):
    # what's offered
    async def agent_models(self) -> dict[str, list[str]] | None:
        """{agent: [model ids]}, or None if the gateway can't be reached. Also tells agents.learn()."""

    async def tool_servers(self) -> dict | None:
        """The tool servers sessions can be given, by name, and each model's defaults."""

    async def models(self) -> list[dict]:
        """The gateway's models as it lists them: which agent model is on which vendor's plan."""

    async def quota(self) -> list[dict]:
        """Each plan's usage windows (vendor, plan, windows with used share and reset time)."""

    # sessions: one per bot, named; Squads gives the workspace, the scope and its MCP servers
    async def create_session(self, vendor: str, name: str, workspace: str, scope: list[str],
                             instructions: str | None, **extra: Any) -> str: ...
    async def update_session(self, session: str, workspace: str, scope: list[str],
                             instructions: str | None, **extra: Any) -> None: ...
    async def delete_session(self, session: str) -> None: ...
    async def import_session(self, session: str, name: str, workspace: str | None = None) -> dict:
        """Take over a conversation the user had in the CLI itself."""

    async def history(self, session: str, limit: int = 1) -> list[dict]: ...
    async def rename_session(self, session: str, name: str) -> dict: ...
    async def get_session(self, session: str) -> dict: ...
    async def in_terminal(self, session: str) -> bool | None:
        """True while the user has the session open in a terminal (Squads waits); None if the backend
        can't say right now (down): the caller keeps waiting."""

    async def session_events(self) -> AsyncIterator[dict]:
        """Sessions opened and closed in a terminal, and turns begun and ended, as they happen."""

    async def compact(self, session: str, instructions: str | None = None) -> str:
        """Summarize the conversation now; returns the turn's id."""

    # turns
    async def start_turn(self, session: str, model: str, text: str, access: str,
                         priority: str = "normal", terminal_note: str | None = None, on_terminal=None,
                         on_busy=None) -> str:
        """Start a turn; returns its id at once. Waits while the session is busy, however long; marks
        the turn as Squads' own (Tokenia's origin), so session_events can tell others' turns apart."""

    async def wait_turn(self, response: str, poll: float | None = None, give_up: float | None = None) -> dict:
        """The finished turn: status, output text, usage, and why it stopped if it did."""

    async def follow_turn(self, response: str, starting_after: int | None = None) -> AsyncIterator[dict]:
        """The turn's activity as it happens (commands, edits, messages), for the progress message."""

    async def send_input(self, response: str, text: str) -> bool:
        """A message into the running turn; False if it can't take one (the next turn gets it)."""

    async def cancel_turn(self, response: str) -> None: ...
    async def close(self) -> None: ...
