"""Squads' errors, by whom they're for: the user, a calling bot, or Squads itself (Tokenia trouble)."""

from __future__ import annotations


class UserError(Exception):
    """A mistake in what the user asked for; its text is shown to the user."""


class ToolError(Exception):
    """A mistake the calling bot can fix; its message goes back to the bot."""


class WakeError(ValueError):
    """A wake the bot asked for that can't be: its message goes back to the bot."""


class TokeniaError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(f"Tokenia {status}: {message}")
        self.status, self.message, self.code = status, message, code


class TokeniaGone(RuntimeError):
    """A squad's Tokenia isn't in the config any more: nothing of it can be reached."""


class SessionDown(Exception):
    """A bot's session couldn't be set up because Tokenia is down or failing: its batch waits and tries
    again."""
