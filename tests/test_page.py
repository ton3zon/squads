"""The management page, in-process: sign-in, views, and the actions behind them."""


import httpx
import pytest

from squads_core.attention import Attention
from squads_core.config import Config
from squads_core.documents import Documents
from squads_core.errors import TokeniaError
from squads_core.page import Page
from squads_core.registry import Registry
from squads_core.router import Router
from squads_core.service import Squads
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import CATALOG, USER, FakeTokenia, SquadMatrix, one_tokenia
from helpers import settle, sign_in


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "fail_delay", 0)
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    matrix, tokenia = SquadMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=router, governor=router.governor)
    tools = SquadTools(config, reg, matrix, router)
    router.documents = tools.documents = Documents(config, reg, matrix, router)
    squads.on_member_left = tools.release_tasks
    page = Page(config, reg, squads, tools, router, quota=tokenia.quota,
                attention=Attention(config, reg, matrix, router, tools))
    passwords = {USER: "right", "@eve:squads.local": "eve-password"}  # eve: a Matrix account, not a Squads one

    async def matrix_login(user, password):
        return passwords.get(user) == password

    async def matrix_openid(token):
        return {"good": USER, "other": "@eve:squads.local"}.get(token)
    page.matrix_login, page.matrix_openid = matrix_login, matrix_openid
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=page.app()), base_url="http://test")
    yield client, page, reg, matrix, tokenia
    await client.aclose()


async def test_the_shell_and_its_files(env):
    client, *_ = env
    res = await client.get("/squads/")
    assert res.status_code == 200 and "/squads/static/app.js" in res.text
    assert (await client.get("/squads/static/app.js")).headers["content-type"].startswith("text/javascript")
    assert (await client.get("/squads/static/app.css")).status_code == 200
    assert (await client.get("/squads/static/secrets.txt")).status_code == 404
    assert (await client.get("/squads", follow_redirects=False)).headers["location"] == "/squads/"


async def test_only_the_admin_gets_in(env):
    client, page, reg, *_ = env
    assert (await client.get("/squads/v/squads")).status_code == 401
    assert (await client.get("/squads/v/squads", headers={"Authorization": "Bearer nope"})).status_code == 401
    bad = await client.post("/squads/auth/login", json={"user": "maya", "password": "wrong"})
    assert bad.status_code == 403 and "Wrong" in bad.json()["error"]
    # who may use the page is told only to someone who knows the account's password
    other = await client.post("/squads/auth/login", json={"user": "@eve:squads.local", "password": "x"})
    assert other.status_code == 403 and "Wrong" in other.json()["error"]
    other = await client.post("/squads/auth/login", json={"user": "Eve", "password": "eve-password"})
    assert other.status_code == 403 and "can't use the Squads page" in other.json()["error"]
    assert (await client.post("/squads/auth/login", content=b"junk")).status_code == 400

    headers = await sign_in(client)
    assert (await client.get("/squads/v/squads", headers=headers)).status_code == 200
    assert all(key.startswith("page:") and len(key) == 69 for key, _ in reg.keys("page:"))  # only hashes kept
    await client.post("/squads/auth/logout", headers=headers)
    assert (await client.get("/squads/v/squads", headers=headers)).status_code == 401

    # inside Element: an OpenID token, checked with the homeserver
    assert (await client.post("/squads/auth/openid", json={"access_token": "other"})).status_code == 403
    assert (await client.post("/squads/auth/openid", json={"access_token": "forged"})).status_code == 403
    res = await client.post("/squads/auth/openid", json={"access_token": "good"})
    widget = {"Authorization": "Bearer " + res.json()["token"]}
    assert (await client.get("/squads/v/status", headers=widget)).status_code == 200


async def test_open_a_squad_and_add_bots(env):
    client, page, reg, matrix, _ = env
    h = await sign_in(client)
    assert "No squads yet" in (await client.get("/squads/v/squads", headers=h)).text
    res = await client.post("/squads/v/squads", headers=h,
                            data={"name": "web", "about": "<script>alert(1)</script>", "workspace": ""})
    assert res.headers["x-squads-location"] == "#/squad/web"
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in res.text and "<script>alert" not in res.text
    assert reg.squad("web").about == "<script>alert(1)</script>"

    form = (await client.get("/squads/v/squad/web/bot/new", headers=h)).text
    assert 'value="codex/codex-flash"' in form and "the squad has none yet" in form
    assert 'value="claude/claude" selected' in form  # the plain model, not -max or -flash
    assert 'value="yolo" checked' in form  # what most bots need
    res = await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude", "access": "ro", "role": "lead", "about": "", "prompt": "@/etc/passwd",
        "workspace": "", "scope": ""})
    assert "cap joined web. It&#39;s the captain." in res.text
    cap = reg.bot("web", "cap")
    assert (cap.agent, cap.access, cap.captain, cap.prompt) == ("claude", "ro", True, "@/etc/passwd")  # text, not a file
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "dev", "model": "codex/codex", "access": "yolo", "role": "", "about": "builds", "prompt": "",
        "workspace": "", "scope": ""})
    assert not reg.bot("web", "dev").captain and reg.bot("web", "dev").mxid == "@sq_web_dev:squads.local"

    # a mistake shows the form again, with what was typed
    res = await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "dev", "model": "codex/codex", "access": "none", "role": "again", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    assert "already has a bot called" in res.text and 'value="again"' in res.text

    # edit: a new model keeps the session; captaincy moves
    reg.set_session("web", "dev", "sess-1", "codex/x")
    res = await client.post("/squads/v/squad/web/bot/dev", headers=h, data={
        "model": "codex/codex-flash", "access": "yolo", "role": "backend", "about": "builds", "prompt": "",
        "workspace": "", "scope": "", "captain": "on"})
    dev = reg.bot("web", "dev")
    assert (dev.model, dev.role, dev.captain, dev.session) == ("codex-flash", "backend", True, "sess-1")
    assert not reg.bot("web", "cap").captain
    page_html = (await client.get("/squads/v/squad/web", headers=h)).text
    assert "dev" in page_html and "captain" in page_html and "Add a bot" in page_html

    # a bot keeps its agent: the edit form offers only its agent's models, and refuses another
    form = (await client.get("/squads/v/squad/web/bot/dev", headers=h)).text
    assert 'value="codex/codex-flash"' in form and 'value="claude/claude"' not in form
    res = await client.post("/squads/v/squad/web/bot/dev", headers=h, data={
        "model": "claude/claude", "access": "yolo", "role": "backend", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    assert "agent can&#39;t change" in res.text and reg.bot("web", "dev").agent == "codex"

    res = await client.post("/squads/v/squad/web/bot/cap/remove", headers=h)
    assert "cap removed" in res.text and reg.bot("web", "cap") is None
    assert (await client.get("/squads/v/squad/web/bot/ghost", headers=h)).status_code == 404


async def test_tasks_from_the_page(env):
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    for name, model in (("cap", "claude/claude"), ("dev", "codex/codex")):
        await client.post("/squads/v/squad/web/bot/new", headers=h, data={
            "name": name, "model": model, "access": "none", "role": "", "about": "", "prompt": "",
            "workspace": "", "scope": ""})
    await page.tools.task(reg.bot("web", "cap"), "Fix <b>the</b> header")
    task = reg.tasks("web")[0]
    live = (await client.get("/squads/v/squad/web/live", headers=h)).text
    assert "Fix &lt;b&gt;the&lt;/b&gt; header" in live

    res = await client.post(f"/squads/v/squad/web/task/{task.id}/assign", headers=h, data={"owner": "dev"})
    assert "maya gave task" in res.text
    assert (reg.task(task.id).owner, reg.task(task.id).state) == ("dev", "assigned")
    await settle(page.router)
    assert tokenia.inputs[-1][0] == "sess-sq-dev@web" and f"you now own task #{task.id}" in tokenia.inputs[-1][2]

    res = await client.post(f"/squads/v/squad/web/task/{task.id}/cancel", headers=h)
    assert reg.task(task.id).state == "cancelled" and "No open tasks" in res.text
    res = await client.post(f"/squads/v/squad/web/task/{task.id}/cancel", headers=h)
    assert "cancelled already" in res.text
    res = await client.post("/squads/v/squad/web/task/99/assign", headers=h, data={"owner": "dev"})
    assert "No task #99" in res.text


async def test_squad_actions_and_status(env):
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    res = await client.post("/squads/v/squad/web/settings", headers=h,
                            data={"about": "site", "workspace": "", "chain": "3", "turns_per_hour": ""})
    assert "Settings saved" in res.text and reg.squad("web").limits == {"chain": 3}
    res = await client.post("/squads/v/squad/web/settings", headers=h, data={"chain": "lots"})
    assert "whole number" in res.text
    assert "Paused" in (await client.post("/squads/v/squad/web/pause", headers=h)).text
    assert reg.squad("web").paused
    assert "Resumed" in (await client.post("/squads/v/squad/web/resume", headers=h)).text
    assert (await client.post("/squads/v/squad/web/close", headers=h)).status_code == 404
    assert "/close" not in (await client.get("/squads/v/squad/web", headers=h)).text

    res = await client.post("/squads/v/squad/web/delete", headers=h, data={"confirm": "wbe"})
    assert "Type the squad&#39;s name" in res.text and reg.squad("web")
    # deleting it for good, with the admin password: test_accounts.py

    tokenia.windows = [{"name": "5h", "budget_left_pct": 15, "time_left_pct": 40, "resets_at": 4102444800}]
    status = (await client.get("/squads/v/status", headers=h)).text
    assert "claude" in status and "15% left" in status and 'data-refresh="/v/status/live"' in status
    live = (await client.get("/squads/v/status/live", headers=h)).text
    assert "data-refresh" not in live and "Nobody" in live
    assert (await client.get("/squads/v/nowhere", headers=h)).status_code == 404


async def test_a_bot_carries_on_a_cli_conversation(env):
    """A bot made from a conversation the user had in an agent's CLI, by command and on the page."""
    from squads_core.commands import Commands
    from squads_core.router.state import JOINED_NOTE
    client, page, reg, matrix, tokenia = env
    tokenia.cli = {"claude:abc-1": "/home/you/proj/web", "codex:t-2": "/home/you/proj/web-api",
                   "opencode:ses_3": None}
    tokenia.last = {"claude:abc-1": {"user": "fix the login\nplease", "assistant": "x" * 2000, "at": 1797228126}}
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web", "workspace": "/home/you/proj/web"})
    commands = Commands(page.squads)

    out = await commands.handle("bot add web lead session=claude:abc-1 role=lead")
    assert "✅" in out and "imported from `claude:abc-1`" in out, out
    lead = reg.bot("web", "lead")
    assert (lead.agent, lead.model, lead.session, lead.imported) == ("claude", "claude", "claude:abc-1", "claude:abc-1")
    assert lead.workspace is None and tokenia.sessions["claude:abc-1"]["name"] == "sq-lead@web"
    # where it left off: one line in the room, the exchange in a thread under it, trimmed
    root, left = matrix.notices[-2], matrix.notices[-1]
    assert root.startswith("📥 **lead** joined, carrying on `claude:abc-1`") and "in this thread" in root
    assert "**maya:**\n\n> fix the login\n> please" in left and "**lead:**" in left
    assert "cut: 2,000 characters in all" in left and len(left) < 1800
    # replying in that thread without an @ reaches lead, not the captain
    assert any("lead" in bots for bots in page.router.thread_bots.values())
    assert "already **lead**" in await commands.handle("bot add web again session=claude:abc-1")
    assert "is a claude conversation" in await commands.handle("bot add web x session=claude:abc-1 agent=codex")
    assert "couldn't take over" in await commands.handle("bot add web y session=claude:nope")
    real = tokenia.import_session

    async def switched_off(session, name, workspace=None):  # Tokenia's `[internals]` import = false
        raise TokeniaError(501, "importing is switched off", "import_unavailable")
    tokenia.import_session = switched_off
    assert "switched off in its `codex.toml`" in await commands.handle("bot add web v session=codex:t-9")
    tokenia.import_session = real
    assert "`session=` takes" in await commands.handle("bot add web z session=abc")
    assert "OpenCode doesn't record" not in await commands.handle("bot add web oc session=opencode:ses_3")  # squad's
    assert "Only the admin" in await commands.handle("bot add web w session=codex:t-2", account="@alice:squads.local")

    # its first turn takes Squads' setup and says it joined; later turns don't
    await page.router.on_message(msg_for("@lead carry on", "!room1:x"))
    await settle(page.router)
    first = tokenia.inputs[-1]
    assert first[0] == "claude:abc-1" and first[2].startswith(JOINED_NOTE.format(name="lead", squad="web"))
    assert "Squads" in tokenia.sessions["claude:abc-1"]["instructions"]
    await page.router.on_message(msg_for("@lead and now?", "!room1:x", "$2"))
    await settle(page.router)
    assert not tokenia.inputs[-1][2].startswith("[Squads · from here on")

    # on the page: the field is the admin's, and a model of another agent falls back to the default
    form = await client.get("/squads/v/squad/web/bot/new", headers=h)
    assert 'name="session"' in form.text
    res = await client.post("/squads/v/squad/web/bot/new", headers=h,
                            data={"name": "api", "session": "codex:t-2", "model": "claude/claude", "access": "ro"})
    assert "api joined web" in res.text and "where the conversation ran" in res.text
    api = reg.bot("web", "api")
    assert (api.agent, api.model, api.workspace, api.access) == ("codex", "codex", "/home/you/proj/web-api", "ro")

    # letting go: an imported conversation is always kept, set aside in Tokenia under a name of its own
    live = await client.get("/squads/v/squad/web/live", headers=h)
    assert 'data-remove="api" data-squad="web" data-imported' in live.text  # its popup can't untick Keep
    res = await client.post("/squads/v/squad/web/bot/api/remove", headers=h)  # the box can't be unticked
    assert "conversation is kept: `codex:t-2`" in res.text and "codex resume t-2" in res.text
    assert tokenia.sessions["codex:t-2"]["name"].startswith("kept-api@web-") and "codex:t-2" not in tokenia.deleted
    assert "stays there" in await commands.handle("bot reset web lead")
    assert reg.bot("web", "lead").imported is None


def msg_for(body, room, event_id="$1"):
    from mautrix.types import MessageEvent
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": room, "event_id": event_id,
                                     "sender": USER, "origin_server_ts": 1,
                                     "content": {"msgtype": "m.text", "body": body}})


async def test_where_it_left_off_survives_odd_answers(env, monkeypatch):
    """An import stands even when Tokenia's history is odd or doesn't come."""
    from squads_core.commands import Commands
    from squads_core.registry import Bot
    from squads_core.service import left_off
    client, page, reg, matrix, tokenia = env
    bot = Bot(squad="web", name="lead", agent="claude")
    root, body = left_off(bot, "maya", "claude:a", {"user": "hi", "assistant": "ok", "at": 1797228126000})
    assert "Where it left off:" in body  # milliseconds: no date, no crash
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    tokenia.cli = {"claude:abc-1": "/tmp"}
    tokenia.sessions["claude:old-9"] = {"name": "mine", "workspace": "/tmp", "shared": True}  # in Tokenia already

    async def slow(session, limit=1):
        raise TimeoutError()
    monkeypatch.setattr(tokenia, "history", slow)
    out = await Commands(page.squads).handle("bot add web lead session=claude:old-9")
    assert "✅" in out and reg.bot("web", "lead").imported == "claude:old-9"
    assert matrix.notices[-1].startswith("📥 **lead** joined") and "in this thread" not in matrix.notices[-1]


async def test_wakes_on_the_page(env):
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    page.tools.wake(reg.bot("web", "cap"), "check <the> deploy", every="1h")
    live = (await client.get("/squads/v/squad/web/live", headers=h)).text
    assert "<h2>Wakes</h2>" in live and "check &lt;the&gt; deploy" in live and "every 1h" in live
    res = await client.post("/squads/v/squad/web/wake/1/cancel", headers=h)
    assert "Cancelled cap&#39;s wake #1" in res.text and reg.wakes() == []
    res = await client.post("/squads/v/squad/web/wake/1/cancel", headers=h)
    assert "no wake #1" in res.text


async def test_context_limits_and_on_limit_on_the_page(env):
    """A context gauge per bot, a bot waiting behind a usage limit, and the squad's on_limit choice."""
    import json
    import time
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    reg.set("context:web/cap", json.dumps({"used": 172_000, "window": 200_000, "at": time.time()}))
    from squads_core.router.state import Worker
    page.router.workers[("web", "cap")] = Worker(waiting="until 15:00, Claude's 5-hour usage limit")
    live = (await client.get("/squads/v/squad/web/live", headers=h)).text
    assert "context 86% · 172k of 200k" in live and 'class="gauge full"' in live
    assert ">waits</span>" in live and "until 15:00" in live
    shown = (await client.get("/squads/v/squad/web", headers=h)).text
    assert '<option value="wait" selected>' in shown
    await client.post("/squads/v/squad/web/settings", headers=h, data={
        "about": "", "workspace": "", "chain": "8", "turns_per_hour": "60", "on_limit": "continue"})
    assert reg.squad("web").limits.get("on_limit") == "continue"


# The manual (/help)

async def test_the_manual(env):
    """Chapters from the manual, no sign-in; the command list and the bots' tools come from the code."""
    import re
    client, page, *_ = env
    assert (await client.get("/help", follow_redirects=False)).headers["location"] == "/help/"
    first = await client.get("/help/")
    assert first.status_code == 200 and "Getting started" in first.text and "<script" not in first.text
    commands = await client.get("/help/commands")
    assert "squad open &lt;name&gt;" in commands.text  # filled in from `help`
    tools = await client.get("/help/bot-tools")
    for name in ("members", "post_file", "choose", "wake", "ask", "request_member", "approve"):
        assert f"<h3 id=\"{name.replace('_', '-')}\"><code>{name}</code></h3>" in tools.text
    assert "| Parameter |" not in tools.text and "<th>Parameter</th>" in tools.text
    assert (await client.get("/help/nowhere", follow_redirects=False)).headers["location"] == "/help/"

    everything = (await client.get("/help/all")).text
    chapters = await page.manual.chapters()
    assert len(chapters) >= 10 and all(f'id="chapter-{c.slug}"' in everything for c in chapters)
    # every link between chapters goes to a chapter, and to a heading in it
    anchors = {c.slug: set(re.findall(r'<h\d id="([^"]+)"', c.html)) for c in chapters}
    for c in chapters:
        for slug, anchor in re.findall(r'href="/help/([a-z0-9-]+)(?:#([a-z0-9-]+))?"', c.html):
            assert slug in anchors, (c.slug, slug)
            assert not anchor or anchor in anchors[slug], (c.slug, slug, anchor)


async def test_the_needs_you_tab(env):
    """What waits on the user, with a count on every view and actions only on their own items."""
    import json
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    res = await client.get("/squads/v/needs", headers=h)
    assert "Nothing right now" in res.text and res.headers["X-Squads-Needs"] == "0"

    from squads_core.registry import Bot  # a poll of a bot that's gone is dropped
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="codex", model="codex"))
    reg.set("poll:$q1", json.dumps({"project": "web", "bot": "dev", "room": "!room1:x", "thread": None,
                                    "question": "Postgres or <b>SQLite</b>?", "answers": {"a1": "pg"},
                                    "kind": "choose", "multi": False}))
    res = await client.get("/squads/v/squads", headers=h)
    assert res.headers["X-Squads-Needs"] == "1"  # any view carries the count for the tab
    res = await client.get("/squads/v/needs", headers=h)
    assert "<strong>dev</strong>" in res.text and "&lt;b&gt;SQLite&lt;/b&gt;" in res.text  # Markdown, escaped
    assert 'href="/#/room/!room1:x/$q1"' in res.text and 'value="question:$q1"' in res.text

    res = await client.post("/squads/v/needs/dismiss", headers=h, data={"key": "question:nope"})
    assert "no longer waiting on you" in res.text
    res = await client.post("/squads/v/needs/dismiss", headers=h, data={"key": "question:$q1"})
    assert "Closed the question" in res.text and res.headers["X-Squads-Needs"] == "0" and not reg.keys("poll:")

    page.attention.router.in_terminal.add(("web", "dev"))  # worth a look: shown, never counted
    res = await client.get("/squads/v/needs", headers=h)
    assert "Worth a look" in res.text and "is open in your terminal" in res.text
    assert "Nothing right now" in res.text and res.headers["X-Squads-Needs"] == "0"


async def test_a_shared_document(env):
    """Read it, see what changed, comment on a part, approve; only in the account's own squads."""
    from squads_core.registry import Bot
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="codex", model="codex"))
    tools = page.tools
    await tools.share(reg.bot("web", "dev"), "Plan", "# Plan\n\nUse <script>x()</script> **Postgres**.")
    await tools.share(reg.bot("web", "dev"), "Plan", "# Plan\n\nUse **SQLite**.", note="lighter")

    res = await client.get("/squads/v/squad/web/doc/1", headers=h)
    assert "<strong>SQLite</strong>" in res.text and "v2" in res.text and "lighter" in res.text
    assert 'class="doc-body" data-comment' in res.text and "Approve" in res.text
    old = await client.get("/squads/v/squad/web/doc/1/v/1", headers=h)
    assert "&lt;script&gt;" in old.text and "<script>x()" not in old.text and "Approve" not in old.text
    changes = await client.get("/squads/v/squad/web/doc/1/changes", headers=h)
    assert '<span class="del">- Use &lt;script&gt;' in changes.text
    assert '<span class="add">+ Use **SQLite**' in changes.text
    assert (await client.get("/squads/v/squad/web/doc/1/v/3", headers=h)).status_code == 404
    assert (await client.get("/squads/v/squad/web/doc/1/changes/1", headers=h)).status_code == 404
    assert "📄 Plan" in (await client.get("/squads/v/squad/web", headers=h)).text
    assert "Plan" in (await client.get("/squads/v/squad/web/docs", headers=h)).text

    res = await client.post("/squads/v/squad/web/doc/1/comment", headers=h,
                            data={"text": "Why not Postgres?", "quote": "Use SQLite.", "version": "2"})
    assert "Sent your comment to dev." in res.text and res.headers["X-Squads-Location"] == "#/squad/web/doc/1/v/2"
    assert matrix.notices[-1].startswith("💬 **maya** on v2:")
    res = await client.post("/squads/v/squad/web/doc/1/approve", headers=h, data={"version": "2"})
    assert "Approved v2" in res.text and reg.doc(1).state == "approved"

    reg.db.execute("update projects set owner = '@ann:squads.local' where name = 'web'")
    reg.db.commit()
    assert (await client.get("/squads/v/squad/web/doc/1", headers=h)).status_code == 404  # not theirs


async def test_a_bots_tools_on_the_page(env):
    """The bot form lists Tokenia's tool servers, custom ones included; one a channel bound to the
    bot's session shows as kept, and an exclusive one another bot has shows who has it, and can't be ticked."""
    from squads_core.toolbox import Toolbox
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)

    async def fetch():
        return {"data": [{"name": "search", "builtin": True, "description": "Web search."},
                         {"name": "image", "builtin": True, "description": "Images."},
                         {"name": "telegram-x", "builtin": False},
                         {"name": "mail-me", "builtin": False, "exclusive": True}],
                "defaults": {"claude": ["image"]}}
    page.router.gateways.primary.toolbox = Toolbox(fetch)
    await client.post("/squads/v/squads", headers=h, data={"name": "web", "about": "", "workspace": ""})
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": "", "tools_mode": "default"})
    assert reg.bot("web", "cap").tools is None
    session = await page.router._ensure_session(reg.squad("web"), reg.bot("web", "cap"))
    tokenia.sessions[session]["tools"] = ["image", "telegram-x"]  # bound by a channel, outside Squads
    form = (await client.get("/squads/v/squad/web/bot/cap", headers=h)).text
    assert 'name="tool:search"' in form and "now image" in form
    assert 'name="tool:telegram-x" checked disabled' in form and "bound to it outside Squads" in form
    res = await client.post("/squads/v/squad/web/bot/cap", headers=h, data={
        "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "", "workspace": "",
        "scope": "", "tools_mode": "chosen", "tool:search": "on"})
    assert "cap saved" in res.text and reg.bot("web", "cap").tools == ["search"]
    assert "tools: search" in (await client.get("/squads/v/squad/web", headers=h)).text
    res = await client.post("/squads/v/squad/web/bot/cap", headers=h, data={
        "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "", "workspace": "",
        "scope": "", "tools_mode": "chosen"})
    assert reg.bot("web", "cap").tools == []

    # a tick changed but "Its model's defaults" left selected: the ticks are what's meant
    await client.post("/squads/v/squad/web/bot/cap", headers=h, data={
        "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "", "workspace": "",
        "scope": "", "tools_mode": "default"})
    form = (await client.get("/squads/v/squad/web/bot/cap", headers=h)).text
    assert 'name="tools_shown" value="image"' in form  # what it showed ticked (not the bound one)
    base = {"model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "", "workspace": "",
            "scope": "", "tools_mode": "default", "tools_shown": "image"}
    await client.post("/squads/v/squad/web/bot/cap", headers=h, data={**base, "tool:image": "on"})
    assert reg.bot("web", "cap").tools is None  # untouched: still the defaults
    await client.post("/squads/v/squad/web/bot/cap", headers=h, data={**base, "tool:image": "on", "tool:search": "on"})
    assert reg.bot("web", "cap").tools == ["image", "search"]

    # an exclusive server: cap takes it; a new bot sees who has it, and can't tick it
    await client.post("/squads/v/squad/web/bot/cap", headers=h, data={**base, "tools_mode": "chosen", "tool:mail-me": "on"})
    assert reg.bot("web", "cap").tools == ["mail-me"]
    form = (await client.get("/squads/v/squad/web/bot/cap", headers=h)).text
    assert 'name="tool:mail-me" checked>' in form and "one bot at a time" in form  # its own: free to untick
    form = (await client.get("/squads/v/squad/web/bot/new", headers=h)).text
    assert 'name="tool:mail-me" disabled>' in form and "one bot at a time: @cap in web has it" in form


async def test_conversations_on_the_squad_page(env):
    """The latest conversations between bots, and each bot's habits."""
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    room = reg.squad("web").room_id
    c = reg.add_conversation("web", room, "$t1", "cap", "which file handles login?", 1, ["dev"])
    c.used, c.counts, c.state, c.by, c.summary = 1, {"cap": 0, "dev": 1}, "closed", "dev", "app/auth.py"
    reg.update_conversation(c)
    held = reg.add_conversation("web", room, "$t2", "dev", "the form <b>", 5, ["qa"], reason="a full review")
    held.used, held.counts, held.state, held.by, held.summary = 2, {"dev": 1, "qa": 1}, "held", "qa", "we disagree"
    held.extended = [{"bot": "qa", "why": "tests"}]
    reg.update_conversation(held)
    text = (await client.get("/squads/v/squad/web", headers=h)).text
    assert "Conversations between bots" in text and "which file handles login?" in text and "app/auth.py" in text
    assert "the form &lt;b&gt;" in text and "asks you" in text and "budget: a full review" in text
    assert "extended by qa" in text and f'href="/#/room/{room}/$t2"' in text
    assert "<strong>qa</strong>: in 1, opened 0, 1.0 messages each, 1 extension" in text
    assert "<strong>dev</strong>: in 2, opened 1, 1.0 messages each, 0 extensions" in text


async def test_names_shown_as_typed(env):
    """The page shows names as typed, takes them in any case, and lets only their case change."""
    client, page, reg, matrix, _ = env
    h = await sign_in(client)
    res = await client.post("/squads/v/squads", headers=h, data={"name": "WebApp", "about": "", "workspace": ""})
    assert res.headers["x-squads-location"] == "#/squad/webapp" and "Squad WebApp opened" in res.text
    assert "<strong>WebApp</strong>" in (await client.get("/squads/v/squads", headers=h)).text
    res = await client.post("/squads/v/squad/WebApp/bot/new", headers=h, data={
        "name": "Dev", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    assert "Dev joined webapp" in res.text and reg.bot("webapp", "dev").label == "Dev"
    text = (await client.get("/squads/v/squad/WEBAPP/live", headers=h)).text
    assert "<strong>Dev</strong>" in text and 'href="#/squad/webapp/bot/dev"' in text
    form = (await client.get("/squads/v/squad/webapp/bot/DEV", headers=h)).text
    assert 'value="Dev"' in form
    res = await client.post("/squads/v/squad/webapp/bot/dev", headers=h, data={
        "name": "DEV", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    assert reg.bot("webapp", "dev").shown == "DEV" and "DEV saved" in res.text
    res = await client.post("/squads/v/squad/webapp/settings", headers=h, data={"name": "Web", "about": "", "workspace": ""})
    assert "Only the case" in res.text
    await client.post("/squads/v/squad/webapp/settings", headers=h, data={"name": "WEBAPP", "about": "", "workspace": ""})
    assert reg.squad("webapp").shown == "WEBAPP" and ("room_name", "!room1:x", "WEBAPP · squad") in matrix.calls


async def test_linking_on_the_page(env):  # the rest of liaison: test_liaison.py
    from squads_core.liaison import Liaison
    client, page, reg, matrix, tokenia = env

    async def create_link_room(name, topic, user, captains, spaces):
        return "!link1:x"
    matrix.create_link_room = create_link_room
    page.squads.liaison = Liaison(page.config, reg, matrix)
    h = await sign_in(client)
    for name in ("web", "api"):
        await client.post("/squads/v/squads", headers=h, data={"name": name})
    view = (await client.get("/squads/v/squad/web", headers=h)).text
    assert "<h2>Liaison</h2>" in view and '<option value="api">' in view
    res = await client.post("/squads/v/squad/web/link", headers=h, data={"other": "api"})
    assert "Linked web and api" in res.text and reg.link("web", "api").state == "open"
    view = (await client.get("/squads/v/squad/web", headers=h)).text
    assert "web ↔ api" in view and "/#/room/!link1:x" in view and '<option value="api">' not in view
    assert "🔗 linked with api" in (await client.get("/squads/v/squads", headers=h)).text
    res = await client.post("/squads/v/squad/web/unlink", headers=h, data={"other": "api"})
    assert "read-only" in res.text and reg.link("web", "api").state == "closed"
    assert '<option value="api">' in (await client.get("/squads/v/squad/web", headers=h)).text  # to open again

    # from the Squads list too
    listing = (await client.get("/squads/v/squads", headers=h)).text
    assert "<h2>Liaison</h2>" in listing and "api ↔ web" in listing and "closed" in listing
    res = await client.post("/squads/v/liaison/link", headers=h, data={"a": "api", "b": "web"})
    assert "Linked api and web" in res.text and reg.link("web", "api").state == "open"
    res = await client.post("/squads/v/liaison/unlink", headers=h, data={"a": "api", "b": "web"})
    assert "read-only" in res.text and reg.link("web", "api").state == "closed"
    assert "can&#39;t be linked with itself" in (await client.post("/squads/v/liaison/link", headers=h,
                                                                   data={"a": "web", "b": "web"})).text


async def test_approve_is_for_the_version_read(env):
    """A version shared while the user reads the one before isn't approved unread."""
    from squads_core.registry import Bot
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="codex", model="codex"))
    await page.tools.share(reg.bot("web", "dev"), "Plan", "# Plan\n\nUse Postgres.")
    shown = (await client.get("/squads/v/squad/web/doc/1", headers=h)).text
    assert 'name="version" value="1"' in shown and "Approve v1?" in shown
    await page.tools.share(reg.bot("web", "dev"), "Plan", "# Plan\n\nUse SQLite.")  # while the user reads v1
    res = await client.post("/squads/v/squad/web/doc/1/approve", headers=h, data={"version": "1"})
    assert "v2 arrived meanwhile: read it first." in res.text and "Use SQLite" in res.text
    assert reg.doc(1).state == "review" and not any("approved" in n for n in matrix.notices)
    res = await client.post("/squads/v/squad/web/doc/1/approve", headers=h, data={"version": "2"})
    assert "Approved v2" in res.text and reg.doc(1).state == "approved"


async def test_sign_in_tries_are_capped_per_account(env, monkeypatch):
    """One check at a time per account, and few wrong passwords; another account's
    tries aren't stopped by them. The cap says nothing of whether an account may use the page."""
    import asyncio
    client, page, *_ = env
    checking, most, checked = set(), [0], []
    known = page.matrix_login

    async def matrix_login(user, password):
        checking.add(user)
        most[0] = max(most[0], len(checking))
        checked.append(user)
        await asyncio.sleep(0.01)
        checking.discard(user)
        return await known(user, password)
    page.matrix_login = matrix_login

    def login(user, password):
        return client.post("/squads/auth/login", json={"user": user, "password": password})
    answers = await asyncio.gather(*[login("maya", f"guess{i}") for i in range(8)])
    assert sorted(a.status_code for a in answers) == [403] * 5 + [429] * 3
    assert most[0] == 1 and len(checked) == 5  # one at a time, and none past the cap
    late = await login("@MAYA:squads.local", "right")  # the right one, another way of writing the name
    assert late.status_code == 429 and "Too many tries" in late.json()["error"] and len(checked) == 5
    # another account is still checked, and only its password tells whether it may use the page
    eve = await login("eve", "eve-password")
    assert eve.status_code == 403 and "can't use the Squads page" in eve.json()["error"]
    monkeypatch.setattr(T, "sign_in_window", 0.05)  # once the window has passed
    await asyncio.sleep(0.1)
    assert (await login("maya", "right")).status_code == 200
    assert page._signing_in == {} and page._fails == {}  # nothing kept for good


async def test_the_password_checks_matrix_session_is_released(env):
    """The logout's response goes back to the connection pool."""
    from squads_core.page import Page
    client, page, *_ = env
    released = []

    class Response:
        def __init__(self, status, data):
            self.status, self.data = status, data

        async def json(self):
            return self.data

    class Call:
        def __init__(self, url):
            self.response = Response(200, {"user_id": USER, "access_token": "t"} if url.endswith("/login") else {})

        def __await__(self):
            async def unreleased():
                return self.response
            return unreleased().__await__()

        async def __aenter__(self):
            return self.response

        async def __aexit__(self, *exc):
            released.append(self.response)

    class HTTP:
        closed = False

        def post(self, url, **kwargs):
            return Call(url)

    page._http = HTTP()
    assert await Page.matrix_login(page, USER, "right")
    assert len(released) == 2  # the login's and the logout's


async def test_the_gauge_and_numbers_on_the_squad_page(env, monkeypatch):
    """No inline styles (the CSP blocks them); the settings keep their defaults
    unless set, and the page shows the numbers in use."""
    import json
    import time
    from pathlib import Path

    import squads_core.page as page_module
    client, page, reg, matrix, tokenia = env
    h = await sign_in(client)
    await client.post("/squads/v/squads", headers=h, data={"name": "web"})
    await client.post("/squads/v/squad/web/bot/new", headers=h, data={
        "name": "cap", "model": "claude/claude", "access": "none", "role": "", "about": "", "prompt": "",
        "workspace": "", "scope": ""})
    reg.set("context:web/cap", json.dumps({"used": 172_000, "window": 200_000, "at": time.time()}))
    live = (await client.get("/squads/v/squad/web/live", headers=h)).text
    assert 'class="gauge full"' in live and '<span data-width="86"></span>' in live
    templates = Path(page_module.__file__).parent / "page"
    for path in [templates / "index.html", *(templates / "templates").glob("*.html")]:
        assert "style=" not in path.read_text(), path.name
    assert "function gauges" in (templates / "app.js").read_text()

    monkeypatch.setattr(T, "keep_messages", 7)
    monkeypatch.setattr(T, "page_talk_history", 300)
    room = reg.squad("web").room_id
    c = reg.add_conversation("web", room, "$t1", "cap", "login?", 1, ["dev"])
    c.counts = {"cap": 0, "dev": 1}
    reg.update_conversation(c)
    shown = (await client.get("/squads/v/squad/web", headers=h)).text
    assert 'name="keep_messages" type="number" min="0" value="7"' in shown and "over the last 300:" in shown
    assert f'name="chain" type="number" min="0" value="" placeholder="default: {T.chain}"' in shown
    form = {"name": "web", "about": "", "workspace": "", "chain": "", "turns_per_hour": "", "on_limit": "wait",
            "direct_chats": "on"}
    await client.post("/squads/v/squad/web/settings", headers=h, data=form)
    assert reg.squad("web").limits == {}  # nothing pinned: the defaults stay the defaults
    await client.post("/squads/v/squad/web/settings", headers=h, data=form | {"chain": "3"})
    assert reg.squad("web").limits == {"chain": 3}
    assert 'name="chain" type="number" min="0" value="3"' in (await client.get("/squads/v/squad/web", headers=h)).text
    await client.post("/squads/v/squad/web/settings", headers=h, data=form | {"about": "site"})  # cleared
    assert reg.squad("web").limits == {} and reg.squad("web").about == "site"


async def test_the_manual_builds_as_a_website(tmp_path):
    """A front page, and the same chapters as /help under manual/, with the commands and tools filled in
    and links that work from any address: no /help/ link and no marker is left."""
    import re

    from squads_core import site
    from squads_core.paths import MANUAL
    pages = await site.build(tmp_path / "site")
    chapters = list(MANUAL.glob("*.md"))
    assert len(pages) == len(chapters) + 3  # the site's front page; each chapter, the manual's first and "everything"
    front = (tmp_path / "site" / "index.html").read_text()
    assert 'href="manual/"' in front and "pipx install git+https://github.com/ton3zon/squads" in front
    everything = (tmp_path / "site" / "manual" / "all" / "index.html").read_text()
    assert "<!--" not in everything.replace("<!doctype", "") and "task_update" in everything
    for page in pages:
        assert not re.search(r'href="/(help|squads)/', page.read_text()), page
    assert 'href="../settings/"' in (tmp_path / "site" / "manual" / "running" / "index.html").read_text()
    assert (tmp_path / "site" / "manual" / "app.css").exists()
    assert '<a href="../../">Squads</a>' in everything and "The Squads page" in everything  # only the link changes
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "notes.txt").write_text("mine")
    with pytest.raises(SystemExit, match="isn't an earlier build"):
        await site.build(tmp_path / "other")
    await site.build(tmp_path / "site")  # an earlier build is replaced
