"""Several Tokenias: the config's [tokenias], where a squad's folders go, and who may use which."""

from pathlib import Path

import pytest

from squads_core.config import Config
from squads_core.gateways import Gateways
from squads_core.limits import plan_label
from squads_core.registry import Account, Registry

from fakes import QuotaClient, one_tokenia
from helpers import config_with


def test_one_tokenia_as_before(tmp_path):
    c = config_with(tmp_path)
    assert list(c.tokenia_specs()) == ["main"] and c.tokenia_spec(None).url == c.tokenia_url
    assert c.tokenia_spec(None).primary and c.tokenia_spec("main") is not None and c.tokenia_spec("work") is None
    assert c.squad_files("web") == c.files_root / "web"  # the usual places
    assert c.workspaces_for(None) == c.data_path / "workspaces"


def test_the_tokenias_table_is_checked(tmp_path):
    main = {"url": "http://127.0.0.1:65535"}
    with pytest.raises(ValueError, match="exactly one needs `primary"):
        config_with(tmp_path, main=main, work={"url": "http://127.0.0.1:65534"})
    with pytest.raises(ValueError, match="`url` is needed"):
        config_with(tmp_path, main={"primary": True})
    with pytest.raises(ValueError, match="unknown keys"):
        config_with(tmp_path, main={**main, "token": "x"})
    with pytest.raises(ValueError, match="lowercase"):
        config_with(tmp_path, Main=main)
    one = config_with(tmp_path, solo=main)  # just one: it's the primary
    assert one.primary_tokenia == "solo" and one.tokenia_spec(None).name == "solo"


def test_a_root_keeps_a_squads_folders(tmp_path):
    root = tmp_path / "shared"
    c = config_with(tmp_path, main={"url": "http://a", "primary": True},
               work={"url": "http://b", "key": "k", "root": str(root)})
    work = c.tokenia_spec("work")
    assert list(c.tokenia_specs()) == ["main", "work"] and work.key == "k" and work.root == root.resolve()
    assert c.squad_files("web", "work") == root.resolve() / "squads" / "files" / "web"
    assert (c.squad_files("web", "work") / ".squads-files").is_file()
    assert c.workspaces_for("work") == root.resolve() / "squads" / "workspaces"
    assert work.keeps(root / "proj") and not work.keeps(tmp_path / "elsewhere")
    assert not work.keeps(root / ".." / "elsewhere")  # resolved first
    # usual places already under the root stay where they are
    inside = Config("as", "hs", "@maya:squads.local", data_dir=str(root / "data"),
                    tokenias={"work": {"url": "http://b", "root": str(root)}})
    assert inside.workspaces_for("work") == root / "data" / "workspaces"


def test_the_config_keeps_its_tokenias(tmp_path):
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b", "root": "/srv/w"})
    path = tmp_path / "core.toml"
    c.save(path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert Config.load(path).tokenia_specs() == c.tokenia_specs()


async def test_who_may_use_which(tmp_path):
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b"})
    reg = Registry(tmp_path / "r.sqlite")
    gateways = Gateways(c, clients={"main": QuotaClient(), "work": QuotaClient()})
    assert gateways.primary.name == "main" and gateways.get(None).name == "main" and gateways.get("gone") is None
    assert gateways.allowed(reg, "@maya:squads.local") == ["main", "work"]  # the admin: all
    assert gateways.allowed(reg, "@eve:squads.local") == ["main"]  # no account row: the primary only
    reg.save_account(Account("@eve:squads.local", tokenias=["work"]))
    assert reg.account("@eve:squads.local").tokenias == ["work"]
    assert gateways.allowed(reg, "@eve:squads.local") == ["work"]
    reg.save_account(Account("@bob:squads.local", tokenias=["work", "gone"]))
    assert gateways.allowed(reg, "@bob:squads.local") == ["work"]  # one no longer in the config is left out

    class Squad:
        owner, tokenia = "@eve:squads.local", None
    assert not gateways.may_use(reg, Squad())  # eve may use work only
    Squad.tokenia = "work"
    assert gateways.may_use(reg, Squad())
    Squad.tokenia = "gone"
    assert gateways.of(Squad()) is None and not gateways.may_use(reg, Squad())


async def test_plans_are_per_tokenia(tmp_path):
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b"})
    gateways = Gateways(c, clients={"main": QuotaClient([{"vendor": "claude"}]), "work": QuotaClient(fails=True)})
    assert gateways.get("main").plan("claude") == "claude" and gateways.get("work").plan("claude") == "work/claude"
    assert plan_label("claude") == "Claude" and plan_label("work/claude") == "Claude on work"
    found = await gateways.quota()
    assert found[0] == {"vendor": "claude", "tokenia": "main", "tokenias": ["main"]}
    assert found[1]["tokenia"] == "work" and "down" in found[1]["error"]  # one down doesn't hide the other
    assert [q["tokenia"] for q in await gateways.quota(["work"])] == ["work"]
    single = one_tokenia(config_with(tmp_path), QuotaClient([{"vendor": "claude"}]))
    assert await single.quota() == [{"vendor": "claude"}]  # one Tokenia: as before
    await gateways.close()
    assert all(g.client.closed for g in gateways)


def test_skill_files_reach_a_rooted_tokenia(tmp_path):
    root = tmp_path / "shared"
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b", "root": str(root)})
    gateways = Gateways(c, clients={"main": QuotaClient(), "work": QuotaClient()})
    own = gateways.primary.skill("squads")
    assert own.name == "SKILL.md" and own.parent.name == "squads" and own.is_file()  # the repo's own
    copy = gateways.get("work").skill("crew")
    assert copy == root.resolve() / "squads" / "skills" / "crew" / "SKILL.md"
    assert copy.read_text() == (Path(own).parent.parent / "crew" / "SKILL.md").read_text()
    copy.write_text("old")
    assert gateways.get("work").skill("crew").read_text() != "old"  # kept up to date


def test_a_rooted_tokenias_files_are_open_to_its_user(tmp_path):
    """On a Tokenia with a root (another Linux user's), the squad's files folder isn't private to
    Squads: a 0700 folder would set the root's ACL mask to none. One made private before is opened up."""
    root = tmp_path / "shared"
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b", "root": str(root)})
    assert c.file_modes("work") == (0o770, 0o660) and c.file_modes(None) == (0o700, 0o600)
    old = root / "squads" / "files" / "ops"
    old.mkdir(parents=True, mode=0o700)
    old.parent.chmod(0o700)
    path = c.squad_files("ops", "work")
    assert path == old and path.stat().st_mode & 0o777 == 0o770 and path.parent.stat().st_mode & 0o777 == 0o770
    usual = c.squad_files("web")  # the primary's: private, as before
    assert usual.stat().st_mode & 0o777 == 0o700


async def test_a_tokenia_with_a_key_gets_it_on_every_call():
    """Tokenia lets only its own Linux account in without a key: Squads calling one run by another
    account (another account's) sends the key from `[tokenias.<name>] key`, and a missing one fails clearly."""
    from aiohttp import web

    from squads_core.errors import TokeniaError
    from squads_core.tokenia import TokeniaClient

    async def models(request):
        if request.headers.get("Authorization") != "Bearer sk-lab":
            return web.json_response({"error": {"message": "an API key is required", "code": "invalid_api_key"}},
                                     status=401)
        return web.json_response({"data": [{"id": "claude", "type": "agent", "vendor": "claude"}]})
    app = web.Application()
    app.router.add_get("/v1/models", models)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    try:
        keyed, bare = TokeniaClient(url, key="sk-lab", name="lab"), TokeniaClient(url, name="lab")
        assert [m["id"] for m in await keyed.models()] == ["claude"]
        with pytest.raises(TokeniaError) as refused:
            await bare.models()
        assert refused.value.status == 401 and "API key" in str(refused.value)
        await keyed.close()
        await bare.close()
    finally:
        await runner.cleanup()


def test_another_primary_leaves_squads_with_their_conversations(tmp_path):
    """Squads that never named a Tokenia, and session deletes that name none, are on the primary. Making
    another one primary pins them to the one they were on, if it's still in the config."""
    from squads_core.gateways import pin_primary
    from squads_core.registry import Squad
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id="!r:x", space_id="!s:x"))
    reg.save_squad(Squad(name="ops", room_id="!r2:x", space_id="!s2:x", tokenia="work"))
    first = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b"})
    assert pin_primary(first, reg) is None and reg.get("primary") == "main"  # first start: noted
    reg.set("erase:sess-a", "web/dev")
    reg.set("erase:sess-b", "ops/dev@work")
    assert pin_primary(first, reg) is None and reg.squad("web").tokenia is None  # unchanged

    swapped = config_with(tmp_path, main={"url": "http://a"}, work={"url": "http://b", "primary": True})
    assert pin_primary(swapped, reg) == "main"
    assert reg.squad("web").tokenia == "main" and reg.squad("ops").tokenia == "work"
    assert reg.get("erase:sess-a") == "web/dev@main" and reg.get("erase:sess-b") == "ops/dev@work"
    assert reg.get("primary") == "work"

    renamed = config_with(tmp_path, home={"url": "http://b", "primary": True})  # the old primary is gone
    reg.save_squad(Squad(name="new", room_id="!r3:x", space_id="!s3:x"))
    assert pin_primary(renamed, reg) is None and reg.squad("new").tokenia is None


def test_what_an_agent_can_do_is_each_tokenias_own():
    """Two Tokenias may run different versions of an agent: what one says doesn't overwrite the other.
    Asked without a Tokenia, an agent can do something only if every Tokenia says so."""
    from squads_core import agents
    agents.learn([{"type": "agent", "vendor": "codex", "id": "codex", "input": True}], "main")
    agents.learn([{"type": "agent", "vendor": "codex", "id": "codex", "input": False}], "work")
    assert agents.agent("codex", "main").input and not agents.agent("codex", "work").input
    assert not agents.agent("codex").input
    agents.learn([{"type": "agent", "vendor": "codex", "id": "codex", "input": True}], "main")  # asked again
    assert not agents.agent("codex", "work").input
    assert agents.agent("claude", "elsewhere").input  # never said: the table


def test_which_linux_user_runs_a_tokenia(tmp_path):
    """From the listening sockets (/proc/net/tcp): an account allowed a Tokenia that runs as Squads'
    own user is trusted like the admin, so the page marks it."""
    from squads_core.gateways import runs_as
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    table = tmp_path / "tcp"
    table.write_text(head
                     + "   0: 00000000:FFFF 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 1\n"
                     + "   1: 0100007F:FFFE 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001        0 2\n"
                     + "   2: 0100007F:FFFD 0100007F:FFFF 01 00000000:00000000 00:00000000 00000000  1002        0 3\n")
    assert runs_as("http://127.0.0.1:65535", (table,)) == 1000  # listening on every address
    assert runs_as("http://localhost:65534", (table,)) == 1001
    assert runs_as("http://127.0.0.1:65533", (table,)) is None  # a connection, not a listener
    assert runs_as("http://192.0.2.9:65535", (table,)) is None  # another machine
    assert runs_as("http://tokenia.example:65535", (table,)) is None
    assert runs_as("http://127.0.0.1:65535", (tmp_path / "none",)) is None  # can't be told


def test_a_rooted_tokenias_user_cant_steer_squads_folders(tmp_path):
    """On a Tokenia with a root, that Tokenia's Linux user may write in `<root>/squads/…`. The folders
    above each squad's get the sticky bit, so it can't rename one squad's folder; and a link put in a
    folder's place is refused, not followed: Squads never opens up, marks or writes in its target."""
    import os
    import stat

    from squads_core.gateways import Gateway
    root = tmp_path / "shared"
    root.mkdir()
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, work={"url": "http://b", "root": str(root)})
    files = c.squad_files("ops", "work")
    for folder in (root / "squads", root / "squads" / "files"):
        assert stat.S_IMODE(folder.stat().st_mode) & 0o1770 == 0o1770
    assert stat.S_IMODE(files.stat().st_mode) == 0o770  # its own: no sticky bit, its bots work there
    private = tmp_path / "ssh"
    private.mkdir(mode=0o700)
    (root / "squads" / "files" / "web").symlink_to(private)
    with pytest.raises(OSError):
        c.squad_files("web", "work")
    assert stat.S_IMODE(private.stat().st_mode) == 0o700 and list(private.iterdir()) == []
    # the skill copy for that Tokenia: written in place, a link there replaced rather than followed
    skills = root / "squads" / "skills" / "squads"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").symlink_to(tmp_path / "bashrc")
    (tmp_path / "bashrc").write_text("mine\n")
    gateway = Gateway(c.tokenia_spec("work"), client=QuotaClient())
    copy = gateway.skill()
    assert copy == skills / "SKILL.md" and not copy.is_symlink() and "Squads" in copy.read_text()
    assert (tmp_path / "bashrc").read_text() == "mine\n" and os.stat(root / "squads").st_mode & stat.S_ISVTX
