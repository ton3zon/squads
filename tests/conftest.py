import pytest

from squads_core.config import Config

REAL_FILES_ROOT = Config.files_root.fget  # for the one test of where files go


@pytest.fixture(autouse=True)
def files_in_tmp(tmp_path):
    """Squads' files folder is a temporary one in tests, never the real one: a test that
    deletes a squad must not reach a real folder. Its own MonkeyPatch, so a test's
    `monkeypatch.undo()` can't lift it."""
    patch = pytest.MonkeyPatch()
    patch.setattr(Config, "files_root", property(lambda self: tmp_path / "files"))
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def machine_in_tmp(tmp_path, monkeypatch):
    """No test reads or writes this machine's Squads folders: home, config and data are temporary, and
    no SQUADS_* setting of the machine's environment reaches a test."""
    import os
    home = tmp_path / "home"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith("SQUADS_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    # Nor runs a command of the `squads` CLI for real: Docker Compose finds the stack by its project
    # name, not its folder, so a test could reach this machine's Tuwunel.
    from squads_core import cli

    def refuse(args, **kwargs):
        raise AssertionError(f"a test ran a real command: {' '.join(args)}")
    monkeypatch.setattr(cli, "execute", refuse)


@pytest.fixture(autouse=True)
def agents_as_written():
    """What Tokenia said about each agent (agents.learn) doesn't carry from one test to the next."""
    from squads_core import agents
    agents.forget()
    yield
    agents.forget()


@pytest.fixture(autouse=True)
def default_numbers():
    """Squads' numbers (tuning) start from their defaults in each test; except that a turn answering only
    other bots doesn't wait for more of their messages (bot_settle), but in the one test about it."""
    from squads_core import tuning
    tuning.apply({})
    tuning.T.bot_settle = 0.0
    yield
    tuning.apply({})
