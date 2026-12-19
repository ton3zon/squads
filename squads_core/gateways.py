"""The Tokenias Squads uses: each squad's bots run on one, named in the config's [tokenias].

A `Gateway` is one Tokenia at run time: its config (`TokeniaSpec`, from `Config.tokenia_spec`), its
client (`TokeniaClient`) and its tool servers (each Tokenia has its own mcp.toml). Elsewhere, a
squad's or an account's `tokenia` is a stored name. `Gateways` finds a squad's (`of`), and says which an account may use (`allowed`): the
admin all of them, any other account those the admin allowed it, else the primary only.

A Tokenia with a `root` may run as another Linux user: it reaches only folders under its root. So a
squad on it keeps its folders there, and Squads keeps that squad's files, default workspace and the
skill files under `<root>/squads/` (config.TokeniaSpec.own).
"""

from __future__ import annotations

import ipaddress
import logging
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

from . import safefs
from .config import SQUADS_DIR, Config, TokeniaSpec
from .keys import ERASE
from .paths import SKILLS
from .toolbox import Toolbox

log = logging.getLogger("squads.gateways")
TCP_TABLES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
LISTEN = "0A"  # a socket's state in those tables


def runs_as(url: str, tables: tuple[Path, ...] = TCP_TABLES) -> int | None:
    """The uid of the Linux user running the Tokenia at `url`, if it listens on this machine (Linux);
    None if it's elsewhere or that can't be told. A Tokenia running as Squads' own user lets its bots
    read Squads' files, whatever their access."""
    parts = urlsplit(url)
    try:
        port = parts.port
        address = ipaddress.ip_address("127.0.0.1" if parts.hostname == "localhost" else parts.hostname or "")
    except ValueError:
        return None
    if port is None or not (address.is_loopback or _is_mine(address)):
        return None
    for table in tables:
        try:
            lines = table.read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) > 7 and fields[3] == LISTEN and int(fields[1].rpartition(":")[2], 16) == port:
                return int(fields[7])
    return None


def _is_mine(address) -> bool:
    """Whether an address is one of this machine's own."""
    try:
        with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((str(address), 0))
        return True
    except OSError:
        return False


NOT_ALLOWED = "its Tokenia isn't allowed any more"  # the pause reason: allowed again, the squad resumes
GONE = "its Tokenia isn't in Squads' config any more"  # the pause reason: back in the config, it resumes at start
SUSPENDED = "its account is suspended"  # the pause reason, so unsuspending resumes just these
PRIMARY = "primary"  # registry: the Tokenia that was primary when Squads last started


def pin_primary(config: Config, registry) -> str | None:
    """A squad that never named a Tokenia is on whichever is primary, and so is a session delete that
    names none. When the config makes another Tokenia primary, they stay where their conversations
    are: pinned to the one that was primary before, if it's still in the config. If it isn't (renamed,
    or gone), they go with the new primary, with a warning. Returns the Tokenia they were pinned to."""
    new, old = config.primary_tokenia, registry.get(PRIMARY)
    registry.set(PRIMARY, new)
    if not old or old == new:
        return None
    if old not in config.tokenia_specs():
        log.warning("the primary Tokenia was %s and is %s now; %s isn't in the config any more, so the squads "
                    "that never named a Tokenia are on %s now", old, new, old, new)
        return None
    pinned = [p.name for p in registry.squads() if not p.tokenia]
    for name in pinned:
        squad = registry.squad(name)
        squad.tokenia = old
        registry.save_squad(squad)
    for key, owner in registry.keys(ERASE):
        if "@" not in owner:
            registry.set(key, f"{owner}@{old}")
    log.warning("the primary Tokenia was %s and is %s now: the squads that never named one stay on %s (%s)",
                old, new, old, ", ".join(pinned) or "none")
    return old


class Gateway:
    def __init__(self, spec: TokeniaSpec, client):
        self.spec, self.client = spec, client
        self.shares = spec  # whose plans it's on: its own, or the Tokenia its `plans` names
        self.toolbox = Toolbox(client.tool_servers)  # its tool servers

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def primary(self) -> bool:
        return self.spec.primary

    @property
    def plans(self) -> str:
        """The name its plans go by: its own, or the Tokenia's it shares them with."""
        return self.shares.name

    def plan(self, vendor: str) -> str:
        """The key its plans' usage limits are kept under: the vendor on the primary's plans;
        `<tokenia>/<vendor>` on another's (its own, or one it shares them with)."""
        return vendor if self.shares.primary else f"{self.shares.name}/{vendor}"

    async def natives(self) -> dict[str, tuple[str, str]]:
        """{model id: (vendor, the agent's own model name)} for its agent models, e.g. {"claude-max":
        ("claude", "fable")}: which usage window a model is under. Empty if it can't say."""
        try:
            data = await self.client.models()
        except Exception as e:
            log.warning("Tokenia %s models: %s", self.name, e)
            data = []
        return {m["id"]: (m["vendor"], str(m.get("model") or "")) for m in data
                if m.get("type") == "agent" and m.get("vendor") and m.get("id")}

    def skill(self, kind: str = "squads") -> Path:
        """The skill file its sessions are given (`squads`, or `crew` for captains): Squads' own, or a
        copy under its root if it can't reach that one, kept up to date."""
        source = SKILLS / kind / "SKILL.md"
        if self.spec.keeps(source):
            return source
        copy = self.spec.own(SKILLS, "skills") / kind / "SKILL.md"
        top, names = safefs.split(copy, self.spec.root)  # under the root, which that Tokenia's user shares
        try:
            text = source.read_text()
            try:
                same = safefs.read(top, names).decode() == text
            except (OSError, UnicodeDecodeError):
                same = False
            if not same:  # sticky above it, readable by that Tokenia's user, never through a link
                safefs.write(top, names, text, 0o644, 0o755, sticky=1 if names[:1] == [SQUADS_DIR] else 0)
        except OSError as e:
            log.warning("couldn't copy the %s skill for Tokenia %s to %s: %s", kind, self.name, copy, e)
        return copy


class Gateways:
    """All of Squads' Tokenias, the primary first."""

    def __init__(self, config: Config, make: Callable[[TokeniaSpec], object] | None = None,
                 clients: dict[str, object] | None = None):
        """`make` builds a client for a Tokenia (TokeniaClient(url, key)); `clients` gives them as they are."""
        self.config = config
        self._by_name: dict[str, Gateway] = {}
        for name, spec in config.tokenia_specs().items():
            client = (clients or {}).get(name) or (make(spec) if make else None)
            if client is None:
                raise ValueError(f"no client for Tokenia {name}")
            self._by_name[name] = Gateway(spec, client)
        for gateway in self._by_name.values():
            if gateway.spec.plans in self._by_name:
                gateway.shares = self._by_name[gateway.spec.plans].spec

    def __iter__(self) -> Iterator[Gateway]:
        return iter(self._by_name.values())

    def __len__(self) -> int:
        return len(self._by_name)

    def names(self) -> list[str]:
        return list(self._by_name)

    @property
    def primary(self) -> Gateway:
        return next(iter(self._by_name.values()))

    def get(self, name: str | None) -> Gateway | None:
        """By name; None: the primary. None if Squads has no Tokenia of that name (any more)."""
        return self._by_name.get(name) if name else self.primary

    def of(self, squad) -> Gateway | None:
        """A squad's (a Squad, or None for the primary); None if its Tokenia isn't in the config."""
        return self.get(squad.tokenia if squad else None)

    def allowed(self, registry, owner: str | None) -> list[str]:
        """The Tokenias an account may use: the admin all; another the ones the admin allowed it,
        else the primary only. Names no longer in the config are left out."""
        if not owner or owner == self.config.admin:
            return self.names()
        account = registry.account(owner)
        chosen = account.tokenias if account and account.tokenias is not None else [self.primary.name]
        return [n for n in self.names() if n in chosen]

    def may_use(self, registry, squad) -> bool:
        """Whether a squad's owner may use its Tokenia, and it's in the config."""
        gateway = self.of(squad)
        owner = self.config.owner_of(squad)
        return gateway is not None and gateway.name in self.allowed(registry, owner)

    async def quota(self, names: list[str] | None = None) -> list[dict]:
        """Each plan's usage windows (Tokenia's GET /v1/quota), from these Tokenias (all: None). With
        more than one Tokenia, each entry's `tokenia` names whose plans they are, and `tokenias` the
        ones among these on them. Plans shared by several Tokenias are listed once."""
        chosen = [g for g in self if names is None or g.name in names]
        found: list[dict] = []
        asked: set[str] = set()
        for gateway in chosen:
            if gateway.plans in asked:
                continue
            on = [g.name for g in chosen if g.plans == gateway.plans]
            entries: list[dict] = []
            for source in sorted((g for g in chosen if g.plans == gateway.plans), key=lambda g: g.name != g.plans):
                try:  # from the plans' own Tokenia if it's among these, else one that shares them
                    entries = await source.client.quota()
                    break
                except Exception as e:  # one down doesn't hide the others
                    entries = [{"vendor": source.name, "error": str(e) or type(e).__name__}]
            asked.add(gateway.plans)
            for entry in entries:
                found.append({**entry, "tokenia": gateway.plans, "tokenias": on} if len(self) > 1 else entry)
        return found

    async def close(self) -> None:
        for gateway in self:
            await gateway.client.close()
