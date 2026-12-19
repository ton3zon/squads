"""Where Squads' files are: what ships with it, inside the package, and what this machine keeps.

Shipped (read-only, wherever pip or pipx put the package):
- `MANUAL`: the manual's chapters, served at /help;
- `SKILLS`: what every bot (squads) and every captain (crew) is told;
- `STACK`: the Matrix stack: its compose file, config templates, scripts and systemd units.

Kept on this machine, outside the package (functions: the environment is read when they're called):
- `env_file()`: this machine's settings (SQUADS_*), `$SQUADS_ENV` or ~/.config/squads/env;
- `stack_state()`: the stack's secrets and rendered configs, `$SQUADS_STATE` or ~/.local/share/squads/matrix.
Squads core's own config and data are in config.py (`default_path`, `Config.data_dir`).
"""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
DATA = PACKAGE / "data"
MANUAL = DATA / "manual"
SKILLS = DATA / "skills"
STACK = DATA / "matrix"


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()


def data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()


def env_file() -> Path:
    return Path(os.environ.get("SQUADS_ENV") or config_home() / "squads" / "env").expanduser()


def stack_state() -> Path:
    return Path(os.environ.get("SQUADS_STATE") or data_home() / "squads" / "matrix").expanduser()
