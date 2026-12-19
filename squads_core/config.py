"""Squads core configuration: one TOML file outside the repository (it holds the tokens)."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import safefs
from .paths import config_home, env_file, stack_state

TOKENIA_KEYS = {"url", "key", "root", "primary", "plans"}  # a [tokenias.<name>] table
TOKENIA_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
log = logging.getLogger("squads.config")
SQUADS_DIR = "squads"  # under a Tokenia's root: the folders Squads keeps there for it
FILES_MARK = ".squads-files"  # in each squad's files folder: Squads deletes only folders that have it


def machine_settings(path: Path | None = None) -> dict[str, str]:
    """This machine's SQUADS_* settings, from its settings file (paths.env_file(): ~/.config/squads/env;
    the template is data/matrix/env.example). A variable already set in the environment wins over it."""
    path = path or env_file()
    found = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            key, eq, value = line.partition("=")
            key, value = key.strip(), value.split(" #", 1)[0].strip().strip("'\"")
            if eq and key.startswith("SQUADS_"):
                found[key] = value
    return found


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read, from the start (not chmod-ed after it's written)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # an existing file keeps its mode through O_CREAT
    with os.fdopen(fd, "w") as f:
        f.write(text)


def default_path() -> Path:
    """The config file: $SQUADS_CONFIG (environment, then this machine's settings file), else
    ~/.config/squads/core.toml."""
    chosen = os.environ.get("SQUADS_CONFIG") or machine_settings().get("SQUADS_CONFIG")
    return Path(chosen).expanduser() if chosen else config_home() / "squads" / "core.toml"


def visible_dir(path: Path) -> bool:
    """Whether Squads sees a folder there. False for one it may not look into, such as one in another
    Linux user's home (Python raises PermissionError there rather than saying no)."""
    try:
        return path.expanduser().is_dir()
    except OSError:
        return False


@dataclass(frozen=True)
class TokeniaSpec:
    """One Tokenia Squads uses: each squad's bots run on one. `root`: the folder it can reach
    (it may run as another Linux user); a squad's folders must be under it, and Squads keeps that
    squad's files, default workspace and the skill files there. None: no limit (the usual folders).
    `plans`: another Tokenia whose Claude and Codex plans this one is signed in to as well: their
    usage limits and alerts are one. None: its plans are its own."""
    name: str
    url: str
    key: str | None = None
    root: Path | None = None
    primary: bool = False
    plans: str | None = None

    def keeps(self, path: Path) -> bool:
        """Whether this Tokenia can reach `path`: under its root, or anywhere without one."""
        if self.root is None:
            return True
        return path.expanduser().resolve().is_relative_to(self.root)

    def own(self, usual: Path, kind: str) -> Path:
        """Where it keeps `kind` (files, workspaces, skills): the usual place if it can reach it, else
        `<root>/squads/<kind>`."""
        return usual if self.keeps(usual) else self.root / SQUADS_DIR / kind


@dataclass
class Config:
    as_token: str
    hs_token: str
    admin: str  # the user's Matrix ID, e.g. "@you:squads.local"
    homeserver: str = "http://127.0.0.1:8008"
    server_name: str = "squads.local"
    listen_host: str = "127.0.0.1"
    listen_port: int = 8090
    bot_localpart: str = "squads"  # the appservice's own account, @squads:squads.local
    user_prefix: str = "sq_"  # bot accounts are @sq_<squad>_<name>:squads.local
    data_dir: str = "~/.local/share/squads"
    tokenia_url: str = "http://127.0.0.1:65535"
    mcp_port: int = 8091  # the Squads MCP server, on listen_host
    page_port: int = 8092  # the management page, on listen_host; Caddy serves it at /squads/
    page_url: str = ""  # where Element loads the page as a widget; "": the address `squads up` found
    files_dir: str = ""  # files sent in squad rooms, one folder per squad; "" is data_dir/files
    # Accounts Squads joins its rooms for, so they get no invites to accept: the registration
    # lets Squads act as them (not exclusively: they log in as usual). It does nothing else as them.
    join_for: list = field(default_factory=list)
    tuning: dict = field(default_factory=dict)  # [tuning]: Squads' numbers, by name (tuning.py); unset ones keep their defaults
    # [tokenias.<name>]: the Tokenias squads may run on, each with url, and optionally key, root and
    # primary = true (the one squads use unless they name another). None set: one, "main", at tokenia_url.
    tokenias: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.tokenia_specs()  # a wrong [tokenias] table is refused when the config is read

    def tokenia_specs(self) -> dict[str, TokeniaSpec]:
        """The Tokenias by name, the primary first."""
        if not self.tokenias:
            return {"main": TokeniaSpec("main", self.tokenia_url, primary=True)}
        specs = []
        for name, table in self.tokenias.items():
            if not isinstance(table, dict) or not TOKENIA_NAME.match(name):
                raise ValueError(f"[tokenias.{name}]: a Tokenia's name uses lowercase letters, digits and dashes")
            if unknown := set(table) - TOKENIA_KEYS:
                raise ValueError(f"[tokenias.{name}]: unknown keys {sorted(unknown)}")
            url = str(table.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"[tokenias.{name}]: `url` is needed, such as http://127.0.0.1:65535")
            root = str(table.get("root") or "").strip()
            specs.append(TokeniaSpec(name, url, str(table.get("key") or "").strip() or None,
                                     Path(root).expanduser().resolve() if root else None,
                                     bool(table.get("primary")) or len(self.tokenias) == 1,
                                     str(table.get("plans") or "").strip() or None))
        primaries = [s.name for s in specs if s.primary]
        if len(primaries) != 1:
            raise ValueError("[tokenias]: exactly one needs `primary = true` (the one squads use unless they "
                             f"name another); now {len(primaries)}")
        by_name = {s.name: s for s in specs}
        for spec in specs:  # `plans` names another Tokenia, one whose plans are its own
            if spec.plans is None:
                continue
            if spec.plans == spec.name or spec.plans not in by_name:
                raise ValueError(f"[tokenias.{spec.name}]: `plans` names another Tokenia in [tokenias] "
                                 f"(the one signed in to the same plans), not {spec.plans!r}")
            if by_name[spec.plans].plans:
                raise ValueError(f"[tokenias.{spec.name}]: `plans = {spec.plans!r}`, which shares "
                                 f"{by_name[spec.plans].plans!r}'s: name {by_name[spec.plans].plans!r} instead")
        return {s.name: s for s in sorted(specs, key=lambda s: not s.primary)}

    @property
    def primary_tokenia(self) -> str:
        return next(iter(self.tokenia_specs()))

    def tokenia_spec(self, name: str | None) -> TokeniaSpec | None:
        """A Tokenia by name (None: the primary); None if there's none of that name."""
        specs = self.tokenia_specs()
        return specs.get(name) if name else next(iter(specs.values()))

    @property
    def mcp_url(self) -> str:
        return f"http://{self.listen_host}:{self.mcp_port}/mcp"

    @property
    def crew_url(self) -> str:
        return f"http://{self.listen_host}:{self.mcp_port}/crew"

    @property
    def gate_url(self) -> str:  # Claude's permission prompts and questions
        return f"http://{self.listen_host}:{self.mcp_port}/gate"

    @classmethod
    def new(cls, admin: str, **overrides) -> Config:
        return cls(
            as_token=secrets.token_urlsafe(32),
            hs_token=secrets.token_urlsafe(32),
            admin=admin,
            **overrides,
        )

    @classmethod
    def load(cls, path: Path | None = None) -> Config:
        path = path or default_path()
        data = tomllib.loads(path.read_text())
        known = {f.name for f in fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
        return cls(**data)

    def save(self, path: Path | None = None) -> None:
        path = path or default_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["# Squads core configuration. Holds secrets: keep it private.\n"]
        values = asdict(self)
        tuning = values.pop("tuning") or {}
        tokenias = values.pop("tokenias") or {}
        for key, value in values.items():
            if key == "join_for" and not value:
                continue  # off unless set
            lines.append(f"{key} = {value if isinstance(value, int) else json.dumps(value)}\n")
        lines.append("\n# Squads' numbers (waits, limits, defaults): the manual's Settings chapter lists them.\n[tuning]\n")
        for key, value in tuning.items():
            lines.append(f"{key} = {json.dumps(value)}\n")
        for name, table in tokenias.items():
            lines.append(f"\n[tokenias.{name}]\n")
            for key, value in table.items():
                lines.append(f"{key} = {json.dumps(value)}\n")
        tmp = path.with_suffix(".tmp")
        write_private(tmp, "".join(lines))
        tmp.replace(path)

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def docs_root(self) -> Path:
        """Where shared documents are kept, one folder per squad: in Squads' own data, out of the bots'
        reach (the copy in a squad's files folder is for them to read)."""
        return self.data_path / "docs"

    def owner_of(self, squad) -> str:
        """The account a squad belongs to: its owner, else (a squad made before accounts, or none) the admin."""
        return (squad.owner if squad else None) or self.admin

    @property
    def page_address(self) -> str:
        """The page's address for the widget and links: `page_url`, else the one `squads up` wrote (the
        tailnet name, or the home network address), else "" (no widget, no links)."""
        if self.page_url:
            return self.page_url
        try:
            return (stack_state() / ".generated" / "page_url").read_text().strip()
        except OSError:
            return ""

    @property
    def files_root(self) -> Path:
        """Where squads' files are kept: `files_dir`, one folder per squad."""
        return Path(self.files_dir).expanduser() if self.files_dir else self.data_path / "files"

    def files_root_for(self, tokenia: str | None) -> Path:
        """Where the squads on a Tokenia keep their files: under its root if it has one."""
        spec = self.tokenia_spec(tokenia)
        return spec.own(self.files_root, "files") if spec else self.files_root

    def workspaces_for(self, tokenia: str | None) -> Path:
        """Where squads on a Tokenia get their default workspace."""
        usual = self.data_path / "workspaces"
        spec = self.tokenia_spec(tokenia)
        return spec.own(usual, "workspaces") if spec else usual

    def file_modes(self, tokenia: str | None) -> tuple[int, int]:
        """(folder, file) modes for what Squads keeps for a squad's bots on a Tokenia: private to Squads'
        user; on a Tokenia with a root, which may run as another Linux user, open to the
        group and to who the root's ACLs let in: a private mode would set the ACL mask to none."""
        spec = self.tokenia_spec(tokenia)
        return (0o770, 0o660) if spec and spec.root else (0o700, 0o600)

    def squad_files(self, squad: str, tokenia: str | None = None) -> Path:
        """Where files sent in a squad's room are kept, on its Tokenia; made private on
        first use (shared with that Tokenia's user, on one with a root)."""
        path = self.make_dir(self.files_root_for(tokenia) / squad, tokenia)
        top, names = self.safe_place(path, tokenia)
        # Squads made it: only then is it deleted. Not through a link a bot put there. Something else in
        # the mark's place (a FIFO, a folder) leaves the folder unmarked, so it's kept: never an error here.
        try:
            safefs.touch(top, names + [FILES_MARK], self.file_modes(tokenia)[1], self.file_modes(tokenia)[0])
        except OSError as e:
            log.warning("couldn't mark %s as Squads' (%s): it won't be deleted with its squad", path, e)
        return path

    def safe_place(self, path: Path, tokenia: str | None) -> tuple[Path, list[str]]:
        """`path` as a folder only Squads' user controls (a Tokenia's root, from the config) and the
        names below it, for writing there without following links (safefs)."""
        spec = self.tokenia_spec(tokenia)
        return safefs.split(path, spec.root if spec and spec.root else path.parent)

    def make_dir(self, path: Path, tokenia: str | None) -> Path:
        """One squad's folder that Squads keeps on a Tokenia (its files, its default workspace), made if
        need be with that Tokenia's folder mode (`file_modes`), going down without following links. On
        a Tokenia with a root, the group gets in even under a umask that would keep it out, a folder of
        Squads' own made narrower before is opened up, and the shared folders above it
        (`<root>/squads/…`) get the sticky bit, so that Tokenia's user can't rename one squad's folder
        and put a link in its place."""
        dirs = self.file_modes(tokenia)[0]
        top, names = self.safe_place(path, tokenia)
        shared = len(names) - 1 if dirs != 0o700 and names[:1] == [SQUADS_DIR] else 0
        with safefs.folder(top, names, dirs, open_up=dirs != 0o700, sticky=shared):
            pass
        return path

    @property
    def bot_mxid(self) -> str:
        return f"@{self.bot_localpart}:{self.server_name}"

    def bot_user(self, squad: str, name: str) -> str:
        """A bot's Matrix account: @sq_<squad>_<name>. Names have no `_`, so this can't clash with
        another squad's bot."""
        return f"@{self.user_prefix}{squad}_{name}:{self.server_name}"

    def registration_yaml(self) -> str:
        """The appservice registration file Tuwunel loads from its appservice_dir."""
        domain = re.escape(self.server_name)
        prefix = re.escape(self.user_prefix)
        return (
            "# Squads core appservice registration. Holds secrets: keep it private.\n"
            "id: squads\n"
            f"url: http://{self.listen_host}:{self.listen_port}\n"
            f"as_token: {json.dumps(self.as_token)}\n"
            f"hs_token: {json.dumps(self.hs_token)}\n"
            f"sender_localpart: {self.bot_localpart}\n"
            "rate_limited: false\n"
            "namespaces:\n"
            "  users:\n"
            "    - exclusive: true\n"
            f"      regex: '^@{prefix}.*:{domain}$'\n"
            + "".join("    - exclusive: false\n"
                      f"      regex: '^{re.escape(mxid)}$'\n" for mxid in self.join_for) +
            "  aliases:\n"
            "    - exclusive: false\n"
            f"      regex: '^#.*:{domain}$'\n"
            "  rooms: []\n"
        )
