"""Several Tokenias, as the user meets them: a squad's Tokenia, folders under its root, its
models and tools, who may use which, and the page. The router's side is in test_gateways.py."""

import os

import httpx
import pytest

from squads_core import accounts as accounts_module
from squads_core.accounts import SUSPENDED, Accounts, AdminSession
from squads_core.attention import Attention
from squads_core.commands import Commands
from squads_core.config import FILES_MARK, Config
from squads_core.errors import UserError
from squads_core.gateways import NOT_ALLOWED, Gateways
from squads_core.governor import Governor
from squads_core.page import Page
from squads_core.registry import Registry
from squads_core.router import Router
from squads_core.service import Squads
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import BOB, CATALOG, USER, AccountsMatrix, FakeSessions, FakeTokenia, FakeTuwunel
from helpers import sign_in


class Client(FakeTokenia):
    """One Tokenia: its own models, tool servers and plans."""

    def __init__(self, models, servers=(), vendor="claude"):
        super().__init__()
        self.models, self.servers, self.vendor = models, list(servers), vendor

    async def agent_models(self):
        return self.models

    async def tool_servers(self):
        return {"data": [{"name": n, "builtin": True, "exclusive": n in getattr(self, "exclusive", ())}
                         for n in self.servers], "defaults": {}}

    async def quota(self):
        return [{"vendor": self.vendor, "windows": [{"name": "5h", "budget_left_pct": 50}]}]


def two(tmp_path) -> Config:
    root = tmp_path / "shared"
    root.mkdir()
    return Config.new(USER, data_dir=str(tmp_path / "data"), tokenias={
        "main": {"url": "http://127.0.0.1:1", "primary": True},
        "work": {"url": "http://127.0.0.1:2", "root": str(root)}})


def clients():
    return {"main": Client(CATALOG, ["search"]), "work": Client({"claude": ["claude-work"]}, ["mail"], "codex")}


@pytest.fixture
def svc(tmp_path):
    config = two(tmp_path)
    reg = Registry(":memory:", admin=USER)
    gateways = Gateways(config, clients=clients())
    matrix = AccountsMatrix(reg)

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=FakeSessions(gateways=gateways),
                    governor=Governor(config, reg, matrix))
    return dict(config=config, reg=reg, squads=squads, commands=Commands(squads), root=config.tokenia_spec("work").root,
                tmp=tmp_path, gateways=gateways)


def bob(reg, tokenias=None):
    from squads_core.registry import Account
    reg.save_account(Account(mxid=BOB, created_at="2026-01-01T00:00:00+00:00", tokenias=tokenias))


async def test_a_squad_picks_its_tokenia(svc):
    commands, reg, root = svc["commands"], svc["reg"], svc["root"]
    assert "✅" in await commands.handle("squad open web tokenia=work")
    assert reg.squad("web").tokenia == "work"
    assert "no Tokenia `nope`. Yours: main, work" in await commands.handle("squad open x tokenia=nope")
    assert "✅" in await commands.handle("squad open api")
    assert reg.squad("api").tokenia is None  # the primary
    listing = await commands.handle("squad list")
    assert "**web** · 0 bots · on work" in listing and "**api** · 0 bots · on main" in listing
    assert "- tokenia: work" in await commands.handle("squad show web")

    # another account may use the primary only, unless the admin allowed it more
    bob(reg)
    assert "isn't one of the Tokenias this account may use (main): ask the admin" in \
        await commands.handle("squad open bobs tokenia=work", account=BOB)
    bob(reg, ["work"])  # not the primary: its squads go on its first
    assert "✅" in await commands.handle("squad open bobs", account=BOB)
    assert reg.squad("bobs").tokenia == "work"

    # it changes only while the squad has no bots
    assert "✅" in await commands.handle("bot add api cap agent=claude")
    reply = await commands.handle("squad set api tokenia=work")
    assert "can't change while it has bots: their conversations live in main. Remove its bots first" in reply
    assert "✅" in await commands.handle("squad set api tokenia=main")  # the one it has: nothing changes
    assert "✅" in await commands.handle("squad set api tokenia=")  # empty: the primary, which it has
    assert reg.squad("api").tokenia is None
    # a squad with bots on another Tokenia: an empty value (the primary) is a change too, refused
    assert "✅" in await commands.handle("squad open ops tokenia=work")
    assert "✅" in await commands.handle("bot add ops cap agent=claude")
    assert "can't change while it has bots" in await commands.handle("squad set ops tokenia=")
    assert "can't change while it has bots" in await commands.handle("squad set ops tokenia=main")
    assert reg.squad("ops").tokenia == "work"
    assert "✅" in await commands.handle("squad set ops tokenia=work about=x")  # the one it has
    await commands.handle("bot remove api cap")
    assert "✅" in await commands.handle("squad set api tokenia=work")
    assert reg.squad("api").tokenia == "work"

    # a workspace outside the new Tokenia's root that Squads won't read in: allowed, with a note
    assert "✅" in await commands.handle(f"squad set api tokenia=main workspace={svc['tmp']}/elsewhere")
    reply = await commands.handle("squad set api tokenia=work")
    assert "✅" in reply and f"Squads won't read in `{svc['tmp']}/elsewhere`: it's outside `{root}`" in reply
    assert "That's fine if Tokenia work can reach it" in reply and reg.squad("api").tokenia == "work"
    (svc["tmp"] / "seen").mkdir()  # outside, and there: the same note, saying nothing about what's there
    assert "won't read" in await commands.handle(f"squad set api workspace={svc['tmp']}/seen")
    reply = await commands.handle(f"squad open far tokenia=work workspace={svc['tmp']}/far")
    assert "✅" in reply and "won't read" in reply and reg.squad("far").tokenia == "work"
    assert "doesn't exist yet" in await commands.handle(f"squad set api workspace={root}/new")  # under it: as before


async def test_one_tokenia_shows_none(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:", admin=USER)

    async def models():
        return CATALOG
    commands = Commands(Squads(config, reg, AccountsMatrix(reg), models, sessions=FakeSessions(config)))
    assert "✅" in await commands.handle("squad open web tokenia=main")
    assert " on " not in await commands.handle("squad list")
    assert "tokenia" not in await commands.handle("squad show web")
    assert "no Tokenia `work`" in await commands.handle("squad open api tokenia=work")


async def test_a_bots_folders_models_and_tools_are_its_tokenias(svc):
    commands, reg, root, tmp = svc["commands"], svc["reg"], svc["root"], svc["tmp"]
    await commands.handle("squad open web tokenia=work")
    await commands.handle("squad open api")
    # folders outside the root: allowed (its Tokenia's user may reach them), noted when Squads won't read in them
    reply = await commands.handle(f"bot add web far agent=claude workspace={tmp}/x scope={root}/a,{tmp}/b")
    assert "✅" in reply and f"Squads won't read in `{tmp}/x`: it's outside `{root}`" in reply and f"`{tmp}/b`" in reply
    assert f"Folder `{root}/a` doesn't exist yet." in reply
    await commands.handle("bot remove web far")
    home = tmp / "lab"  # another Linux user's home: Squads may not even look
    (home / "project").mkdir(parents=True)
    home.chmod(0)
    try:
        reply = await commands.handle(f"bot add web far agent=claude workspace={home}/project")
    finally:
        home.chmod(0o700)
    assert "✅" in reply and f"Squads won't read in `{home}/project`" in reply
    await commands.handle("bot remove web far")
    assert "✅" in await commands.handle(f"bot add web dev agent=claude workspace={root}/w scope={root}/a")
    assert "won't read" in await commands.handle(f"bot set web dev scope={tmp}/b")
    await commands.handle(f"bot set web dev scope={root}/a")
    reply = await commands.handle(f"bot add api dev agent=claude workspace={tmp}/x")  # no root there
    assert "✅" in reply and "won't read" not in reply and "doesn't exist yet" in reply
    # copying a bot into a squad on a root: noted too
    await commands.handle(f"bot set api dev scope={tmp}/b")
    dev = reg.bot("api", "dev")
    dev.model = "claude-work"  # one work offers: a copy there is checked against work's models
    reg.save_bot(dev)
    reply = await commands.handle("bot copy api dev web dev2")
    assert "✅" in reply and "won't read" in reply

    # models: the squad's Tokenia's
    assert reg.bot("web", "dev").model == "claude-work"
    assert "isn't a `claude` model" in await commands.handle("bot add web two agent=claude model=claude-flash")
    assert "✅" in await commands.handle("bot add api two agent=claude model=claude-flash")

    # tool servers: the squad's Tokenia's
    assert "✅" in await commands.handle("bot set web dev tools=mail")
    assert "no tool server `search`" in await commands.handle("bot set web dev tools=search")
    assert "✅" in await commands.handle("bot set api dev tools=search")
    assert "no tool server `mail`" in await commands.handle("bot set api dev tools=mail")


async def test_a_deleted_squad_takes_its_folders_under_the_root(svc):
    config, squads, root = svc["config"], svc["squads"], svc["root"]
    await squads.open_squad("web", {"tokenia": "work"})
    files = config.squad_files("web", "work")
    (files / FILES_MARK).touch()
    workspace = config.workspaces_for("work") / "web"
    workspace.mkdir(parents=True)
    assert files.is_relative_to(root) and workspace.is_relative_to(root)
    await squads.delete_squad("web", confirmed=True)
    assert not files.exists() and not workspace.exists()


async def test_deleting_a_squad_never_deletes_through_a_link_under_the_root(svc, tmp_path):
    """That Tokenia's user may write the shared folders above a squad's: a link there, to one of
    Squads' own folders, must not make the delete remove that folder."""
    config, squads = svc["config"], svc["squads"]
    await squads.open_squad("share", {"tokenia": "work"})
    precious = tmp_path / "squads-own" / "share"
    precious.mkdir(parents=True)
    (precious / "registry.sqlite").write_text("keep me")
    (precious / FILES_MARK).touch()
    workspaces = config.workspaces_for("work")
    workspaces.mkdir(parents=True, exist_ok=True)
    workspaces.rename(workspaces.with_name("moved"))
    workspaces.symlink_to(tmp_path / "squads-own")  # <root>/squads/workspaces → Squads' own folders
    config.squad_files("share", "work")
    files = config.files_root_for("work")
    files.rename(files.with_name("moved-files"))
    files.symlink_to(tmp_path / "squads-own")
    _, notes = await squads.delete_squad("share", confirmed=True)
    assert (precious / "registry.sqlite").read_text() == "keep me"


async def test_a_copy_to_another_tokenia_is_checked_there(svc):
    """`bot copy` into a squad on another Tokenia checks the agent, model and tool servers against that
    Tokenia, as `bot add` there would: a copy it can't run is refused, not left to fail every turn."""
    commands, reg = svc["commands"], svc["reg"]
    await commands.handle("squad open api")
    await commands.handle("squad open web tokenia=work")
    assert "✅" in await commands.handle("bot add api dev agent=codex model=codex-flash")
    reply = await commands.handle("bot copy api dev web")
    assert "**web** is on Tokenia work: Unknown agent `codex`" in reply and reg.bot("web", "dev") is None
    assert "✅" in await commands.handle("bot add api cap agent=claude model=claude-flash")
    assert "isn't a `claude` model" in await commands.handle("bot copy api cap web") and reg.bot("web", "cap") is None
    assert "✅" in await commands.handle("bot set api cap tools=search")
    cap = reg.bot("api", "cap")
    cap.model = "claude-work"  # a model work has, so the copy gets as far as its tool servers
    reg.save_bot(cap)
    assert "no tool server `search`" in await commands.handle("bot copy api cap web")  # work has `mail` only
    assert "✅" in await commands.handle("bot set api cap tools=default")
    assert "✅" in await commands.handle("bot copy api cap web") and reg.bot("web", "cap").model == "claude-work"
    assert "✅" in await commands.handle("bot copy api dev api dev2")  # the same Tokenia: as before
    # an exclusive server (one identity) stays with the bot that has it
    main = svc["gateways"].get("main")
    main.client.servers.append("mail-me")
    main.client.exclusive = {"mail-me"}
    await main.toolbox.refresh()
    assert "✅" in await commands.handle("bot set api dev tools=mail-me")
    reply = await commands.handle("bot copy api dev api dev3")
    assert "`mail-me` stays with @dev" in reply and reg.bot("api", "dev3").tools == []


async def test_a_squad_whose_tokenia_is_gone(svc):
    squads, reg = svc["squads"], svc["reg"]
    await squads.open_squad("web", {"tokenia": "work"})
    web = reg.squad("web")
    web.tokenia, web.paused = "old", NOT_ALLOWED
    reg.save_squad(web)
    with pytest.raises(UserError, match=r"Its Tokenia \(old\) isn't in Squads' config any more"):
        await squads.resume_squad("web")
    with pytest.raises(UserError, match="can't have new bots now"):
        await squads.add_bot("web", "dev", {"agent": "claude"})


# accounts, Needs you and the page: with the router


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "fail_delay", 0)
    monkeypatch.setattr(T, "admin_fail_delay", 0)
    accounts_module._admin_fails.clear()
    tuwunel = FakeTuwunel()
    monkeypatch.setattr(accounts_module, "login", tuwunel.login)
    monkeypatch.setattr(accounts_module, "logout", tuwunel.logout)
    monkeypatch.setattr(AdminSession, "command", lambda session, text: tuwunel.command(session, text))
    monkeypatch.setattr(AdminSession, "lock", lambda session, mxid, locked: tuwunel.lock(session, mxid, locked))
    config = two(tmp_path)
    reg = Registry(":memory:", admin=USER)
    matrix = AccountsMatrix(reg)
    gateways = Gateways(config, clients=clients())
    router = Router(config, reg, matrix, gateways)
    router.ready.set()

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=router, governor=router.governor)
    tools = SquadTools(config, reg, matrix, router)
    accounts = Accounts(config, reg, matrix, squads, router.governor)
    attention = Attention(config, reg, matrix, router, tools)
    page = Page(config, reg, squads, tools, router, quota=gateways.primary.client.quota, accounts=accounts,
                attention=attention)

    async def matrix_login(user, password):
        return tuwunel.passwords.get(user) == password and user not in tuwunel.locked
    page.matrix_login = matrix_login
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=page.app()), base_url="http://test")
    yield dict(client=client, reg=reg, squads=squads, accounts=accounts, attention=attention, root=config.tokenia_spec("work").root,
               commands=Commands(squads, quota=gateways.primary.client.quota))
    await client.aclose()
    await accounts.close()


async def test_the_admin_sets_an_accounts_tokenias(env):
    accounts, squads, reg, attention = env["accounts"], env["squads"], env["reg"], env["attention"]
    with pytest.raises(UserError, match="no Tokenia `nope`"):
        await accounts.create("bob", "bob-password", "admin-pw", ["nope"])
    with pytest.raises(UserError, match="at least one"):
        await accounts.create("bob", "bob-password", "admin-pw", [])
    assert reg.account(BOB) is None
    await accounts.create("bob", "bob-password", "admin-pw", ["main"])
    assert reg.account(BOB).tokenias is None  # the primary only: the default
    with pytest.raises(UserError, match="isn't your password"):
        await accounts.set_tokenias("bob", ["main", "work"], "wrong")
    await accounts.set_tokenias("bob", ["work", "main"], "admin-pw")
    assert reg.account(BOB).tokenias == ["main", "work"]
    with pytest.raises(UserError, match="your own account"):
        await accounts.set_tokenias("maya", ["main"], "admin-pw")

    await squads.open_squad("api", {"tokenia": "work"}, BOB)
    await squads.open_squad("old", {"tokenia": "work"}, BOB)
    await squads.open_squad("docs", {}, BOB)
    await squads.pause_squad("old")

    # taken away: its squads there pause; one paused already stays as it was
    paused, resumed = await accounts.set_tokenias("bob", ["main"], "admin-pw")
    assert paused == ["api"] and not resumed
    assert reg.squad("api").paused == NOT_ALLOWED and reg.squad("old").paused == "paused by you"
    assert reg.squad("docs").paused is None
    for name in ("api", "old"):  # neither resumes while its Tokenia isn't allowed
        with pytest.raises(UserError, match=r"Its Tokenia \(work\) isn't allowed for this account: ask the admin"):
            await squads.resume_squad(name)
    with pytest.raises(UserError, match="can't have new bots"):
        await squads.add_bot("api", "dev", {"agent": "claude"})

    # Needs you says why, with no Resume
    item = next(i for i in attention.items(BOB) if i.key == "paused:api")
    assert "isn't allowed for this account: ask the admin" in item.text and item.actions == ()
    with pytest.raises(UserError, match=r"Its Tokenia \(work\) isn't allowed"):
        await attention.act(BOB, "paused:api", "resume")

    # allowed again: those it paused resume, the others stay paused
    paused, resumed = await accounts.set_tokenias("bob", ["main", "work"], "admin-pw")
    assert not paused and resumed == ["api"]
    assert reg.squad("api").paused is None and reg.squad("old").paused == "paused by you"
    assert "resume" in next(i for i in attention.items(BOB) if i.key == "paused:old").actions


async def test_suspended_and_taken_away(env):
    accounts, squads, reg = env["accounts"], env["squads"], env["reg"]
    await accounts.create("bob", "bob-password", "admin-pw", ["main", "work"])
    await squads.open_squad("api", {"tokenia": "work"}, BOB)
    await accounts.suspend("bob", "admin-pw")
    assert reg.squad("api").paused == SUSPENDED
    await accounts.set_tokenias("bob", ["main"], "admin-pw")
    assert reg.squad("api").paused == SUSPENDED  # paused already
    assert await accounts.unsuspend("bob", "admin-pw") == []
    assert reg.squad("api").paused == NOT_ALLOWED  # it goes on once the admin allows it again
    await accounts.suspend("bob", "admin-pw")
    assert await accounts.set_tokenias("bob", ["main", "work"], "admin-pw") == ([], [])
    assert reg.squad("api").paused == SUSPENDED  # it goes on with the account
    assert await accounts.unsuspend("bob", "admin-pw") == ["api"]
    assert reg.squad("api").paused is None


async def test_plans_per_tokenia(env):
    accounts, commands = env["accounts"], env["commands"]
    await accounts.create("bob", "bob-password", "admin-pw")
    mine = await commands.handle("usage")
    assert "claude on main" in mine and "codex on work" in mine
    theirs = await commands.handle("usage", account=BOB)
    assert "claude on main" in theirs and "work" not in theirs
    res = await env["client"].get("/squads/v/status/live", headers=await sign_in(env["client"], "bob", "bob-password"))
    assert "on main" in res.text and "on work" not in res.text


async def test_the_page(env, monkeypatch):
    client, reg, squads, root = env["client"], env["reg"], env["squads"], env["root"]
    h = await sign_in(client, "maya", "admin-pw")
    # the new-squad form offers the Tokenias
    res = await client.get("/squads/v/squads", headers=h)
    assert '<select name="tokenia">' in res.text and '<option value="main" selected>' in res.text
    await client.post("/squads/v/squads", headers=h, data={"name": "web", "tokenia": "work",
                                                           "workspace": str(root / "web")})
    assert reg.squad("web").tokenia == "work"
    assert "🔶work" in (await client.get("/squads/v/squads", headers=h)).text  # its mark

    # the settings: a select, locked while it has bots
    page = (await client.get("/squads/v/squad/web", headers=h)).text
    assert '<select name="tokenia">' in page and '<option value="work" selected>' in page
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude-work", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    assert reg.bot("web", "cap").model == "claude-work"
    form = (await client.get("/squads/v/squad/web/bot/cap", headers=h)).text
    assert "claude/claude-work" in form and "claude/claude-flash" not in form  # its Tokenia's models
    page = (await client.get("/squads/v/squad/web", headers=h)).text
    assert '<select name="tokenia" disabled>' in page and "their conversations live in work" in page
    res = await client.post("/squads/v/squad/web/settings", headers=h, data={"about": "x", "workspace": str(root / "web")})
    assert "Settings saved" in res.text and reg.squad("web").tokenia == "work"
    res = await client.post("/squads/v/squad/web/settings", headers=h, data={"about": "x", "tokenia": "main"})
    assert "can&#39;t change while it has bots" in res.text

    # the Accounts tab: ticks when creating and changing an account; a Tokenia running as the admin's
    # Linux user is marked, since an account allowed it can read the admin's files
    monkeypatch.setattr("squads_core.page.runs_as", lambda url: os.getuid() if url.endswith(":1") else 4242)
    tab = (await client.get("/squads/v/accounts", headers=h)).text
    assert 'name="tokenia:main" checked> main <span class="badge warn"' in tab and "can read your files" in tab
    assert 'name="tokenia:work"> work</label>' in tab
    monkeypatch.setattr("squads_core.page.runs_as", lambda url: 0 if url.endswith(":2") else 4242)  # root: marked too
    tab = (await client.get("/squads/v/accounts", headers=h)).text
    assert 'name="tokenia:work"> work <span class="badge warn"' in tab
    monkeypatch.setattr("squads_core.page.runs_as", lambda url: os.getuid() if url.endswith(":1") else 4242)
    res = await client.post("/squads/v/accounts", headers=h, data={
        "name": "bob", "password": "bob-password", "admin_password": "admin-pw", "tokenias_shown": "1",
        "tokenia:main": "on", "tokenia:work": "on"})
    assert "Account bob created" in res.text and reg.account(BOB).tokenias == ["main", "work"]
    assert 'name="tokenia:work" checked' in res.text
    await squads.open_squad("api", {"tokenia": "work"}, BOB)
    res = await client.post("/squads/v/account/bob/tokenias", headers=h, data={
        "tokenias_shown": "1", "tokenia:main": "on", "admin_password": "admin-pw"})
    assert "bob&#39;s Tokenias saved. Paused: api." in res.text and reg.account(BOB).tokenias is None
    res = await client.post("/squads/v/account/bob/tokenias", headers=h, data={
        "tokenias_shown": "1", "admin_password": "admin-pw"})
    assert "at least one" in res.text

    # bob: the squad paused, with no Resume, and the page refuses one
    b = await sign_in(client, "bob", "bob-password")
    page = (await client.get("/squads/v/squad/api", headers=b)).text
    assert "isn&#39;t allowed for this account: ask the admin" in page and "/resume" not in page
    res = await client.post("/squads/v/squad/api/resume", headers=b)
    assert "isn&#39;t allowed for this account" in res.text and reg.squad("api").paused == NOT_ALLOWED
    res = await client.post("/squads/v/needs/resume", headers=b, data={"key": "paused:api"})
    assert "isn&#39;t allowed for this account" in res.text and reg.squad("api").paused == NOT_ALLOWED
    # its new-squad form offers only what it may use; its squad's own stays shown
    assert '<option value="work"' not in (await client.get("/squads/v/squads", headers=b)).text
    assert '<option value="work" selected>' in page


async def test_element_names_carry_the_mark(svc):
    """In Element, a squad on another Tokenia's space, room, direct chats and bots end with 🔶<tokenia>."""
    commands, reg, squads = svc["commands"], svc["reg"], svc["squads"]
    matrix = squads.matrix
    await commands.handle(f"squad open Ops tokenia=work workspace={svc['root']}/ops")
    ops = reg.squad("ops")
    names = {c[1]: c[2] for c in matrix.calls if c[0] == "room_name"}
    assert names == {ops.space_id: "Ops 🔶work", ops.room_id: "Ops · squad 🔶work"} and reg.get("marked:ops") == " 🔶work"
    await commands.handle("bot add ops Cap agent=claude")
    await commands.handle("bot add ops dev agent=claude")
    assert matrix.display["@sq_ops_cap:squads.local"] == "Cap 🔶work"
    assert ("chat", "@sq_ops_dev:squads.local", USER, "dev · Ops 🔶work", ops.space_id) in matrix.calls
    await commands.handle("bot set ops cap name=CAP")  # a change of case keeps the mark
    assert matrix.display["@sq_ops_cap:squads.local"] == "CAP 🔶work"

    await commands.handle("squad open web")  # the primary's: no mark, no renames
    before = len(matrix.calls)
    assert await squads.mark_rooms("web") == [] and len(matrix.calls) == before
    await commands.handle("bot add web cap agent=claude")
    assert matrix.display["@sq_web_cap:squads.local"] == "cap"

    # moved to another Tokenia (it has no bots then): the mark follows; at start, a stale one is mended
    await commands.handle("bot remove web cap")
    await commands.handle(f"squad set web tokenia=work workspace={svc['root']}/web")
    web = reg.squad("web")
    assert ("room_name", web.room_id, "web · squad 🔶work") in matrix.calls
    reg.set("marked:ops", "")  # as if the names lost it
    matrix.calls.clear()
    assert await squads.mark_rooms("ops") == []
    assert ("room_name", ops.space_id, "Ops 🔶work") in matrix.calls and matrix.display["@sq_ops_dev:squads.local"] == "dev 🔶work"
    matrix.calls.clear()
    assert await squads.mark_rooms("ops") == [] and matrix.calls == []  # already so: nothing to do


async def test_a_squad_on_another_tokenia_is_marked(env):
    """Wherever the page names a squad on a Tokenia other than the primary, a mark says which."""
    client, squads, root = env["client"], env["squads"], env["root"]
    h = await sign_in(client, "maya", "admin-pw")
    await squads.open_squad("ops", {"tokenia": "work", "workspace": str(root / "ops")}, USER)
    await squads.open_squad("web", {}, USER)
    mark = '<span class="badge elsewhere" title="Its bots run on Tokenia work, not main">🔶work</span>'
    cards = (await client.get("/squads/v/squads", headers=h)).text
    assert cards.count(mark) == 1 and 'class="card elsewhere" href="#/squad/ops"' in cards
    assert 'class="card" href="#/squad/web"' in cards and "🔶main" not in cards
    assert '<option value="ops">ops 🔶work</option>' in cards  # the liaison form's choices
    ops = (await client.get("/squads/v/squad/ops", headers=h)).text
    assert "<h1>ops " + mark + "</h1>" in ops and "This squad runs on Tokenia <strong>work</strong>, not main" in ops
    web = (await client.get("/squads/v/squad/web", headers=h)).text
    assert "elsewhere" not in web.replace("🔶work", "")  # web's own page: no mark, no banner
    assert mark in (await client.get("/squads/v/squad/ops/docs", headers=h)).text


async def test_plan_alerts_name_their_tokenia(svc):
    """After a turn, only the squad's Tokenia's plans are checked, and an alert names it."""
    from squads_core.governor import Governor
    reg = svc["reg"]
    told = []

    class Matrix:
        control_room = "!control:x"

        def control_room_of(self, mxid):
            return self.control_room

        async def notice(self, room, text, mention=None):
            told.append(text)
    governor = Governor(svc["config"], reg, Matrix())

    async def quota():
        return [{"vendor": "claude", "tokenia": t, "windows": [{"name": "5h", "budget_left_pct": 0}]}
                for t in ("main", "work")]
    governor.quota = quota
    await governor.check_quota("claude", now=True, tokenia="work")
    assert len(told) == 1 and "**claude on work**'s `5h` window is used up" in told[0]
    assert "claude bots on work will fail" in told[0]
    await governor.check_quota("claude", now=True, tokenia="work")
    assert len(told) == 1  # once per window
    await governor.check_quota("claude", now=True)  # every Tokenia's: main's is new
    assert len(told) == 2 and "**claude on main**" in told[1]
