"""Per-bot tools: which of the gateway's tool servers a bot's session gets.

Tokenia offers tool servers by name (`GET /v1/tools`): its own groups (search, image, audio, vision,
video) and servers of the user's own in its `mcp.toml` (a mailbox, a Telegram bot, with their secrets
kept there). Each agent model has defaults. A bot's `tools` is None to keep those defaults (Squads
sends nothing), or the exact list Squads gives its session.

Something else may add names to a session too: a channels tool may bind a Telegram or email server
to one bot's session. Squads keeps those: it replaces only the names it gave the session last time.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .tuning import T

log = logging.getLogger("squads.toolbox")

RESERVED = ("squads", "crew", "gate")  # Squads' own MCP servers: never a tool server's name here


@dataclass
class Catalog:
    servers: dict[str, dict] = field(default_factory=dict)  # name -> {"builtin", "exclusive", "description", "tools"}
    defaults: dict[str, list[str]] = field(default_factory=dict)  # agent model -> its default servers

    @classmethod
    def of(cls, data: dict) -> Catalog:
        servers = {}
        for s in data.get("data") or []:
            if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"] not in RESERVED:
                servers[s["name"]] = {"builtin": bool(s.get("builtin")), "exclusive": s.get("exclusive") is True,
                                      "description": s.get("description") or "",
                                      "tools": [t.get("name") for t in s.get("tools") or [] if isinstance(t, dict)]}
        defaults = {m: [n for n in names if isinstance(n, str)]
                    for m, names in (data.get("defaults") or {}).items() if isinstance(names, list)}
        return cls(servers, defaults)

    def default_for(self, model: str | None) -> list[str]:
        return list(self.defaults.get(model or "", []))

    def offered(self) -> list[str]:
        """What a bot may be given: every server Tokenia has, its own groups and the user's (any account's
        bots: an account allowed a Tokenia is trusted with it)."""
        return list(self.servers)

    def exclusive(self, name: str) -> bool:
        """One identity (a Telegram account, a mailbox): one bot at a time on this Tokenia."""
        return bool((self.servers.get(name) or {}).get("exclusive"))

    def summary(self, name: str) -> str:
        """One line about a server, for the bot form."""
        s = self.servers.get(name) or {}
        text = (s.get("description") or "").strip().splitlines()
        line = text[0] if text else ("" if s.get("builtin") else "your own server (mcp.toml)")
        return line[:T.toolbox_line]


class Toolbox:
    """The gateway's tool servers, asked for every T.toolbox_fresh seconds (`watch`), so the lists that
    read `cached()` (squad lists, `members`, the bots' instructions) follow servers Tokenia adds or drops."""

    def __init__(self, fetch: Callable[[], Awaitable[dict | None]] | None):
        self.fetch = fetch
        self._catalog: Catalog | None = None
        self._at: float | None = None  # when it was last fetched (monotonic: may be small after a boot)

    def cached(self) -> Catalog | None:
        return self._catalog

    async def catalog(self) -> Catalog | None:
        if self._at is None or time.monotonic() - self._at > T.toolbox_fresh:
            await self.refresh()
        return self._catalog

    async def refresh(self) -> Catalog | None:
        """Ask Tokenia now. A failed answer keeps the last list."""
        if not self.fetch:
            return self._catalog
        try:
            data = await self.fetch()
        except Exception as e:
            log.warning("Tokenia's tool servers: %s", e)
            data = None
        if data is not None:
            new, old = Catalog.of(data), self._catalog
            if old is None:
                log.info("Tokenia's tool servers: %s", ", ".join(new.servers) or "none")
            elif (old.servers.keys() != new.servers.keys() or old.defaults != new.defaults):
                added, gone = sorted(new.servers.keys() - old.servers.keys()), sorted(old.servers.keys() - new.servers.keys())
                log.info("Tokenia's tool servers changed:%s%s%s", f" added {', '.join(added)}." if added else "",
                         f" gone {', '.join(gone)}." if gone else "",
                         " Models' defaults changed." if old.defaults != new.defaults else "")
            self._catalog, self._at = new, time.monotonic()
        return self._catalog

    async def watch(self, stop: asyncio.Event) -> None:
        """Keep the list fresh until `stop` is set."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), T.toolbox_fresh)
            except TimeoutError:
                await self.refresh()


def parse(value: str) -> list[str] | None:
    """`tools=` as typed: `default` (or empty) for the model's defaults, `none` for none, else names."""
    words = [w for w in value.replace(",", " ").split() if w]
    if not words or words == ["default"]:
        return None
    if words == ["none"]:
        return []
    return list(dict.fromkeys(words))


def shown(tools: list[str] | None, model: str | None, catalog: Catalog | None) -> list[str] | None:
    """The servers a bot has from Squads' side: its own list, else its model's defaults (None: unknown)."""
    if tools is not None:
        return tools
    return catalog.default_for(model) if catalog else None


def others(now: list[str] | None, given: list[str] | None, defaults: list[str]) -> list[str]:
    """Names on the session that Squads didn't put there (a channel's): those now on it that weren't in
    what Squads gave it last (`given`), or, with no record, in its model's defaults."""
    if not now:
        return []
    mine = set(given if given is not None else defaults)
    return [n for n in now if n not in mine]
