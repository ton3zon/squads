"""Starting Squads core."""

import asyncio
from pathlib import Path

from aiohttp import web

import squads_core.app as main
from squads_core.tuning import T


async def test_start_waits_for_the_homeserver(monkeypatch, unused_tcp_port):
    """After a boot, Squads may start before Tuwunel answers: it waits instead of crashing."""
    monkeypatch.setattr(T, "homeserver_check", 0.05)
    url, stop = f"http://127.0.0.1:{unused_tcp_port}", asyncio.Event()
    waiting = asyncio.create_task(main.homeserver_up(url, stop))
    await asyncio.sleep(0.2)
    assert not waiting.done()  # nothing there yet

    async def versions(request):
        return web.json_response({"versions": ["v1.11"]})
    app = web.Application()
    app.router.add_get("/_matrix/client/versions", versions)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
    try:
        assert await asyncio.wait_for(waiting, 2) is True
    finally:
        await runner.cleanup()

    stop.set()  # told to stop while waiting: it gives up
    assert await asyncio.wait_for(main.homeserver_up(url, stop), 2) is False


def test_where_the_config_is(tmp_path, monkeypatch):
    """$SQUADS_CONFIG, else the settings file's, else ~/.config; this machine's settings file is read
    loosely (comments, quotes, `~`), and only its SQUADS_* lines."""
    from squads_core import config as cfg
    env = tmp_path / "env"
    env.write_text('# settings\nSQUADS_CONFIG="~/elsewhere/core.toml"  # mine\nPATH=/bad\n SQUADS_PORT = 1234\n')
    monkeypatch.setenv("SQUADS_ENV", str(env))
    assert cfg.machine_settings() == {"SQUADS_CONFIG": "~/elsewhere/core.toml", "SQUADS_PORT": "1234"}
    monkeypatch.delenv("SQUADS_CONFIG", raising=False)
    assert cfg.default_path() == Path("~/elsewhere/core.toml").expanduser()
    monkeypatch.setenv("SQUADS_CONFIG", str(tmp_path / "c.toml"))
    assert cfg.default_path() == tmp_path / "c.toml"
    env.unlink()
    monkeypatch.delenv("SQUADS_CONFIG")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cfg.default_path() == tmp_path / "squads" / "core.toml"


def test_files_go_under_the_data_folder_unless_told(tmp_path):
    from conftest import REAL_FILES_ROOT as files  # tests' files are kept in tmp: ask the real one

    from squads_core.config import Config
    assert files(Config.new("@you:x", data_dir=str(tmp_path))) == tmp_path / "files"
    assert files(Config.new("@you:x", files_dir="~/mine")) == Path("~/mine").expanduser()


def test_setup_wont_make_new_tokens_over_a_registration(tmp_path, monkeypatch, capsys):
    """A config not found where it's looked for, while Squads is set up: its tokens are elsewhere.
    New ones would lock the running Squads out of the homeserver."""
    import argparse

    from squads_core import cli
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)  # no Docker here: nothing to restart
    registration = cli.registration_path()
    registration.parent.mkdir(parents=True)
    registration.write_text("as_token: old\n")
    args = argparse.Namespace(config=str(tmp_path / "nowhere.toml"), admin="@you:x", force=False)
    assert cli.setup(args) == 2 and "SQUADS_CONFIG" in capsys.readouterr().err
    assert registration.read_text() == "as_token: old\n" and not (tmp_path / "nowhere.toml").exists()
    args.force = True
    assert cli.setup(args) == 0 and "as_token: old" not in registration.read_text()


def test_numbers_come_from_the_config(tmp_path):
    """Squads' numbers can be set in the config's [tuning]; the rest keep their defaults, and what can't be
    used is left out with a warning."""
    from squads_core import tuning
    from squads_core.config import Config
    from squads_core.governor import Governor
    from squads_core.registry import Squad
    path = tmp_path / "core.toml"
    config = Config.new("@maya:squads.local", tuning={"bot_settle": 30, "chain": 4, "stall": -1, "nope": 1,
                                                       "talk_default": 2.5, "talk_cap": 1})
    config.save(path)
    loaded = Config.load(path)
    assert loaded.tuning["bot_settle"] == 30 and loaded.as_token == config.as_token
    warnings = tuning.apply(loaded.tuning)
    T = tuning.T
    assert T.bot_settle == 30.0 and T.chain == 4 and T.stall == 900  # -1: kept the default
    assert any("nope: no such setting" in w for w in warnings) and any("stall: must be" in w for w in warnings)
    assert any("talk_default: must be a whole number" in w for w in warnings)
    assert any("talk_default ≤ talk_cap" in w for w in warnings) and T.talk_cap == 6  # 1 < 3: defaults kept
    assert Governor.limits(Squad(name="x")) == {"chain": 4, "turns_per_hour": 60}
    assert Governor.limits(Squad(name="y", limits={"chain": 9})) == {"chain": 9, "turns_per_hour": 60}
    table = tuning.table()
    assert "| `bot_settle` | 20 s · **here: 30 s** |" in table and "| `stall` | 900 s (15 min) |" in table


def test_numbers_that_must_agree():
    """Settings that only make sense together, or against Matrix's own numbers, are checked."""
    from squads_core import tuning
    warnings = tuning.apply({"typing_refresh": 40, "space_child_level": 100, "media_batch": 5000, "max_file_name": 8,
                             "usage_hours": 12, "page_talks": 5})
    T = tuning.T
    assert len(warnings) == 4 and T.typing_refresh == 20 and T.typing_timeout == 30
    assert T.space_child_level == 150 and T.media_batch == 300 and T.max_file_name == 90
    assert T.usage_hours == 12.0 and T.page_talks == 5
    from squads_core.files import safe_filename
    tuning.apply({"max_file_name": 20})
    assert safe_filename("a" * 50 + ".markdown") == "a" * 10 + ".markdown"


def test_a_changed_wait_reaches_the_sessions():
    """The tool-call timeouts Tokenia gets follow the waits, and are part of a session's digest."""
    from squads_core import tuning
    tuning.apply({"ask_timeout": 1200, "events_read_timeout": 10})
    assert tuning.T.tool_wait == 1500 and tuning.T.events_read_timeout == 60.0
