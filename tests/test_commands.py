"""The user's commands against an in-memory registry, a fake Matrix and a fake Tokenia."""

import asyncio
from pathlib import Path

import pytest

from squads_core.commands import Commands, parse
from squads_core.config import Config
from squads_core.errors import UserError
from squads_core.keys import JOINED
from squads_core.registry import Registry
from squads_core.service import Squads

from fakes import CATALOG, FakeSessions, ServiceMatrix, fake_quota


@pytest.fixture
def env(tmp_path):
    config = Config.new("@maya:squads.local", data_dir=str(tmp_path))
    registry = Registry(":memory:")
    matrix = ServiceMatrix()
    state = {"catalog": CATALOG, "sessions": FakeSessions(config)}

    async def models():
        return state["catalog"]

    squads = Squads(config, registry, matrix, models, sessions=state["sessions"])
    return Commands(squads), registry, matrix, state


async def test_help(env):
    cmd, *_ = env
    assert "bot add" in await cmd.handle("help")
    assert "bot add" in await cmd.handle("!help")
    assert "`https://<address>:65000/help`" in await cmd.handle("help")  # the manual (no page_url here)
    cmd.squads.config.page_url = "https://box.example.ts.net:65000/squads/"
    assert "https://box.example.ts.net:65000/help " in await cmd.handle("help")
    cmd.squads.config.page_url = "https://squads.example.ts.net:65000/squads/"  # a host called squads…
    assert "https://squads.example.ts.net:65000/help " in await cmd.handle("help")
    assert "No bots yet" in await cmd.handle("/bot list")
    assert "Unknown command" in await cmd.handle("frobnicate now")


def test_parse_quotes_and_flags():
    words, opts, flags = parse('bot add web alice captain role="code review"')
    assert words == ["bot", "add", "web", "alice"]
    assert opts == {"role": "code review"}
    assert flags == {"captain"}
    assert parse("squad delete web confirm")[2] == {"confirm"}
    with pytest.raises(UserError):
        parse('bot add x prompt="unclosed')


async def test_bots_belong_to_their_squad(env, tmp_path):
    cmd, registry, matrix, state = env
    assert "No squad called `web`" in await cmd.handle("bot add web alice agent=claude")
    assert (await cmd.handle("squad open web about='the website'")).startswith("✅")
    assert "already" in await cmd.handle("squad open web")
    await cmd.handle("squad open api")

    out = await cmd.handle(f"bot add web alice agent=claude workspace={tmp_path} about='writes code'")
    assert out.startswith("✅") and "It's the squad's captain" in out  # the first bot leads
    bot = registry.bot("web", "alice")
    assert (bot.agent, bot.model, bot.workspace, bot.access, bot.captain) == (
        "claude", "claude", str(tmp_path), "yolo", True)  # yolo: the default
    assert bot.mxid == "@sq_web_alice:squads.local"
    assert ("user", "@sq_web_alice:squads.local", "alice") in matrix.calls
    assert ("join", "@sq_web_alice:squads.local", "!room1:x") in matrix.calls

    # the same name in another squad is another bot, with its own account
    await cmd.handle("bot add api alice agent=codex")
    assert registry.bot("api", "alice").mxid == "@sq_api_alice:squads.local"
    assert registry.bot("web", "alice").agent == "claude"

    assert "already has a bot" in await cmd.handle("bot add web alice agent=claude")
    assert "needs an agent" in await cmd.handle("bot add web bob")
    assert "Unknown agent" in await cmd.handle("bot add web bob agent=gemini")
    assert "isn't a `claude` model" in await cmd.handle("bot add web bob agent=claude model=codex")
    assert "name uses" in await cmd.handle("bot add web Bob! agent=claude")
    assert "is taken" in await cmd.handle("bot add web maya agent=claude")  # names that mean someone (C1)
    assert "is taken" in await cmd.handle("bot add web squads agent=claude")

    out = await cmd.handle("bot set web alice model=claude-flash access=ro role=lead")
    alice = registry.bot("web", "alice")
    assert (alice.model, alice.access, alice.role) == ("claude-flash", "ro", "lead") and "starts over" not in out
    out = await cmd.handle("bot set web alice agent=codex")  # a bot keeps its agent
    assert "agent can't change" in out and "bot remove web alice" in out
    assert registry.bot("web", "alice").agent == "claude" and ("web", "alice") not in state["sessions"].dropped
    assert (await cmd.handle("bot set web alice agent=claude model=claude")).startswith("✅")  # the same agent
    assert "access" in await cmd.handle("bot set web alice access=root")
    assert "Folder" in await cmd.handle("bot set web alice scope=/nope/a,/nope/b")
    assert registry.bot("web", "alice").scope == ["/nope/a", "/nope/b"]
    assert "Nothing to change" in await cmd.handle("bot set web alice")

    listing = await cmd.handle("bot list")
    assert "**web**" in listing and "**api**" in listing
    assert "**api**" not in await cmd.handle("bot list web")
    assert "alice** in **web** · captain" in await cmd.handle("bot show web alice")
    assert "has no bot called `ghost`" in await cmd.handle("bot show web ghost")


async def test_captains(env):
    cmd, registry, matrix, _ = env
    await cmd.handle("squad open web")
    out = await cmd.handle("bot add web cur agent=cursor")  # Cursor can't lead
    assert "can't be one" in out and registry.captain("web") is None
    await cmd.handle("bot add web cap agent=claude")
    assert registry.captain("web").name == "cap"  # the first that can lead
    await cmd.handle("bot add web dev agent=codex role=backend")
    assert not registry.bot("web", "dev").captain

    out = await cmd.handle("bot set web dev captain")
    assert registry.captain("web").name == "dev" and not registry.bot("web", "cap").captain
    assert "**dev** · captain · backend · codex/codex" in await cmd.handle("squad show web")
    assert "Cursor can't use the crew tools" in await cmd.handle("bot set web cur captain")
    assert "agent can't change" in await cmd.handle("bot set web dev agent=cursor")
    assert registry.bot("web", "dev").agent == "codex"
    assert "Cursor can't use the crew tools" in await cmd.handle("bot add web cur2 agent=cursor captain")

    out = await cmd.handle("bot remove web dev")
    assert "no captain now" in out and registry.captain("web") is None


async def test_removing_a_bot(env):
    cmd, registry, matrix, state = env
    await cmd.handle("squad open web")
    await cmd.handle("bot add web cap agent=claude")
    await cmd.handle("bot add web dev agent=codex")
    left = []
    cmd.squads.on_member_left = lambda squad, bot: left.append((squad, bot)) or asyncio.sleep(0)
    out = await cmd.handle("bot remove web dev")
    assert "removed" in out and registry.bot("web", "dev") is None and "kept" not in out
    assert left == [("web", "dev")]  # its open tasks are given back (C2)
    assert ("web", "dev") in state["sessions"].dropped
    assert ("leave", "@sq_web_dev:squads.local", "!room1:x") in matrix.calls
    assert "Stopped" in await cmd.handle("bot stop web cap") or "nothing running" in await cmd.handle("bot stop web cap")
    assert "starts over" in await cmd.handle("bot reset web cap")
    await cmd.handle("bot add web qa agent=claude")
    out = await cmd.handle("bot remove web qa keep")
    assert "qa's conversation is kept: `claude:kept-qa`" in out and "claude --resume kept-qa" in out


async def test_copying_a_bot(env, tmp_path):
    cmd, registry, *_ = env
    await cmd.handle("squad open web")
    await cmd.handle("squad open api")
    f = tmp_path / "p.md"
    f.write_text("You review code.")
    await cmd.handle(f"bot add web rev agent=codex access=yolo role=reviewer prompt=@{f} workspace={tmp_path}")
    await cmd.handle("bot add api lead agent=claude")
    out = await cmd.handle("bot copy web rev api")
    assert out.startswith("✅") and "starting fresh" in out
    copy = registry.bot("api", "rev")
    assert (copy.agent, copy.access, copy.role, copy.prompt) == ("codex", "yolo", "reviewer", "You review code.")
    assert copy.workspace is None and not copy.captain and copy.session is None  # the squad's, a fresh start
    assert copy.mxid == "@sq_api_rev:squads.local"
    assert "already has a bot" in await cmd.handle("bot copy web rev api")
    await cmd.handle("bot copy web rev api rev2")
    assert registry.bot("api", "rev2").role == "reviewer"
    assert "Usage" in await cmd.handle("bot copy web rev")


async def test_folders_are_full_paths(env, tmp_path):
    cmd, registry, *_ = env
    assert "isn't a full path" in await cmd.handle("squad open web workspace=code/web")
    assert registry.squad("web") is None  # nothing made
    await cmd.handle(f"squad open web workspace={tmp_path}")
    assert "isn't a full path" in await cmd.handle("bot add web dev agent=codex workspace=web")
    assert "isn't a full path" in await cmd.handle(f"bot add web dev agent=codex scope={tmp_path},docs")
    assert registry.bot("web", "dev") is None
    await cmd.handle(f"bot add web dev agent=codex workspace=~/ scope={tmp_path}")
    dev = registry.bot("web", "dev")
    assert dev.workspace == str(Path.home()) and dev.scope == [str(tmp_path)]
    assert "isn't a full path" in await cmd.handle("squad set web workspace=elsewhere")
    assert registry.squad("web").workspace == str(tmp_path)


async def test_default_model_for_harness_vendor(env):
    cmd, registry, *_ = env
    await cmd.handle("squad open web")
    assert (await cmd.handle("bot add web local agent=opencode")).startswith("✅")
    assert registry.bot("web", "local").model == "opencode-free"
    await cmd.handle("bot set web local model=opencode-local")
    assert registry.bot("web", "local").model == "opencode-local"


async def test_prompt_from_file(env, tmp_path):
    cmd, registry, *_ = env
    await cmd.handle("squad open web")
    f = tmp_path / "p.md"
    f.write_text("You review code.\n")
    await cmd.handle(f"bot add web rev agent=codex prompt=@{f}")
    assert registry.bot("web", "rev").prompt == "You review code."
    assert "isn't a regular file" in await cmd.handle("bot set web rev prompt=@/no/such/file")
    assert "isn't a regular file" in await cmd.handle("bot set web rev prompt=@/dev/zero")  # would never end
    assert "isn't a regular file" in await cmd.handle(f"bot set web rev prompt=@{tmp_path}")
    big = tmp_path / "big.md"
    big.write_text("x" * 100_001)
    assert "too big" in await cmd.handle(f"bot set web rev prompt=@{big}")
    binary = tmp_path / "b.bin"
    binary.write_bytes(b"\xff\xfe\x00\x81")
    assert "isn't a text file" in await cmd.handle(f"bot set web rev prompt=@{binary}")
    out = await cmd.handle("bot show web rev")
    assert "prompt: 16 characters" in out and "You review code" not in out  # never echoed


async def test_tokenia_down_still_registers(env):
    cmd, registry, _, state = env
    await cmd.handle("squad open web")
    state["catalog"] = None
    out = await cmd.handle("bot add web x agent=whatever")
    assert out.startswith("✅") and "weren't checked" in out
    assert registry.bot("web", "x").model == "whatever"


async def test_squad_settings_pause_and_usage(env):
    cmd, registry, matrix, _ = env
    await cmd.handle("squad open web")
    await cmd.handle("bot add web cap agent=claude")
    out = await cmd.handle("squad set web chain=3 turns_per_hour=1,000")
    assert "chain=3" in out and "turns_per_hour=1,000" in out
    await cmd.handle("squad set web chain=")  # back to the default
    assert "chain" not in cmd.squads.registry.squad("web").limits
    assert "Settings:" in await cmd.handle("squad set web tokens_per_day=5")
    assert "whole number" in await cmd.handle("squad set web chain=lots")
    assert "Settings:" in await cmd.handle("squad set web colour=red")
    assert "paused" in await cmd.handle("squad pause web")
    assert registry.squad("web").paused == "paused by you"
    assert "already paused" in await cmd.handle("squad pause web")
    assert "**web** · paused (paused by you) · " in await cmd.handle("squad list")
    assert "resumed" in await cmd.handle("squad resume web")
    assert "isn't paused" in await cmd.handle("squad resume web")
    assert "none" in await cmd.handle("usage")
    cmd.quota = fake_quota
    out = await cmd.handle("usage")
    assert "codex (plus): 5h 65% left" in out and "week 88% left" in out and "claude: unknown" in out
    assert "No squad" in await cmd.handle("usage nope")


async def test_pause_and_delete(env):
    cmd, registry, matrix, state = env
    await cmd.handle("squad open web")
    await cmd.handle("bot add web cap agent=claude")
    await cmd.handle("bot add web dev agent=codex")
    registry.set_session("web", "cap", "sess-1", "h")

    out = await cmd.handle("squad delete web")  # on the page only, confirmed by typing its name
    assert "Squads page" in out and "typing the squad's name" in out and registry.squad("web")
    bots, notes = await cmd.squads.delete_squad("web", confirmed=True)  # what the page's delete does first
    assert bots == ["cap", "dev"]
    assert registry.squad("web") is None and registry.bots("web") == []
    assert {("web", "cap"), ("web", "dev")} <= set(state["sessions"].dropped)
    assert ("remove", ("!room1:x", "!space1:x"), "web") in matrix.calls
    assert (await cmd.handle("squad open web")).startswith("✅")  # the name is free again
    await cmd.handle("bot add web lead agent=claude")
    _, notes = await cmd.squads.delete_squad("web", confirmed=True, keep=True)  # its bots' conversations stay
    assert "lead's conversation is kept" in notes[0] and registry.squad("web") is None


async def test_commands_in_a_squad_room(env):
    cmd, registry, matrix, _ = env
    await cmd.handle("squad open web")
    out = await cmd.handle("!bot add dev agent=codex", squad="web")
    assert out.startswith("✅") and registry.bot("web", "dev").captain
    assert "role: backend" in await cmd.handle("!bot set dev role=backend", squad="web")
    assert "**dev**" in await cmd.handle("!bot list", squad="web")
    assert (await cmd.handle("!squad show", squad="web")).startswith("**web**\n")
    assert (await cmd.handle("!squad show web", squad="web")).startswith("**web**\n")  # naming it is fine too
    assert "paused" in await cmd.handle("!squad pause", squad="web")
    assert "resumed" in await cmd.handle("! squad resume", squad="web")
    assert "Turns, last 24 h" in await cmd.handle("!usage", squad="web")
    assert "Squads page" in await cmd.handle("!squad delete", squad="web")
    await cmd.handle("squad open api")
    assert "Copied" in await cmd.handle("!bot copy dev api", squad="web")
    assert registry.bot("api", "dev")


def test_a_registry_with_columns_squads_no_longer_uses_opens(tmp_path):
    """A registry made by an older version keeps columns this one dropped (a squad's `status`, a bot's
    `kind`): it opens, and its squads and bots read as before."""
    import sqlite3
    path = tmp_path / "older.sqlite"
    Registry(path).close()
    db = sqlite3.connect(path)
    db.executescript("""
        alter table projects add column status text not null default 'open';
        alter table projects add column closed_at text;
        alter table bots add column kind text not null default 'hosted';
        insert into projects (name, room_id, created_at, owner) values ('demo', '!r:x', 't', '@a:x');
        insert into bots (project, name, mxid, agent, created_at) values ('demo', 'dev', '@sq_demo_dev:x', 'codex', 't');
    """)
    db.commit()
    db.close()
    reg = Registry(path)
    assert reg.squad("demo").room_id == "!r:x"
    assert [(b.squad, b.name, b.agent) for b in reg.bots()] == [("demo", "dev", "codex")]
    reg.save_squad(reg.squad("demo"))
    reg.save_bot(reg.bot("demo", "dev"))


def test_registration_yaml():
    config = Config.new("@maya:squads.local")
    yaml = config.registration_yaml()
    assert "regex: '^@sq_.*:squads\\.local$'" in yaml
    assert "sender_localpart: squads" in yaml
    assert "regex: '^#.*:squads\\.local$'" in yaml
    assert config.as_token in yaml and config.hs_token in yaml
    assert "exclusive: false\n      regex: '^@maya" not in yaml  # joining for the user is off by default

    config.join_for = ["@maya:squads.local"]  # Squads may act as them, not exclusively
    import yaml as pyyaml
    users = pyyaml.safe_load(config.registration_yaml())["namespaces"]["users"]
    assert users == [{"exclusive": True, "regex": "^@sq_.*:squads\\.local$"},
                     {"exclusive": False, "regex": "^@maya:squads\\.local$"}]


def test_config_round_trip(tmp_path):
    path = tmp_path / "core.toml"
    config = Config.new("@maya:squads.local", listen_port=9000)
    config.save(path)
    assert Config.load(path) == config
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert "join_for" not in path.read_text()  # off unless set
    config.join_for = ["@maya:squads.local"]
    config.save(path)
    assert Config.load(path).join_for == ["@maya:squads.local"]


def test_option_words_arent_names():
    from squads_core.errors import UserError
    from squads_core.service import check_name
    for word in ("keep", "captain", "confirm"):
        with pytest.raises(UserError, match="word commands use"):
            check_name(word, "bot")
    check_name("keeper", "bot")


async def test_plan_limit_setting(env):
    """Once a plan's usage limit resets, a squad's bots wait for the user, or carry on by themselves."""
    cmd, registry, *_ = env
    await cmd.handle("squad open web")
    assert "on_limit=wait" in await cmd.handle("squad show web")
    assert "on_limit=continue" in await cmd.handle("squad set web on_limit=continue")
    assert registry.squad("web").limits["on_limit"] == "continue"
    assert "`on_limit` is `wait`" in await cmd.handle("squad set web on_limit=maybe")
    assert "on_limit=wait" in await cmd.handle("!squad set on_limit=wait", squad="web")
    assert "on_limit" not in registry.squad("web").limits


async def test_compact_context_and_cost(env):
    """The CLI's /compact, /context and /cost, as `!` commands in a squad's room."""
    cmd, registry, matrix, state = env
    await cmd.handle("squad open web")
    await cmd.handle("bot add web cap agent=claude")
    await cmd.handle("bot add web dev agent=codex")
    assert "no conversation yet" in await cmd.handle("!compact cap", squad="web")
    registry.set_session("web", "cap", "sess-1", "claude/x")
    registry.set_session("web", "dev", "sess-2", "codex/x")
    assert "Compacting **cap**" in await cmd.handle('!compact @cap keep="the API plan"', squad="web")
    assert state["sessions"].compacted == [("web", "cap", "the API plan")]
    assert "Codex doesn't take `keep" in await cmd.handle('compact web dev keep="x"')
    assert "Compacting **dev**" in await cmd.handle("compact web dev")
    shown = await cmd.handle("!context", squad="web")
    assert "**cap** · opus: ▓▓▓▓▓▓▓▓▓░ 90% (90k of 100k tokens) · `!compact` frees room" in shown
    assert "**dev** · codex: not known yet" in shown
    assert "**cap**" in await cmd.handle("context web cap") and "dev" not in await cmd.handle("context web cap")
    assert "**Turns, last 24 h:** none." in await cmd.handle("!cost", squad="web")  # as `usage`


def test_token_counts():
    from squads_core.governor import tokens
    assert [tokens(n) for n in (999, 12_345, 999_499, 999_700, 1_250_000)] == ["999", "12k", "999k", "1M", "1.2M"]


async def test_names_in_any_case(env):
    """Names are shown as typed and work in any case; everything internal goes by the lowercase one."""
    cmd, registry, matrix, state = env
    assert (await cmd.handle("squad open WebApp")).startswith("✅")
    squad = registry.squad("webapp")
    assert (squad.name, squad.label, squad.shown) == ("webapp", "WebApp", "WebApp")
    assert ("rooms", "webapp", "WebApp") in matrix.calls  # addressed #webapp, shown as WebApp
    assert "already" in await cmd.handle("squad open WEBAPP")
    assert "**WebApp**" in await cmd.handle("squad list")
    assert "**WebApp**" in await cmd.handle("squad show webapp")

    assert (await cmd.handle("bot add webapp Dev agent=claude")).startswith("✅")
    bot = registry.bot("WEBAPP", "DEV")
    assert (bot.name, bot.label, bot.mxid) == ("dev", "Dev", "@sq_webapp_dev:squads.local")
    assert ("user", bot.mxid, "Dev") in matrix.calls
    assert "already has a bot" in await cmd.handle("bot add WebApp dev agent=codex")
    assert "**Dev**" in await cmd.handle("bot show WebApp DEV")
    assert "nothing running" in await cmd.handle("bot stop webapp DEV")
    assert state["sessions"].stopped[-1] == ("webapp", "dev")

    # only the case may change; that renames what Element shows, not the accounts or rooms
    assert "Only the case" in await cmd.handle("bot set webapp dev name=ops")
    assert (await cmd.handle("bot set webapp dev name=DEV")).startswith("✅")
    assert registry.bot("webapp", "dev").shown == "DEV" and ("user", bot.mxid, "DEV") in matrix.calls
    assert (await cmd.handle("bot set webapp dev name=dev")).startswith("✅")
    assert registry.bot("webapp", "dev").label is None  # written as its name again
    assert (await cmd.handle("squad set webapp name=WEBAPP")).startswith("✅")
    assert registry.squad("webapp").shown == "WEBAPP"
    assert ("room_name", "!space1:x", "WEBAPP") in matrix.calls and ("room_name", "!room1:x", "WEBAPP · squad") in matrix.calls
    assert "Only the case" in await cmd.handle("squad set webapp name=web")
    assert "letters, digits and dashes" in await cmd.handle("squad open Web_App")


def test_mentions_in_any_case():
    from squads_core.messages import addressed, link_mentions
    assert addressed("@Dev, @QA: look at @Ops") == (["dev", "qa"], ["dev", "qa", "ops"])
    html = link_mentions("<p>thanks @Dev and @dev</p>", {"dev": "@sq_web_dev:x"})
    assert html.count('href="https://matrix.to/#/@sq_web_dev:x"') == 2 and ">Dev</a>" in html


# a squad's own name, in another case, in its room

async def test_the_squads_own_name_in_any_case_in_its_room(env):
    cmd, reg, *_ = env
    await cmd.handle("squad open Web")
    assert (await cmd.handle("!squad set Web about=x", squad="web")).startswith("✅")
    assert reg.squad("web").about == "x"
    assert "**Web**" in await cmd.handle("!squad show WEB", squad="web")
    assert (await cmd.handle("!squad set about=y", squad="web")).startswith("✅")  # without it, as before


# bot add's partial failures

class Adopting(FakeSessions):
    adopted: list

    async def adopt(self, squad, bot, session, workspace):
        self.adopted = getattr(self, "adopted", []) + [session]
        return {"id": session, "shared": True}


async def test_bot_add_refuses_before_taking_a_conversation_over(env):
    cmd, reg, matrix, state = env
    cmd.squads.sessions = sessions = Adopting(cmd.squads.config)
    await cmd.handle("squad open web")
    out = await cmd.handle("bot add web ed session=cursor:abc captain workspace=/tmp")
    assert "can't use the crew tools" in out
    assert not getattr(sessions, "adopted", []) and reg.keys(JOINED) == [] and not reg.bot("web", "ed")

    async def no_user(mxid, displayname):
        raise RuntimeError("Matrix is down")
    matrix.ensure_bot_user = no_user
    with pytest.raises(RuntimeError):
        await cmd.squads.add_bot("web", "dev", {"session": "claude:abc"})
    assert not getattr(sessions, "adopted", []) and reg.keys(JOINED) == []

    del matrix.ensure_bot_user
    out = await cmd.handle("bot add web dev session=claude:abc")
    assert out.startswith("✅") and sessions.adopted == ["claude:abc"]
    assert reg.keys(JOINED) == [(JOINED + "web/dev", "claude:abc")]


async def test_a_matrix_error_after_the_bot_is_saved_is_a_warning(env):
    cmd, reg, matrix, state = env
    await cmd.handle("squad open web")

    async def no_join(mxid, room_id):
        raise RuntimeError("Matrix is down")
    matrix.join = no_join
    out = await cmd.handle("bot add web cap agent=claude")
    assert out.startswith("✅") and "couldn't join its room yet" in out and reg.bot("web", "cap")
