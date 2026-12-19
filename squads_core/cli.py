"""The `squads` command.

    squads up [--registration]     start the Matrix stack: Tuwunel, Element and Caddy (Docker Compose)
    squads install [--admin ID]    Squads core's config, appservice registration and services
    squads status                  what runs, what answers, and what's missing
    squads logs [matrix]           follow Squads core's log, or the Matrix stack's
    squads backup                  a backup now (the timer makes one nightly)
    squads down                    stop the Matrix stack (its data is kept)
    squads uninstall               remove the services (config, data and backups are kept)
    squads setup [--admin ID] [--force]   only the config and the registration
    squads run                     run Squads core in the foreground (the service does this)

This machine's settings (port, Tailscale, where things go) are in ~/.config/squads/env
(data/matrix/env.example); a SQUADS_* variable in the environment wins.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .config import Config, default_path, machine_settings, write_private
from .paths import STACK, config_home, env_file, stack_state

UNITS = ("squads-core.service", "squads-backup.service", "squads-backup.timer")
MARK = "# Written by `squads install`."  # a unit file of ours: uninstall removes only those


class Failure(Exception):
    """A command that can't go on: its message is for the user."""


def settings() -> dict[str, str]:
    """This machine's settings for the stack's scripts: the settings file, then the environment."""
    found = machine_settings()
    found.update({k: v for k, v in os.environ.items() if k.startswith("SQUADS_")})
    return {k: os.path.expanduser(v) if v.startswith("~") else v for k, v in found.items()}


def registration_path() -> Path:
    return stack_state() / "appservices" / "squads.yaml"


def compose(*args: str) -> list[str]:
    return ["docker", "compose", "-f", str(STACK / "docker-compose.yml"), "--project-directory", str(stack_state()),
            *args]


execute = subprocess.run  # every command the CLI runs goes through it: the tests replace it with a refusal


def run_command(args: list[str], check: bool = True, env: dict | None = None,
                capture: bool = True) -> subprocess.CompletedProcess:
    return execute(args, check=check, text=True, env=env, capture_output=capture)


def stack_running(runner: Callable = run_command) -> bool:
    """Whether the Matrix stack's Tuwunel container runs."""
    if not shutil.which("docker"):
        return False
    done = runner(compose("ps", "-q", "tuwunel"), check=False)
    return done.returncode == 0 and bool(done.stdout.strip())


# setup and install

def setup(args: argparse.Namespace, runner: Callable = run_command) -> int:
    """The config (new tokens the first time, or with --force) and the appservice registration
    Tuwunel loads. Tuwunel is restarted if it runs and the registration changed."""
    path, registration = Path(args.config), registration_path()
    if not path.exists() and registration.exists() and not args.force:
        print(f"No config at {path}, but Squads is set up already ({registration} exists): its config is "
              f"elsewhere. Set SQUADS_CONFIG (in {env_file()}) to it, or use --force to start over with new "
              "tokens.", file=sys.stderr)
        return 2
    if path.exists() and not args.force:
        config = Config.load(path)
        print(f"Keeping {path} (use --force to make new tokens).")
        if args.admin and args.admin != config.admin:
            print(f"Its admin stays {config.admin}, not {args.admin}: change `admin` in it, or use --force.",
                  file=sys.stderr)
    else:
        admin = args.admin or (Config.load(path).admin if path.exists() else None)
        if not admin:
            print("--admin is needed the first time: your Matrix ID, e.g. --admin @you:squads.local",
                  file=sys.stderr)
            return 2
        if path.exists():  # --force: new tokens, every other setting kept
            config, fresh = Config.load(path), Config.new(admin)
            config.as_token, config.hs_token, config.admin = fresh.as_token, fresh.hs_token, admin
        else:
            config = Config.new(admin)
        config.save(path)
        print(f"Wrote {path}")
    before = registration.read_text() if registration.exists() else None
    registration.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private(registration, config.registration_yaml())  # its tokens are secrets
    if before != registration.read_text():
        print(f"Wrote {registration}")
        if stack_running(runner):
            runner(compose("restart", "tuwunel"))  # it reads appservices only at start
            print("Restarted Tuwunel, which loads it at start.")
        else:
            print("Tuwunel loads it when it starts: `squads up`.")
    return 0


def unit_dir() -> Path:
    return config_home() / "systemd" / "user"


def unit_word(value: str) -> str:
    """One word of a unit's command line: systemd expands % and $, and splits on spaces."""
    value = value.replace("%", "%%").replace("$", "$$")
    if any(c in value for c in " \t\"'\\"):
        value = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def unit_setting(name: str, value: str) -> str:
    """One NAME=value of a unit's Environment=, quoted: systemd expands % there, and splits on spaces."""
    pair = f"{name}={value}".replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{pair}"'


def units(config_path: Path, python: str = sys.executable) -> dict[str, str]:
    """The systemd user units: Squads core, and the nightly backup. They name the config by its full
    path, and carry the folders the environment chose, so they find what this command found."""
    command = f"{unit_word(python)} -m squads_core --config {unit_word(str(config_path.expanduser().absolute()))}"
    environment = "".join(f"Environment={unit_setting(name, str(Path(os.environ[name]).expanduser().absolute()))}\n"
                          for name in ("SQUADS_ENV", "SQUADS_STATE") if os.environ.get(name))
    return {
        "squads-core.service": f"""{MARK}
[Unit]
Description=Squads core (Matrix appservice)

[Service]
{environment}ExecStart={command} run
Restart=on-failure
RestartSec=5
# Files it makes (registry, Matrix state) are private to the user.
UMask=0077
NoNewPrivileges=yes
MemoryMax=2G

[Install]
WantedBy=default.target
""",
        "squads-backup.service": f"""{MARK}
[Unit]
Description=Back up Squads (registry, config, files, Matrix database, CA)

[Service]
Type=oneshot
{environment}ExecStart={command} backup
UMask=0077
""",
        "squads-backup.timer": f"""{MARK}
[Unit]
Description=Back up Squads nightly

[Timer]
OnCalendar=*-*-* 04:30
RandomizedDelaySec=10m
Persistent=true

[Install]
WantedBy=timers.target
""",
    }


def systemd_user(runner: Callable = run_command) -> bool:
    return bool(shutil.which("systemctl")) and runner(["systemctl", "--user", "show-environment"],
                                                       check=False).returncode == 0


def lingering(runner: Callable = run_command) -> bool:
    """Whether this user's services run without a login (systemd's "linger")."""
    if not shutil.which("loginctl"):
        return True  # can't tell: say nothing
    done = runner(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"], check=False)
    return done.returncode != 0 or done.stdout.strip() != "no"


def install(args: argparse.Namespace, runner: Callable = run_command) -> int:
    if (done := setup(args, runner)) != 0:
        return done
    if not systemd_user(runner):
        print("No systemd user session here, so no service and no nightly backup were installed: run "
              "`squads run` yourself (in a terminal, tmux, or your own supervisor), and `squads backup` now and then.")
        return 0
    folder = unit_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in units(Path(args.config)).items():
        target = folder / name
        if target.exists() and MARK not in target.read_text():
            print(f"Replacing {target} (an older Squads unit).")
        target.write_text(text)
    runner(["systemctl", "--user", "daemon-reload"])
    runner(["systemctl", "--user", "enable", "squads-core.service"])
    runner(["systemctl", "--user", "enable", "--now", "squads-backup.timer"])
    runner(["systemctl", "--user", "restart", "squads-core.service"])
    print(f"Squads core is running ({folder / 'squads-core.service'}); it starts at login. "
          "Logs: squads logs. Health: squads status.")
    if not lingering(runner):
        print("It stops when you log out, and starts only when you log in. To keep it running (on a server, "
              "say): loginctl enable-linger")
    print("Backups run nightly into "
          f"{settings().get('SQUADS_BACKUPS') or '~/.local/share/squads-backups'} (squads backup).")
    return 0


def uninstall(args: argparse.Namespace, runner: Callable = run_command) -> int:
    folder, removed = unit_dir(), []
    for name in UNITS:
        target = folder / name
        if not target.exists():
            continue
        if MARK not in target.read_text():
            print(f"{target} isn't one `squads install` wrote: left alone.")
            continue
        runner(["systemctl", "--user", "disable", "--now", name], check=False)
        target.unlink()
        removed.append(name)
    if removed:
        runner(["systemctl", "--user", "daemon-reload"], check=False)
    print(f"Removed {', '.join(removed) or 'no services'}. Kept: the config ({args.config}), the data and "
          f"the Matrix stack ({stack_state()}; `squads down` stops it), and the backups.")
    return 0


# the Matrix stack

def script_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.update(settings())
    env.update({"SQUADS_STACK": str(STACK), "SQUADS_STATE": str(stack_state()), **(extra or {})})
    return env


def up(args: argparse.Namespace, runner: Callable = run_command) -> int:
    if not shutil.which("docker"):
        raise Failure("`squads up` needs Docker with Compose v2 (`docker compose`).")
    extra = {"SQUADS_REGISTRATION": "true" if args.registration else "false"}
    return runner(["bash", str(STACK / "up.sh")], check=False, env=script_env(extra), capture=False).returncode


def down(args: argparse.Namespace, runner: Callable = run_command) -> int:
    return runner(compose("down"), check=False, capture=False).returncode


def backup(args: argparse.Namespace, runner: Callable = run_command) -> int:
    config = Config.load(Path(args.config))
    folders = dict.fromkeys(str(config.files_root_for(name)) for name in [None, *config.tokenia_specs()])
    extra = {"SQUADS_CONFIG": str(Path(args.config)), "SQUADS_ENV": str(env_file()),
             "SQUADS_DATA": str(config.data_path), "SQUADS_FILES": "\n".join(folders),
             "SQUADS_PYTHON": sys.executable}
    return runner(["bash", str(STACK / "backup.sh")], check=False, env=script_env(extra), capture=False).returncode


def logs(args: argparse.Namespace, runner: Callable = run_command) -> int:
    if args.what == "matrix":
        command = compose("logs", "-f", "--tail", "50")
    else:
        command = ["journalctl", "--user", "-u", "squads-core", "-f", "-n", "50", "-o", "cat"]
    try:
        return runner(command, check=False, capture=False).returncode
    except KeyboardInterrupt:
        return 0


# status

def answers(url: str, headers: dict | None = None, timeout: float = 3) -> int | None:
    """The HTTP status a GET gets (any certificate: Caddy's is from its own CA), or None: no answer."""
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout,
                                    context=context) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return None


def checks(config_path: Path, runner: Callable = run_command,
           get: Callable[..., int | None] = answers) -> list[tuple[bool | None, str, str]]:
    """(ok, what, detail) for each part; ok None: a note, not a problem."""
    found: list[tuple[bool | None, str, str]] = []
    port = settings().get("SQUADS_PORT", "65000")
    env = env_file()
    found.append((None, "settings", str(env) if env.exists() else f"none at {env}: the defaults"))
    if not config_path.exists():
        found.append((False, "config", f"none at {config_path}: `squads install --admin @you:squads.local`"))
        return found
    try:
        config = Config.load(config_path)
    except Exception as e:
        found.append((False, "config", f"{config_path} can't be read: {e}"))
        return found
    found.append((True, "config", f"{config_path} (admin {config.admin})"))
    registration = registration_path()
    if not registration.exists():
        found.append((False, "registration", f"none at {registration}: `squads setup`"))
    else:
        same = registration.read_text() == config.registration_yaml()
        found.append((same, "registration", str(registration) if same else
                      f"{registration} doesn't match the config's tokens: `squads setup`"))
    matrix = get(f"https://127.0.0.1:{port}/_matrix/client/versions")
    found.append((matrix == 200, "Matrix stack", f"https://localhost:{port}/" if matrix == 200 else
                  f"no answer on port {port}: `squads up`"))
    if systemd_user(runner):
        active = runner(["systemctl", "--user", "is-active", "squads-core"], check=False).stdout.strip()
        found.append((active == "active", "Squads core", "running" if active == "active" else
                      f"{active or 'not installed'}: `squads install`, then `squads logs`"))
        timer = runner(["systemctl", "--user", "is-active", "squads-backup.timer"], check=False).stdout.strip()
        found.append((timer == "active", "nightly backups", "on" if timer == "active" else f"{timer}: `squads install`"))
    page = get(f"http://{config.listen_host}:{config.page_port}/help/")
    found.append((page == 200, "page and manual", f"https://localhost:{port}/squads/" if page == 200 else
                  "no answer: Squads core isn't running"))
    for name, spec in config.tokenia_specs().items():
        status = get(f"{spec.url.rstrip('/')}/v1/models", {"Authorization": f"Bearer {spec.key}"} if spec.key else None)
        label = f"Tokenia {name}" + (" (primary)" if spec.primary else "")
        found.append((status == 200, label, spec.url if status == 200 else
                      f"{spec.url}: " + ("no answer" if status is None else f"HTTP {status}" +
                                         (" (check its key)" if status in (401, 403) else ""))))
    address = config.page_address
    found.append((bool(address) or None, "page address", address or
                  "none: no widget in Element and no links; `squads up` finds one, or set page_url"))
    backups = Path(settings().get("SQUADS_BACKUPS") or Path.home() / ".local" / "share" / "squads-backups")
    done = sorted(p for p in backups.glob("2*") if p.is_dir() and not p.name.endswith(".partial"))
    if done:
        age = (time.time() - done[-1].stat().st_mtime) / 3600
        found.append((age < 48, "last backup", f"{done[-1]} ({age:.0f} h ago)"))
    else:
        found.append((None, "last backup", f"none yet in {backups}"))
    return found


def status(args: argparse.Namespace, runner: Callable = run_command) -> int:
    results = checks(Path(args.config), runner)
    for ok, what, detail in results:
        print(f"{'✓' if ok else '·' if ok is None else '✗'} {what}: {detail}")
    return 1 if any(ok is False for ok, _, _ in results) else 0


def run(args: argparse.Namespace) -> int:
    from .app import run as run_core
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)  # its lines carry the hs_token
    return asyncio.run(run_core(args))


COMMANDS = {"setup": setup, "install": install, "uninstall": uninstall, "up": up, "down": down,
            "backup": backup, "logs": logs, "status": status, "run": run}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="squads", description="Squads: you and AI bots, in Matrix rooms.")
    p.add_argument("--config", default=str(default_path()), help="Squads core's config (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")
    up_ = sub.add_parser("up", help="start the Matrix stack (Tuwunel, Element, Caddy); safe to re-run")
    up_.add_argument("--registration", action="store_true", help="let someone register (with the token)")
    sub.add_parser("down", help="stop the Matrix stack (its data is kept)")
    for name, text in (("install", "set up Squads core and its services, and start it"),
                       ("setup", "only the config and the appservice registration")):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--admin", help="your Matrix ID, e.g. @you:squads.local (the first time)")
        cmd.add_argument("--force", action="store_true", help="new appservice tokens (other settings are kept)")
    sub.add_parser("uninstall", help="remove the services; config, data and backups are kept")
    sub.add_parser("status", help="what runs, what answers, and what's missing")
    log = sub.add_parser("logs", help="follow Squads core's log, or the Matrix stack's")
    log.add_argument("what", nargs="?", choices=["core", "matrix"], default="core")
    sub.add_parser("backup", help="a backup now")
    sub.add_parser("run", help="run Squads core in the foreground (the service does this)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return COMMANDS[args.cmd](args)
    except Failure as e:
        print(e, file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"{' '.join(e.cmd)} failed: {(e.stderr or '').strip() or e.returncode}", file=sys.stderr)
        return 1
    except FileNotFoundError as e:  # a program this command needs (docker, systemctl), or the config
        print(f"Not found: {e.filename or e}", file=sys.stderr)
        return 1
