"""Accounts: each account sees only its own squads; the admin creates, suspends and deletes them."""

import json

import httpx
import pytest

from squads_core import accounts as accounts_module
from squads_core.accounts import SUSPENDED, Accounts, AdminSession
from squads_core.commands import Commands
from squads_core.config import Config
from squads_core.errors import UserError
from squads_core.page import Page
from squads_core.registry import Account, Registry
from squads_core.router import Router
from squads_core.service import Squads
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import BOB, CATALOG, USER, AccountsMatrix, FakeTokenia, FakeTuwunel, one_tokenia
from helpers import sign_in


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "fail_delay", 0)
    monkeypatch.setattr(T, "admin_fail_delay", 0)
    monkeypatch.setattr(T, "late_reply", 0)
    accounts_module._admin_fails.clear()
    tuwunel = FakeTuwunel()
    monkeypatch.setattr(accounts_module, "login", tuwunel.login)
    monkeypatch.setattr(accounts_module, "logout", tuwunel.logout)
    monkeypatch.setattr(AdminSession, "command", lambda session, text: tuwunel.command(session, text))
    monkeypatch.setattr(AdminSession, "lock", lambda session, mxid, locked: tuwunel.lock(session, mxid, locked))
    monkeypatch.setattr(AdminSession, "uploader", lambda session, mxc: tuwunel.uploader(session, mxc))
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:", admin=USER)
    matrix, tokenia = AccountsMatrix(reg), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=router, governor=router.governor)
    tools = SquadTools(config, reg, matrix, router)
    accounts = Accounts(config, reg, matrix, squads, router.governor)
    page = Page(config, reg, squads, tools, router, quota=tokenia.quota, accounts=accounts)

    async def matrix_login(user, password):
        return tuwunel.passwords.get(user) == password and user not in tuwunel.locked
    page.matrix_login = matrix_login
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=page.app()), base_url="http://test")
    yield dict(client=client, page=page, reg=reg, matrix=matrix, squads=squads, accounts=accounts,
               tuwunel=tuwunel, commands=Commands(squads), router=router)
    await client.aclose()
    await accounts.close()


def test_the_admin_always_has_an_account(tmp_path):
    path = tmp_path / "registry.sqlite"
    Registry(path).close()
    reg = Registry(path, admin=USER)
    assert [a.mxid for a in reg.accounts()] == [USER]
    reg.close()
    assert [a.mxid for a in Registry(path, admin=USER).accounts()] == [USER]  # once


async def test_create_and_isolation(env):
    accounts, commands, reg, matrix = env["accounts"], env["commands"], env["reg"], env["matrix"]
    with pytest.raises(UserError, match="isn't your password"):
        await accounts.create("bob", "bob-password", "wrong")
    assert reg.account(BOB) is None and not env["tuwunel"].commands
    for name in ("Bob!", "sq_x", "squads", "maya"):
        with pytest.raises(UserError):
            await accounts.create(name, "bob-password", "admin-pw")
    with pytest.raises(UserError, match="8 characters"):
        await accounts.create("bob", "short", "admin-pw")

    bob = await accounts.create("bob", "bob-password", "admin-pw")
    assert bob.mxid == BOB and bob.control_room == "!control-bob:x"

    # each account's commands see its own squads only, and squad names stay unique
    await commands.handle("squad open web", account=USER)
    assert "already a squad" in await commands.handle("squad open web", account=BOB)
    assert "✅" in await commands.handle("squad open api", account=BOB)
    assert reg.squad("api").owner == BOB
    assert "api" in await commands.handle("squad list", account=BOB)
    assert "web" not in await commands.handle("squad list", account=BOB)
    assert "No squad called `web`" in await commands.handle("squad pause web", account=BOB)
    assert "No squad called `web`" in await commands.handle("bot add web spy agent=claude", account=BOB)
    assert "No squad called `api`" in await commands.handle("squad delete api confirm")  # the admin's own too
    assert "✅" in await commands.handle("bot add api lead agent=claude", account=BOB)
    assert "lead" not in await commands.handle("bot list")

    # its squad's alerts go to its own control room, mentioning it
    await env["router"].governor.alert("hello", reg.squad("api"))
    assert matrix.to[-1][:2] == ("!control-bob:x", BOB)


async def test_the_page_per_account(env):
    client, accounts, squads = env["client"], env["accounts"], env["squads"]
    await accounts.create("bob", "bob-password", "admin-pw")
    await squads.open_squad("web", {})
    await squads.open_squad("api", {}, BOB)
    other = await client.post("/squads/auth/login", json={"user": "eve", "password": "x"})
    assert other.status_code == 403

    bob = await sign_in(client, "bob", "bob-password")
    res = await client.get("/squads/v/squads", headers=bob)
    assert "api" in res.text and "#/squad/web" not in res.text and "X-Squads-Admin" not in res.headers
    assert res.headers["X-Squads-User"] == "bob"
    assert (await client.get("/squads/v/squad/web", headers=bob)).status_code == 404
    assert (await client.post("/squads/v/squad/web/pause", headers=bob)).status_code == 404
    assert (await client.get("/squads/v/accounts", headers=bob)).status_code == 404
    assert (await client.post("/squads/v/accounts", headers=bob, data={"name": "x"})).status_code == 404
    res = await client.post("/squads/v/squads", headers=bob, data={"name": "docs"})
    assert env["reg"].squad("docs").owner == BOB
    # bob deletes his own things with no password: they're his, and the server clean-up is the admin's
    res = await client.post("/squads/v/squad/docs/messages", headers=bob, data={"keep_messages": "0"})
    assert "Deleted 0 old message(s)" in res.text and "password" not in res.text
    assert (await client.post("/squads/v/account/server/purge", headers=bob,
                              data={"admin_password": "admin-pw"})).status_code == 404

    admin = await sign_in(client, "maya", "admin-pw")
    res = await client.get("/squads/v/accounts", headers=admin)
    assert res.headers["X-Squads-Admin"] == "1" and "bob" in res.text and "api, docs" in res.text
    res = await client.post("/squads/v/accounts", headers=admin,
                            data={"name": "carol", "password": "carol-password", "admin_password": "nope"})
    assert "isn&#39;t your password" in res.text and env["reg"].account("@carol:squads.local") is None
    res = await client.post("/squads/v/accounts", headers=admin,
                            data={"name": "carol", "password": "carol-password", "admin_password": "admin-pw"})
    assert "Account carol created" in res.text
    res = await client.post("/squads/v/account/bob/password", headers=admin,
                            data={"password": "new-password", "admin_password": "admin-pw"})
    assert "password changed" in res.text and env["tuwunel"].passwords[BOB] == "new-password"
    res = await client.post("/squads/v/account/maya/suspend", headers=admin, data={"admin_password": "admin-pw"})
    assert "your own account" in res.text

    # suspended: no sign-in, and its page session stops working
    bob = await sign_in(client, "bob", "new-password")
    res = await client.post("/squads/v/account/bob/suspend", headers=admin, data={"admin_password": "admin-pw"})
    assert "can&#39;t sign in" in res.text and "api, docs" in res.text
    assert (await client.get("/squads/v/squads", headers=bob)).status_code == 401
    refused = await client.post("/squads/auth/login", json={"user": "bob", "password": "new-password"})
    assert refused.status_code == 403
    res = await client.post("/squads/v/account/bob/unsuspend", headers=admin, data={"admin_password": "admin-pw"})
    assert "can sign in again" in res.text and "Resumed: api, docs" in res.text
    assert (await client.get("/squads/v/squads", headers=bob)).status_code == 401  # the old sign-in stays ended
    bob = await sign_in(client, "Bob", "new-password")  # a new one works (capitals and all)
    assert (await client.get("/squads/v/squads", headers=bob)).status_code == 200

    # deleted: everything goes, after typing its name
    res = await client.post("/squads/v/account/bob/delete", headers=admin,
                            data={"confirm": "bo", "admin_password": "admin-pw"})
    assert "Type the account" in res.text and env["reg"].account(BOB)
    res = await client.post("/squads/v/account/bob/delete", headers=admin,
                            data={"confirm": "bob", "admin_password": "admin-pw"})
    assert "bob is deleted, with its squads api, docs" in res.text
    assert env["reg"].account(BOB) is None and env["reg"].squads(BOB) == []
    assert env["reg"].squad("web") and BOB not in env["tuwunel"].passwords
    assert (("!control-bob:x",), BOB) in env["matrix"].removed
    assert (await client.get("/squads/v/squads", headers=bob)).status_code == 401


async def test_unsuspending_resumes_only_what_it_paused(env):
    accounts, squads, reg = env["accounts"], env["squads"], env["reg"]
    await accounts.create("bob", "bob-password", "admin-pw")
    await squads.open_squad("api", {}, BOB)
    await squads.open_squad("docs", {}, BOB)
    await squads.pause_squad("docs")
    assert await accounts.suspend("bob", "admin-pw") == ["api"]
    assert reg.squad("api").paused == SUSPENDED and BOB in env["tuwunel"].locked
    with pytest.raises(UserError, match="suspended already"):
        await accounts.suspend("bob", "admin-pw")
    # its control room no longer takes commands
    assert reg.account(BOB).suspended_at
    assert await accounts.unsuspend("bob", "admin-pw") == ["api"]
    assert reg.squad("api").paused is None and reg.squad("docs").paused == "paused by you"
    assert BOB not in env["tuwunel"].locked


async def test_account_names(env):
    reg = env["reg"]
    reg.save_account(Account(mxid=BOB))
    assert reg.account(BOB).name == "bob" and reg.account(BOB).created_at


async def test_a_password_change_signs_the_account_out(env):
    client, accounts = env["client"], env["accounts"]
    await accounts.create("bob", "bob-password", "admin-pw")
    bob = await sign_in(client, "bob", "bob-password")
    await accounts.reset_password("bob", "other-password", "admin-pw")
    assert (await client.get("/squads/v/squads", headers=bob)).status_code == 401
    # suspended, it can't sign in to prove the new password: the change still goes through
    await accounts.suspend("bob", "admin-pw")
    await accounts.reset_password("bob", "third-password", "admin-pw")
    assert env["tuwunel"].passwords[BOB] == "third-password"


async def test_admin_commands_are_redacted_even_when_the_wait_fails(env, monkeypatch):
    monkeypatch.undo()  # the real command, not the fixture's fake
    monkeypatch.setattr(T, "reply_wait", 5)
    redacted, calls = [], []
    session = AdminSession.__new__(AdminSession)
    session.config = env["page"].config

    async def call(method, path, body=None, base=None):
        calls.append(path)
        if path.startswith("/directory/"):
            return {"room_id": "!admins:x"}
        if "/send/" in path:
            return {"event_id": "$cmd"}
        if "/redact/" in path:
            redacted.append(path.split("/redact/")[1].split("/")[0])
            return {}
        raise RuntimeError("homeserver went away")
    session._call = call
    with pytest.raises(RuntimeError):
        await session.command("!admin users reset-password bob secret-password")
    assert redacted == ["%24cmd"]  # the command, with its password, isn't left in the room


async def test_the_rooms_are_read_only_when_a_file_would_go():
    """Reading every room Squads has is the slow part: only when some file is the squad's. If one can't
    be read, no file goes, and they're asked about again."""
    from types import SimpleNamespace

    from squads_core import cleanup
    calls = []

    class Admin:
        config = SimpleNamespace(server_name="squads.local")

        async def uploader(self, mxc):
            return {"mxc://squads.local/mine": USER}.get(mxc, BOB)

    async def unreadable():
        calls.append("read")
        return None

    def mine(user):
        return user == USER
    assert await cleanup.owned_media(Admin(), {"mxc://squads.local/bobs"}, mine, unreadable) == (set(), set(), [])
    assert calls == []
    delete, retry, warnings = await cleanup.owned_media(Admin(), {"mxc://squads.local/mine"}, mine, unreadable)
    assert (delete, retry, calls) == (set(), {"mxc://squads.local/mine"}, ["read"]) and "no file was deleted" in warnings[0]


async def test_the_uploader_comes_from_tuwunels_admin_api(env, monkeypatch):
    """GET /_synapse/admin/v1/media/<server>/<id>, as the admin: {"media_info": {"user_id": …}}."""
    monkeypatch.undo()
    asked = []

    class Reply:
        def __init__(self, status, data):
            self.status, self.data = status, data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def json(self, content_type=None):
            return self.data

    answers = {"pic": (200, {"media_info": {"media_origin": None, "user_id": BOB, "media_id": "pic"}}),
               "lazy": (200, {"media_info": {"media_origin": None, "user_id": None, "media_id": "lazy"}}),
               "gone": (404, {"errcode": "M_NOT_FOUND", "error": "Unknown media"}),
               "denied": (403, {"errcode": "M_FORBIDDEN", "error": "Only server administrators can use this endpoint"})}

    class Http:
        def get(self, url, headers):
            asked.append((url, headers["Authorization"]))
            return Reply(*answers[url.rsplit("/", 1)[1]])
    session = AdminSession(env["page"].config, "pw", Http())
    session.token = "tok"
    assert await session.uploader("mxc://squads.local/pic") == BOB
    assert asked[0] == ("http://127.0.0.1:8008/_synapse/admin/v1/media/squads.local/pic", "Bearer tok")
    assert await session.uploader("mxc://squads.local/lazy") == ""
    assert await session.uploader("mxc://squads.local/gone") is None
    with pytest.raises(UserError, match="Only server administrators"):
        await session.uploader("mxc://squads.local/denied")


def ev(event_id, body="hi", thread=None, url=None, sender=USER, rel=None):
    content = {"msgtype": "m.text", "body": body}
    if thread:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread}
    if rel:
        content["m.relates_to"] = rel
    if url:
        content |= {"msgtype": "m.image", "url": url}
    return {"type": "m.room.message", "event_id": event_id, "sender": sender, "content": content}


async def test_deleting_a_squad_for_good(env):
    """On the page, by its owner, with no password: its messages are redacted at once and its files
    folder goes; its room, space and files leave Tuwunel's database with the server clean-up, which
    takes the admin password (Squads is no server admin)."""
    client, squads, matrix, tuwunel = env["client"], env["squads"], env["matrix"], env["tuwunel"]
    squad, _ = await squads.open_squad("web", {})
    matrix.timeline = {squad.room_id: [ev("$2", url="mxc://squads.local/pic"), ev("$1")]}
    matrix.redacted = []
    files = squads.config.squad_files("web")
    assert "Squads page" in await env["commands"].handle("squad delete web")  # in the chat: on the page
    admin = await sign_in(client, "maya", "admin-pw")
    res = await client.post("/squads/v/squad/web/delete", headers=admin, data={"confirm": "we"})
    assert "Type the squad" in res.text and env["reg"].squad("web")
    res = await client.post("/squads/v/squad/web/delete", headers=admin, data={"confirm": "web"})
    assert "with their messages." in res.text and env["reg"].squad("web") is None
    assert sorted(matrix.redacted) == ["$1", "$2"] and not files.exists()
    assert tuwunel.rooms_deleted == [] and tuwunel.media_deleted == []  # not yet: the clean-up
    tab = (await client.get("/squads/v/accounts", headers=admin)).text
    assert "rooms (2) and files (1)" in tab and "Clean up the server" in tab
    res = await client.post("/squads/v/account/server/purge", headers=admin, data={"admin_password": "no"})
    assert "isn&#39;t your password" in res.text and env["reg"].keys("purge:")
    res = await client.post("/squads/v/account/server/purge", headers=admin, data={"admin_password": "admin-pw"})
    assert "The server is cleaned up." in res.text and "Clean up the server" not in res.text
    assert tuwunel.rooms_deleted == [squad.room_id, squad.space_id]
    assert tuwunel.media_deleted == ["mxc://squads.local/pic"]


async def test_deleting_old_messages(env):
    """The latest N stay with their threads; open tasks' threads and the board stay; the rest goes,
    files included."""
    client, squads, matrix, tuwunel, reg = env["client"], env["squads"], env["matrix"], env["tuwunel"], env["reg"]
    squad, _ = await squads.open_squad("web", {})
    task = reg.add_task("web", "old work", "maya", None)
    task.thread = "$task"
    reg.update_task(task)
    reg.set("board:web", "$board")
    matrix.timeline = {squad.room_id: [  # newest first
        ev("$new2"), ev("$new1reply", thread="$new1"), ev("$new1"),
        ev("$edit", rel={"rel_type": "m.replace", "event_id": "$old1"}),
        ev("$taskreply", thread="$task"), ev("$oldreply", thread="$old1"),
        ev("$old2", url="mxc://squads.local/shot"), ev("$old1"), ev("$task"), ev("$board"),
        {"type": "m.room.member", "event_id": "$join", "state_key": USER, "content": {"membership": "join"}},
    ]}
    matrix.redacted = []
    admin = await sign_in(client, "maya", "admin-pw")
    res = await client.post("/squads/v/squad/web/messages", headers=admin, data={"keep_messages": "2"})
    assert "Deleted 4 old message(s)" in res.text and "Their 1 file(s) leave the server" in res.text
    assert sorted(matrix.redacted) == ["$edit", "$old1", "$old2", "$oldreply"]
    assert tuwunel.media_deleted == []  # the file goes with the server clean-up: the next admin action
    await env["accounts"].purge_now("admin-pw")
    assert tuwunel.media_deleted == ["mxc://squads.local/shot"]
    # keep 0: the task's thread and the board still stay, and so does the thread of a conversation
    # between bots that's still open
    reg.add_conversation("web", squad.room_id, "$new1", "cap", "a question", 3, ["dev"])
    matrix.redacted = []
    await env["accounts"].clear_messages("web", 0)
    assert matrix.redacted == ["$new2"]  # the rest went already


async def test_the_clean_up_deletes_only_what_the_squad_uploaded(env):
    """A deleted squad's files leave the media store if its owner, its bots (past ones too) or Squads
    uploaded them. A message that only points to someone else's file, another squad's, a file still
    shown in a room Squads has, or another server's leaves it there. Tuwunel not answering: tried again."""
    squads, matrix, tuwunel, accounts = env["squads"], env["matrix"], env["tuwunel"], env["accounts"]
    squad, _ = await squads.open_squad("web", {})
    other, _ = await squads.open_squad("api", {})
    files = {name: f"mxc://squads.local/{name}" for name in
             ("mine", "bot", "old-bot", "squads", "bobs", "api-bot", "shared", "unsure")}
    tuwunel.uploaders.update({files["bot"]: "@sq_web_dev:squads.local", files["old-bot"]: "@sq_web_gone:squads.local",
                              files["squads"]: "@squads:squads.local", files["bobs"]: BOB,
                              files["api-bot"]: "@sq_api_dev:squads.local", files["unsure"]: RuntimeError("busy")})
    matrix.timeline = {
        squad.room_id: [ev(f"${name}", url=url) for name, url in files.items()] + [ev("$far", url="mxc://elsewhere.org/x")],
        other.room_id: [ev("$s", url=files["shared"])],
    }
    matrix.redacted = []
    await accounts.delete_squad("web")
    warnings = await accounts.purge_now("admin-pw")
    assert sorted(tuwunel.media_deleted) == sorted(files[n] for n in ("mine", "bot", "old-bot", "squads"))
    assert any("busy" in w for w in warnings) and squad.room_id not in tuwunel.rooms_deleted  # its files first
    tuwunel.uploaders[files["unsure"]] = USER  # Tuwunel answers next time
    assert await accounts.purge_now("admin-pw") == []
    assert files["unsure"] in tuwunel.media_deleted and squad.room_id in tuwunel.rooms_deleted
    assert not {files[n] for n in ("bobs", "api-bot", "shared")} & set(tuwunel.media_deleted)


def test_which_old_messages_go():
    from squads_core import cleanup
    events = [  # newest first
        ev("$b3", rel={"rel_type": "m.replace", "event_id": "$board"}),
        ev("$b2", rel={"rel_type": "m.replace", "event_id": "$board"}),
        {"type": "m.room.message", "event_id": "$gone", "content": {}, "unsigned": {"redacted_because": {}}},
        ev("$m2"), ev("$m1"), ev("$board"),
    ]
    old = {e["event_id"] for e in cleanup.old_messages(events, 1, {"$board"})}
    # deleted messages don't count toward the 1 kept; only the board's newest edit stays
    assert old == {"$m1", "$b2"}


async def test_unfinished_deletes_are_finished_later(env):
    """What Tuwunel didn't delete stays recorded and goes on the next admin action."""
    squads, matrix, tuwunel, reg = env["squads"], env["matrix"], env["tuwunel"], env["reg"]
    accounts = env["accounts"]
    squad, _ = await squads.open_squad("web", {})
    await squads.open_squad("api", {})
    matrix.timeline = {}
    real = tuwunel.command

    async def down(session, text):
        if "rooms delete" in text:
            raise UserError("Tuwunel's admin room didn't answer.")
        return await real(session, text)
    tuwunel.command = down
    await accounts.delete_squad("web")
    assert reg.squad("web") is None
    assert {k for k, _ in reg.keys("purge:")} == {f"purge:{squad.room_id}", f"purge:{squad.space_id}"}
    assert any("tries these again" in n for n in await accounts.purge_now("admin-pw"))  # Tuwunel refused
    assert {k for k, _ in reg.keys("purge:")} == {f"purge:{squad.room_id}", f"purge:{squad.space_id}"}
    tuwunel.command = real
    await accounts.create("carol", "carol-password", "admin-pw")  # any admin action finishes them
    assert reg.keys("purge:") == [] and tuwunel.rooms_deleted[-2:] == [squad.room_id, squad.space_id]


async def test_wrong_admin_passwords_are_capped(env):
    squads, accounts = env["squads"], env["accounts"]
    await squads.open_squad("web", {})
    for _ in range(5):
        with pytest.raises(UserError, match="isn't your password"):
            await accounts.purge_now("guess")
    with pytest.raises(UserError, match="Too many"):
        await accounts.purge_now("admin-pw")  # even the right one, for a while


async def test_file_lists_go_in_batches():
    from squads_core import cleanup
    sent = []

    class Admin:
        async def command(self, text):
            sent.append(text)
            n = len(text.splitlines()) - 3
            return f"Finished bulk MXC deletion, deleted {n} total MXCs from our database."
    warnings, left = await cleanup.delete_media(Admin(), {f"mxc://x/{i}" for i in range(700)})
    assert len(sent) == 3 and warnings == [] and left == set()


async def test_direct_chats_come_with_the_second_bot(env):
    """From 2 bots on, each bot gets a direct chat with the squad's user; removing a bot closes its
    chat, deleting the squad purges them all, and clearing old messages covers them."""
    squads, matrix, reg, commands = env["squads"], env["matrix"], env["reg"], env["commands"]
    accounts, tuwunel = env["accounts"], env["tuwunel"]
    squad, _ = await squads.open_squad("web", {})
    assert "✅" in await commands.handle("bot add web cap agent=codex")
    assert not [c for c in matrix.calls if c[0] == "chat"] and not reg.bot("web", "cap").dm_room  # one bot: none
    assert "✅" in await commands.handle("bot add web dev agent=codex")
    chats = [c for c in matrix.calls if c[0] == "chat"]
    assert chats == [("chat", "@sq_web_cap:squads.local", USER, "cap · web", squad.space_id),
                     ("chat", "@sq_web_dev:squads.local", USER, "dev · web", squad.space_id)]
    assert reg.bot("web", "dev").dm_room == "!chat-sq_web_dev:x"
    assert reg.bot_by_dm("!chat-sq_web_cap:x").name == "cap"

    await squads.set_squad("web", {"direct_chats": "off"})
    assert "✅" in await commands.handle("bot add web qa agent=codex")
    assert reg.bot("web", "qa").dm_room is None  # off: no new ones
    await squads.set_squad("web", {"direct_chats": "on"})
    assert reg.bot("web", "qa").dm_room == "!chat-sq_web_qa:x"  # on again: it gets one

    await squads.remove_bot("web", "qa")
    assert ("close chat", "!chat-sq_web_qa:x", USER) in matrix.calls

    matrix.timeline = {"!chat-sq_web_dev:x": [ev("$c2"), ev("$c1")]}
    matrix.redacted = []
    await accounts.clear_messages("web", 1)
    assert matrix.redacted == ["$c1"]

    await accounts.delete_squad("web")
    await accounts.purge_now("admin-pw")
    assert {"!chat-sq_web_cap:x", "!chat-sq_web_dev:x"} <= set(tuwunel.rooms_deleted)
    assert ("close chat", "!chat-sq_web_dev:x", USER) in matrix.calls


# a squad delete that stops half way doesn't get its live rooms purged

async def test_a_failed_squad_delete_purges_nothing_live(env, monkeypatch):
    squads, reg, tuwunel, accounts = env["squads"], env["reg"], env["tuwunel"], env["accounts"]
    squad, _ = await squads.open_squad("web", {})
    await squads.open_squad("api", {})
    for name in ("cap", "dev"):
        await squads.add_bot("web", name, {"agent": "codex"})
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    assert cap.dm_room and dev.dm_room
    real = squads.delete_squad
    matrix = env["matrix"]
    matrix.timeline = {squad.room_id: [ev("$2"), ev("$1")]}
    matrix.redacted = []

    async def stops_half_way(name, confirmed, keep=False, before_rooms=None):
        await squads.close_direct_chat(squad, reg.bot("web", "cap"), "gone")  # one bot went already
        raise UserError("Tokenia didn't answer.")
    monkeypatch.setattr(squads, "delete_squad", stops_half_way)
    with pytest.raises(UserError):
        await accounts.delete_squad("web")
    assert matrix.redacted == []  # the squad stays, so its history does too
    # only the closed chat is recorded: the squad's room, space and the other chat are still in use
    assert {k for k, _ in reg.keys("purge:")} == {f"purge:{cap.dm_room}"}
    await accounts.purge_now("admin-pw")  # the clean-up
    assert tuwunel.rooms_deleted == [cap.dm_room]

    # a record for a live room (written before this fix) is dropped, never acted on
    reg.set(f"purge:{squad.room_id}", json.dumps({"room": squad.room_id, "media": ["mxc://x/live"]}))
    await accounts.purge_now("admin-pw")
    assert squad.room_id not in tuwunel.rooms_deleted and "mxc://x/live" not in tuwunel.media_deleted
    assert reg.keys("purge:") == []

    monkeypatch.setattr(squads, "delete_squad", real)
    await accounts.delete_squad("web")
    await accounts.purge_now("admin-pw")
    assert {squad.room_id, squad.space_id, dev.dm_room} <= set(tuwunel.rooms_deleted)


async def test_a_deleted_accounts_control_room_is_purged(env):
    accounts, tuwunel = env["accounts"], env["tuwunel"]
    await accounts.create("bob", "bob-password", "admin-pw")
    await accounts.delete("bob", "admin-pw")
    assert "!control-bob:x" in tuwunel.rooms_deleted
