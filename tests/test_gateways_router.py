"""Several Tokenias at run time: a squad's sessions, turns, limits, deletes and folders are on its own."""

import asyncio
import os
import time
from pathlib import Path

import pytest

from squads_core.config import Config
from squads_core.documents import Documents
from squads_core.errors import TokeniaError, ToolError
from squads_core.gateways import GONE, NOT_ALLOWED, Gateways
from squads_core.registry import Account, Bot, Doc, Registry, Squad
from squads_core.router import Router
from squads_core.router.state import CREW_SKILL, SKILL
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import BOB, ROOM, USER, FakeMatrix, FakeTokenia, WorkTokenia
from helpers import cut, say, settle, wait_for

OPS = "!ops:squads.local"


@pytest.fixture
def two(tmp_path):
    """Squad web on the primary (main), squad ops on `work`, whose root is tmp_path/shared."""
    root = tmp_path / "shared"
    config = Config.new(USER, data_dir=str(tmp_path / "data"),
                        tokenias={"main": {"url": "http://127.0.0.1:1", "primary": True},
                                  "work": {"url": "http://127.0.0.1:2", "root": str(root)}})
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    reg.save_squad(Squad(name="ops", room_id=OPS, space_id="!s2:x", tokenia="work"))
    for squad in ("web", "ops"):
        reg.save_bot(Bot(squad=squad, name="cap", mxid=f"@sq_{squad}_cap:squads.local", agent="claude",
                         model="claude", captain=True))
        reg.save_bot(Bot(squad=squad, name="dev", mxid=f"@sq_{squad}_dev:squads.local", agent="codex",
                         model="codex"))
    main, work = FakeTokenia(), WorkTokenia()
    matrix = FakeMatrix()
    router = Router(config, reg, matrix, Gateways(config, clients={"main": main, "work": work}))
    router.ready.set()
    return router, reg, matrix, main, work, root.resolve()


async def test_a_squads_sessions_and_turns_are_on_its_tokenia(two):
    router, reg, matrix, main, work, root = two
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert [i[0] for i in work.inputs] == ["sess-sq-cap@ops"] and list(work.sessions) == ["sess-sq-cap@ops"]
    assert main.inputs == [] and main.sessions == {}
    assert matrix.sent[-1][2]["body"] == "answer to [maya: plan it]"

    say(router, "web", "cap", "hi", "$w")  # the primary's squad: there, as before
    await settle(router)
    assert [i[0] for i in main.inputs] == ["sess-sq-cap@web"] and len(work.inputs) == 1

    # stopping and deleting go there too, never to the primary
    work.gate = asyncio.Event()
    say(router, "ops", "cap", "more", "$o2")
    await wait_for(lambda: len(work.inputs) == 2)
    await router.drop("ops", "cap")
    assert work.cancelled == ["wresp2"] and work.deleted == ["sess-sq-cap@ops"]
    assert main.cancelled == [] and main.deleted == []
    assert router.gateway_of("ops").name == "work" and router.gateway_of("web").primary
    assert router.gateway_of("nosuch").primary  # an unknown squad: the primary's
    assert router.toolbox_of("ops") is router.gateways.get("work").toolbox
    assert router.toolbox_of("web") is router.gateways.primary.toolbox and router._client("web") is main


async def test_a_squads_folders_and_skills_are_under_its_tokenias_root(two):
    router, reg, matrix, main, work, root = two
    say(router, "ops", "cap", "go")
    say(router, "web", "cap", "go", "$w")
    await settle(router)
    ops = work.sessions["sess-sq-cap@ops"]
    files = root / "squads" / "files" / "ops"
    assert ops["workspace"] == str(root / "squads" / "workspaces" / "ops")
    assert str(files) in ops["scope"] and files.is_dir()
    skills = [root / "squads" / "skills" / "squads" / "SKILL.md", root / "squads" / "skills" / "crew" / "SKILL.md"]
    assert ops["instruction_files"] == [str(p) for p in skills]
    assert skills[0].read_text() == SKILL.read_text() and skills[1].read_text() == CREW_SKILL.read_text()
    web = main.sessions["sess-sq-cap@web"]  # the primary has no root: the usual places
    assert web["instruction_files"] == [str(SKILL), str(CREW_SKILL)]
    assert web["workspace"] == str(router.config.data_path / "workspaces" / "web")
    assert router.files_of("ops") == files and router.files_of("web") == router.config.squad_files("web")

    # the skill files are in the digest: one that changes place reaches the session
    digest = reg.bot("ops", "cap").session_hash
    gateway = router.gateways.get("work")
    gateway.skill = lambda kind="squads": root / "elsewhere" / kind / "SKILL.md"
    say(router, "ops", "cap", "again", "$o2")
    await settle(router)
    assert reg.bot("ops", "cap").session_hash != digest
    assert work.sessions["sess-sq-cap@ops"]["instruction_files"][0] == str(root / "elsewhere" / "squads" / "SKILL.md")

    # a bot posts files from there, and documents are kept there
    tools = SquadTools(router.config, reg, matrix, router)
    (files / "chart.png").write_bytes(b"PNG")
    assert (await tools.post_file(reg.bot("ops", "dev"), str(files / "chart.png"))).startswith("Posted chart.png")
    doc = Doc(1, "ops", "cap", "Plan", 1, "open", None, None, None, "", "")
    top, names, _ = Documents(router.config, reg, matrix, router).copy_place(doc)  # the bots' copy: on the root
    assert top == root.resolve() and top.joinpath(*names) == (files / "docs" / "1").resolve()


async def test_a_limit_on_another_tokenia_holds_only_its_squads(two):
    router, reg, matrix, main, work, root = two
    work.results = [cut("usage_limited", vendor="claude", window="5h", resets_at=time.time() + 3600)]
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert reg.get("limit:work/claude") and reg.get("limit:claude") is None
    assert reg.get("held:ops/cap") == "work/claude"
    assert any("Claude on work's 5-hour usage limit is reached" in n and "in every squad on work" in n
               for n in matrix.notices)

    say(router, "web", "cap", "hi", "$w")  # Claude on the primary: its own plan, goes on
    say(router, "ops", "cap", "and now?", "$o2")  # on work: waits
    await settle(router)
    assert [i[0] for i in main.inputs] == ["sess-sq-cap@web"] and len(work.inputs) == 1
    assert "Claude on work" in router.workers[("ops", "cap")].waiting
    with pytest.raises(ToolError, match="Claude on work's 5-hour usage limit"):
        await router.ask("ops", "cap", "dev", "done?", 5)


async def test_a_squad_on_a_tokenia_it_may_not_use_pauses(two):
    router, reg, matrix, main, work, root = two
    ops = reg.squad("ops")
    ops.owner = BOB
    reg.save_squad(ops)
    reg.save_account(Account(mxid=BOB))  # the primary only
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert work.inputs == [] and main.inputs == [] and reg.squad("ops").paused == NOT_ALLOWED
    assert sum(NOT_ALLOWED in n for n in matrix.notices) == 1
    say(router, "ops", "dev", "and you", "$o2")  # paused: no turn, told once
    await settle(router)
    assert work.inputs == [] and sum(NOT_ALLOWED in n for n in matrix.notices) == 1
    with pytest.raises(ToolError, match="paused"):
        await router.ask("ops", "dev", "cap", "done?", 5)

    reg.save_account(Account(mxid=BOB, tokenias=["main", "work"]))  # allowed: it runs there
    await router.governor.resume(reg.squad("ops"))
    say(router, "ops", "cap", "go", "$o3")
    await settle(router)
    assert [i[0] for i in work.inputs] == ["sess-sq-cap@ops"] and main.inputs == []


async def test_a_squad_on_a_tokenia_gone_from_the_config_pauses(two):
    router, reg, matrix, main, work, root = two
    ops = reg.squad("ops")
    ops.tokenia = "gone"
    reg.save_squad(ops)
    assert router.gateway_of("ops") is None and router.plan_of("ops", "claude") == "gone/claude"
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert work.inputs == [] and main.inputs == [] and reg.squad("ops").paused == GONE
    assert any("puts it back in the config and restarts Squads" in n for n in matrix.notices)
    assert not any("allows its Tokenia for this account" in n for n in matrix.notices)
    # back in the config (a restart): it goes on by itself
    ops = reg.squad("ops")
    ops.tokenia = "work"
    reg.save_squad(ops)
    reg.save_squad(Squad(name="far", room_id="!far:x", space_id="!s3:x", tokenia="work", owner=BOB,
                             paused=GONE))  # another account's, which may not use work: it waits for the admin
    await router.resume()
    assert reg.squad("ops").paused is None and any("Resumed" in n for n in matrix.notices)
    assert reg.squad("far").paused == NOT_ALLOWED
    say(router, "ops", "cap", "plan it", "$2")
    await settle(router)
    assert [i[0] for i in work.inputs] == ["sess-sq-cap@ops"]


async def test_sessions_to_delete_keep_their_tokenia(two, monkeypatch):
    monkeypatch.setattr(T, "erase_wait", 0)
    router, reg, matrix, main, work, root = two
    reg.set_session("ops", "dev", "codex:abc", "codex/x")
    refuse = True

    async def delete_session(session):
        if refuse:
            raise TokeniaError(502, "codex could not delete it")
        work.deleted.append(session)
    work.delete_session = delete_session
    await router.drop("ops", "dev")
    assert reg.keys("erase:") == [("erase:codex:abc", "ops/dev@work")]
    reg.set("erase:old", "web/qa")  # no @tokenia: the primary's
    reg.set("erase:far", "ops/qa@gone")  # a Tokenia gone from the config: left there
    refuse = False
    assert await router.erase_pending() == 1
    assert work.deleted == ["codex:abc"] and main.deleted == ["old"]
    assert reg.keys("erase:") == [("erase:far", "ops/qa@gone")]


async def test_each_tokenias_session_events_are_watched(two):
    router, reg, matrix, main, work, root = two
    reg.set_session("ops", "cap", "claude:o1", "claude/x")
    reg.set_session("web", "cap", "claude:w1", "claude/x")
    await router.resume()
    try:
        assert len(router._watchers) == 2
        await main.events.put({"type": "session.opened", "session": "claude:o1"})  # not ops's Tokenia
        await work.events.put({"type": "session.opened", "session": "claude:w1"})  # nor web's
        await settle(router)
        assert router.in_terminal == set()
        await work.events.put({"type": "session.opened", "session": "claude:o1"})
        await main.events.put({"type": "session.opened", "session": "claude:w1"})
        await wait_for(lambda: router.in_terminal == {("ops", "cap"), ("web", "cap")})
    finally:
        await router.close()
    assert router._watchers == []


async def test_a_file_squads_cant_see_is_explained(two, tmp_path):
    """A bot whose workspace is its Tokenia's user's own (outside the root): a file there that
    Squads can't read gets a way out, not "there's no file"."""
    router, reg, matrix, main, work, root = two
    dev = reg.bot("ops", "dev")
    dev.workspace = str(tmp_path / "other-users-home" / "project")  # not even visible to Squads
    reg.save_bot(dev)
    tools = SquadTools(router.config, reg, matrix, router)
    with pytest.raises(Exception, match=r"Squads can't read .*report.pdf: it's outside .*Copy it into the squad's files folder"):
        await tools.post_file(dev, "report.pdf")
    (tmp_path / "other-users-home" / "project").mkdir(parents=True)
    (tmp_path / "other-users-home").chmod(0)  # there, but Squads may not look in
    try:
        with pytest.raises(Exception, match=r"Squads can't read .*report.pdf: it's outside"):
            await tools.post_file(dev, "report.pdf")
    finally:
        (tmp_path / "other-users-home").chmod(0o700)
    # one it can see, too: Squads reads as its own user, so never outside the root for those bots
    (tmp_path / "other-users-home" / "project" / "report.pdf").write_bytes(b"%PDF")
    with pytest.raises(Exception, match=r"Squads can't read .*report.pdf: it's outside"):
        await tools.post_file(dev, "report.pdf")


async def test_bots_on_a_tokenia_with_a_root_cant_post_squads_own_files(two, tmp_path):
    """Their Linux user can't read Squads' files, and Squads won't read them for it: not through an
    extra folder the account set, a link under the root, or a FIFO that would hang Squads."""
    router, reg, matrix, main, work, root = two
    secret = tmp_path / "squads-config"
    secret.mkdir()
    (secret / "core.toml").write_text("as_token = 'secret'\n")
    dev = reg.bot("ops", "dev")
    dev.scope = [str(secret)]  # any account may set an extra folder: Squads only warns
    reg.save_bot(dev)
    tools = SquadTools(router.config, reg, matrix, router)
    with pytest.raises(Exception, match="it's outside"):
        await tools.post_file(dev, str(secret / "core.toml"))
    files = router.files_of("ops")
    (files / "core.toml").symlink_to(secret / "core.toml")
    (files / "away").symlink_to(secret)
    for path in (files / "core.toml", files / "away" / "core.toml"):
        with pytest.raises(Exception, match="Can't read .*doesn't follow links"):
            await tools.post_file(dev, str(path))
    os.mkfifo(files / "pipe.txt")
    with pytest.raises(Exception, match="Can't read .*pipe.txt"):
        await tools.post_file(dev, str(files / "pipe.txt"))
    assert not [e for e in matrix.sent if "secret" in str(e)]


async def test_another_accounts_bots_post_only_what_they_could_read(two, monkeypatch):
    """Squads reads as its own Linux user: for another account's squad on a Tokenia that runs as another
    user, only that user's own files, or the squad's files folder; if Squads can't tell the user, only
    the folder. The admin's squads, and a Tokenia that runs as Squads' user, aren't limited."""
    from squads_core import tools as tools_module
    router, reg, matrix, main, work, root = two
    ops = reg.squad("ops")
    ops.owner = BOB
    reg.save_squad(ops)
    dev = reg.bot("ops", "dev")
    workspace = Path(router._workspace(ops, dev))
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("mine, Squads' user's")
    (router.files_of("ops") / "sent.txt").write_text("sent by the user")
    tools = SquadTools(router.config, reg, matrix, router)
    uid = {"now": None}
    monkeypatch.setattr(tools_module, "runs_as", lambda url: uid["now"])
    with pytest.raises(ToolError, match="can't tell which Linux user"):
        await tools.post_file(dev, "notes.txt")
    await tools.post_file(dev, str(router.files_of("ops") / "sent.txt"))
    uid["now"] = os.getuid() + 1  # another user: notes.txt isn't its own
    with pytest.raises(ToolError, match="isn't your Linux user's own file"):
        await tools.post_file(dev, "notes.txt")
    uid["now"] = os.getuid()
    await tools.post_file(dev, "notes.txt")
    ops.owner = None  # the admin's squad
    reg.save_squad(ops)
    uid["now"] = None
    await tools.post_file(dev, "notes.txt")


async def test_an_error_of_tokenias_own_fails_the_turn_at_once(two):
    """Tokenia answering 500 (another account's PermissionError on a folder it couldn't reach) isn't Tokenia
    being down: no half hour of tries, the room hears why."""
    router, reg, matrix, main, work, root = two

    async def refuse(*args, **kwargs):
        raise TokeniaError(500, "internal error (PermissionError)")
    work.create_session = refuse
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert "My turn failed: Tokenia 500: internal error (PermissionError)" in matrix.sent[-1][2]["body"]
    assert router.workers[("ops", "cap")].pending == []


async def test_the_default_workspace_is_open_to_a_rooted_tokenias_user(two):
    """On a Tokenia with a root, the squad's default workspace is group-writable like its files folder,
    even under umask 022 and without ACLs (a shared group), so that Tokenia's user can work in it."""
    import os
    import stat
    router, reg, matrix, main, work, root = two
    old = os.umask(0o022)
    try:
        workspace = router._workspace(reg.squad("ops"), reg.bot("ops", "cap"))
        usual = router._workspace(reg.squad("web"), reg.bot("web", "cap"))  # the primary's: as before
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(workspace).st_mode) == 0o770
    assert stat.S_IMODE(os.stat(usual).st_mode) & 0o070 != 0o070
