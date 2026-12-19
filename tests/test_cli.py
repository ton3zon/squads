"""The `squads` command: setup, install and uninstall, the stack's scripts, status. Nothing here runs
Docker or systemctl: a fake runner records the commands, and home is a temporary folder (conftest)."""

import argparse
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from squads_core import cli
from squads_core.config import Config
from squads_core.paths import STACK, stack_state


class Runner:
    """Records commands; `docker compose ps` says Tuwunel runs when `stack` is set."""

    def __init__(self, stack=False, systemd=True, linger="yes"):
        self.commands, self.envs, self.stack, self.systemd, self.linger = [], [], stack, systemd, linger

    def __call__(self, args, check=True, env=None, capture=True):
        self.commands.append(args)
        self.envs.append(env)
        out, code = "", 0
        if args[:2] == ["docker", "compose"] and "ps" in args:
            out = "abc123\n" if self.stack else ""
        if args[:3] == ["systemctl", "--user", "show-environment"]:
            code = 0 if self.systemd else 1
        if args[:3] == ["systemctl", "--user", "is-active"]:
            out = "active\n"
        if args[:2] == ["loginctl", "show-user"]:
            out = self.linger + "\n"
        return subprocess.CompletedProcess(args, code, out, "")

    def ran(self, *words):
        return [c for c in self.commands if all(w in c for w in words)]


def args(tmp_path, **kw):
    return argparse.Namespace(**{"config": str(tmp_path / "core.toml"), "admin": None, "force": False,
                                 "registration": False, **kw})


def test_setup_makes_the_config_and_the_registration_and_force_keeps_the_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    runner = Runner()
    assert cli.setup(args(tmp_path), runner) == 2  # no admin the first time
    assert cli.setup(args(tmp_path, admin="@maya:squads.local"), runner) == 0
    config = Config.load(tmp_path / "core.toml")
    registration = cli.registration_path()
    assert registration.read_text() == config.registration_yaml() and registration.stat().st_mode & 0o777 == 0o600
    assert registration.is_relative_to(stack_state()) and not runner.ran("restart")  # Tuwunel isn't running

    config.page_url, config.tuning = "https://host:65000/squads/", {"chain": 4}
    config.tokenias = {"main": {"url": "http://127.0.0.1:65535", "primary": True}, "lab": {"url": "http://127.0.0.1:65534"}}
    config.save(tmp_path / "core.toml")
    runner.stack = True
    assert cli.setup(args(tmp_path, force=True), runner) == 0  # new tokens, the same admin
    again = Config.load(tmp_path / "core.toml")
    assert again.as_token != config.as_token and again.hs_token != config.hs_token and again.admin == config.admin
    assert again.page_url == config.page_url and again.tuning == {"chain": 4} and "lab" in again.tokenias
    assert registration.read_text() == again.registration_yaml() and runner.ran("restart", "tuwunel")


def test_install_writes_the_services_and_uninstall_removes_only_its_own(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    runner = Runner()
    assert cli.install(args(tmp_path, admin="@maya:squads.local"), runner) == 0
    units = cli.unit_dir()
    core = (units / "squads-core.service").read_text()
    assert f"ExecStart={sys.executable} -m squads_core --config {tmp_path / 'core.toml'} run" in core
    assert cli.MARK in (units / "squads-backup.service").read_text() and "04:30" in (units / "squads-backup.timer").read_text()
    assert runner.ran("enable", "squads-core.service") and runner.ran("enable", "--now", "squads-backup.timer")
    assert runner.ran("restart", "squads-core.service")

    (units / "squads-backup.timer").write_text("[Timer]\n")  # someone else's
    assert cli.uninstall(args(tmp_path), runner) == 0
    assert not (units / "squads-core.service").exists() and (units / "squads-backup.timer").exists()
    assert "left alone" in capsys.readouterr().out and (tmp_path / "core.toml").exists()


def test_the_services_find_what_install_found(tmp_path, monkeypatch):
    """The config goes into the units by full path (a service doesn't start where `squads install`
    ran), with the stack folder the environment chose; odd characters are quoted for systemd."""
    monkeypatch.setenv("SQUADS_STATE", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    units = cli.units(Path("my 100% stuff/core.toml"), "/opt/py env/bin/python")
    core = units["squads-core.service"]
    assert f'ExecStart="/opt/py env/bin/python" -m squads_core --config "{tmp_path}/my 100%% stuff/core.toml" run' in core
    assert f'Environment="SQUADS_STATE={tmp_path}/state"' in core and "SQUADS_ENV" not in core
    assert 'Environment="SQUADS_STATE=' in units["squads-backup.service"]
    assert cli.unit_setting("SQUADS_ENV", '/a "b"/100%') == '"SQUADS_ENV=/a \\"b\\"/100%%"'


def test_install_says_when_the_services_stop_at_logout_and_keeps_a_config_it_found(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert cli.install(args(tmp_path, admin="@maya:squads.local"), Runner(linger="no")) == 0
    assert "enable-linger" in capsys.readouterr().out
    assert cli.install(args(tmp_path, admin="@nico:squads.local"), Runner()) == 0  # a typo, say
    out = capsys.readouterr()
    assert "enable-linger" not in out.out and "stays @maya:squads.local" in out.err
    assert Config.load(tmp_path / "core.toml").admin == "@maya:squads.local"


def test_install_without_systemd_says_how_to_run_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert cli.install(args(tmp_path, admin="@maya:squads.local"), Runner(systemd=False)) == 0
    assert "squads run" in capsys.readouterr().out and not cli.unit_dir().exists()


def test_the_stack_scripts_get_the_shipped_files_this_machines_state_and_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = Path.home() / ".config" / "squads" / "env"
    settings.parent.mkdir(parents=True)
    settings.write_text("SQUADS_PORT=12345\nSQUADS_BACKUPS=~/kept\n")
    runner = Runner()
    assert cli.up(args(tmp_path, registration=True), runner) == 0
    env = runner.envs[-1]
    assert runner.commands[-1] == ["bash", str(STACK / "up.sh")]
    assert env["SQUADS_STACK"] == str(STACK) and env["SQUADS_STATE"] == str(stack_state())
    assert env["SQUADS_PORT"] == "12345" and env["SQUADS_REGISTRATION"] == "true"

    Config.new("@maya:squads.local", data_dir=str(tmp_path / "data"), files_dir=str(tmp_path / "files"),
               tokenias={"main": {"url": "http://a", "primary": True},
                         "lab": {"url": "http://b", "root": str(tmp_path / "shared")}}
               ).save(tmp_path / "core.toml")
    (tmp_path / "shared").mkdir()
    assert cli.backup(args(tmp_path), runner) == 0
    env = runner.envs[-1]
    assert runner.commands[-1] == ["bash", str(STACK / "backup.sh")]
    assert env["SQUADS_DATA"] == str(tmp_path / "data") and env["SQUADS_BACKUPS"] == str(Path.home() / "kept")
    assert env["SQUADS_FILES"].splitlines() == [str(tmp_path / "files"), str(tmp_path / "shared" / "squads" / "files")]
    assert env["SQUADS_CONFIG"] == str(tmp_path / "core.toml") and env["SQUADS_PYTHON"] == sys.executable


def test_the_shipped_scripts_parse():
    for script in ("up.sh", "backup.sh"):
        assert subprocess.run(["bash", "-n", str(STACK / script)]).returncode == 0
    for name in ("docker-compose.yml", "env.example", "patch-element.py", "templates/Caddyfile", "templates/tuwunel.toml"):
        assert (STACK / name).is_file()


def test_the_page_address_is_the_configs_else_the_one_squads_up_found(tmp_path):
    config = Config.new("@maya:squads.local")
    assert config.page_address == ""  # no widget, no links
    found = stack_state() / ".generated" / "page_url"
    found.parent.mkdir(parents=True)
    found.write_text("https://box.tail.ts.net:65000/squads/\n")
    assert config.page_address == "https://box.tail.ts.net:65000/squads/"
    config.page_url = "https://elsewhere:65000/squads/"
    assert config.page_address == "https://elsewhere:65000/squads/"


def test_status_says_what_answers_and_what_to_do(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    runner = Runner()
    results = cli.checks(tmp_path / "core.toml", runner, get=lambda url, headers=None: 200)
    assert results[-1][0] is False and "squads install" in results[-1][2]  # no config yet

    cli.setup(args(tmp_path, admin="@maya:squads.local"), runner)
    config = Config.load(tmp_path / "core.toml")
    config.tokenias = {"main": {"url": "http://a", "primary": True, "key": "sk-1"},
                       "lab": {"url": "http://b", "key": "sk-2"}}
    config.as_token = "changed"  # its registration has the old one
    config.save(tmp_path / "core.toml")
    asked = {}

    def get(url, headers=None):
        asked[url] = headers
        return 401 if url.startswith("http://b") else 200
    found = {what: (ok, detail) for ok, what, detail in cli.checks(tmp_path / "core.toml", runner, get)}
    assert found["registration"][0] is False and "squads setup" in found["registration"][1]  # tokens changed
    assert found["Tokenia main (primary)"][0] and asked["http://a/v1/models"] == {"Authorization": "Bearer sk-1"}
    assert found["Tokenia lab"] == (False, "http://b: HTTP 401 (check its key)")
    assert found["Squads core"] == (True, "running") and found["page address"][0] is None
    assert not any("sk-" in detail for _, detail in found.values())  # keys are never shown


def test_no_test_runs_a_real_command(tmp_path, monkeypatch):
    """A test that forgets its fake runner fails, instead of reaching this machine's Docker."""
    import pytest
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(AssertionError, match="a test ran a real command: docker compose"):
        cli.stack_running()


def test_matrix_ids_and_owners():
    from squads_core.config import Config
    from squads_core.mxids import localpart
    assert localpart("@maya:squads.local") == "maya" and localpart("maya") == "maya"
    config = Config.new("@admin:squads.local")
    assert config.owner_of(None) == "@admin:squads.local"
    assert config.owner_of(SimpleNamespace(owner="")) == "@admin:squads.local"
    assert config.owner_of(SimpleNamespace(owner="@maya:squads.local")) == "@maya:squads.local"
