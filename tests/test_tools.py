"""The Squads MCP tools against the fakes of test_router, and the MCP server over HTTP."""

import asyncio
import json
import socket
import time
from datetime import datetime

import aiohttp
import pytest

from squads_core.attention import Attention
from squads_core.config import Config
from squads_core.errors import ToolError
from squads_core.messages import NO_REPLY, Incoming, turn_input
from squads_core.registry import Bot, Registry, Squad, Turn, Wake, now
from squads_core.router import Router
from squads_core.router.state import CREW_SKILL, SKILL
from squads_core.tools import SquadTools, build_app, serve_app
from squads_core.tuning import T
from squads_core.wakes import next_due

from fakes import ROOM, USER, FakeMatrix, FakeTokenia, one_tokenia
from helpers import echo, last_poll_id, msg, polls_sent, settle, vote


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    reg.save_squad(Squad(name="other", room_id="!other:x", space_id="!s2:x"))
    for name, agent, extra in (("cap", "claude", {"captain": True}), ("dev", "codex", {"role": "backend"}),
                               ("cur", "cursor", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent=agent, model=agent,
                         **extra))
    # another squad's own `dev`: a different bot, with a new-style account
    reg.save_bot(Bot(squad="other", name="dev", mxid="@sq_other_dev:squads.local", agent="codex", model="codex"))
    matrix, tokenia = FakeMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    return SquadTools(config, reg, matrix, router), reg, matrix, tokenia


def token_of(tokenia, session):
    return tokenia.sessions[session]["mcp_servers"]["squads"]["headers"]["Authorization"].removeprefix("Bearer ")


async def test_sessions_get_the_skill_and_a_token_per_member(env):
    tools, reg, matrix, tokenia = env
    router = tools.router
    for squad, bot in (("web", "cap"), ("other", "dev"), ("web", "cur")):
        await router._ensure_session(reg.squad(squad), reg.bot(squad, bot))
    cap = tokenia.sessions["sess-sq-cap@web"]
    assert cap["instruction_files"] == [str(SKILL), str(CREW_SKILL)] and SKILL.exists() and CREW_SKILL.exists()
    assert cap["mcp_servers"]["squads"]["url"] == "http://127.0.0.1:8091/mcp"
    assert cap["mcp_servers"]["crew"] == {"url": "http://127.0.0.1:8091/crew", "timeout": 900,
                                          "headers": cap["mcp_servers"]["squads"]["headers"]}
    # Claude bots: their permission prompts and questions come to Squads
    assert cap["mcp_servers"]["gate"]["url"] == "http://127.0.0.1:8091/gate"
    assert cap["mcp_servers"]["gate"]["timeout"] == 1900 and cap["mcp_servers"]["squads"]["timeout"] == 900
    assert cap["permission_tool"] == {"server": "gate", "tool": "approve"}
    dev = tokenia.sessions["sess-sq-dev@other"]
    assert dev["instruction_files"] == [str(SKILL)] and "crew" not in dev["mcp_servers"]
    assert "gate" not in dev["mcp_servers"] and "permission_tool" not in dev  # Codex can't ask (400)
    assert reg.bot_by_token(token_of(tokenia, "sess-sq-cap@web")).name == "cap"
    assert reg.bot_by_token(token_of(tokenia, "sess-sq-dev@other")).squad == "other"
    assert reg.bot_by_token("nope") is None
    cursor = tokenia.sessions["sess-sq-cur@web"]
    assert "mcp_servers" not in cursor and "no Squads tools" in cursor["instructions"]
    # a change rotates the token: the old one stops working
    old = token_of(tokenia, "sess-sq-cap@web")
    member = reg.bot("web", "cap")
    member.about, member.role = "now with a card", "lead"
    reg.save_bot(member)
    await router._ensure_session(reg.squad("web"), member)
    assert reg.bot_by_token(old) is None and reg.bot_by_token(token_of(tokenia, "sess-sq-cap@web"))


async def test_post_and_members(env):
    tools, reg, matrix, _ = env
    cap = reg.bot("web", "cap")
    out = await tools.post(cap, "@dev please build it", thread="$t1", replies=2)
    assert out.startswith("Posted ($sent1) in thread $t1") and "a conversation: up to 2 messages may follow" in out
    mxid, room, content = matrix.sent[0]
    assert mxid == "@sq_cap:squads.local" and room == ROOM and content["body"] == "@dev [2] please build it"
    assert content["m.mentions"]["user_ids"] == ["@sq_dev:squads.local"]
    assert content["m.relates_to"]["event_id"] == "$t1"
    dev = reg.bot("web", "dev")
    dev.access = "none"  # a bot in a sandbox, not the default yolo
    reg.save_bot(dev)
    roster = tools.members(dev)
    assert "@cap · captain · claude/claude · can run any command (no sandbox)" in roster
    assert "@dev · backend · codex/codex · can run commands in a sandbox (you)" in roster and "@maya" in roster


async def test_task_lifecycle(env):
    tools, reg, matrix, _ = env
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    out = await tools.task(cap, "Add a  login test", brief="In app/tests, please.", owner="@dev")
    task = reg.tasks("web")[0]
    assert out.startswith(f"Task #{task.id} opened (assigned, dev)") and task.thread == "$notice1"
    assert matrix.notices[0] == f"📋 **Task #{task.id}: Add a login test** · assigned · dev · by cap"
    brief = matrix.sent[0][2]
    assert brief["body"] == "@dev [3] In app/tests, please." and brief["m.relates_to"]["event_id"] == task.thread
    await tools.task(cap, "Another", brief="@dev please do this too.", owner="dev")  # no "@dev @dev"
    assert matrix.sent[-1][2]["body"] == "@dev [3] please do this too."
    await tools.task(cap, "A third", brief="@dev [1] just this.", owner="dev")  # its own budget counts
    assert matrix.sent[-1][2]["body"] == "@dev [1] just this."
    reg.db.execute("delete from tasks where title in ('Another', 'A third')")

    assert await tools.task_update(dev, task.id, "working") == f"Task #{task.id}: assigned → working."
    assert matrix.sent[-1][2]["body"] == f"#{task.id} → **working**"  # nobody is asked
    await tools.task_update(dev, task.id, "review", note="Added test_login.py; it passes.")
    assert matrix.sent[-1][0] == "@sq_dev:squads.local"
    assert matrix.sent[-1][2]["body"] == f"@cap #{task.id} → **review**: Added test_login.py; it passes."
    assert (task.thread, f"👀 **Task #{task.id}: Add a login test** · review · dev · by cap") in matrix.edits
    await tools.task_update(cap, task.id, "done", note="Merged.")
    assert matrix.sent[-1][2]["body"] == f"@dev #{task.id} → **done**: Merged."  # cap opened it: its note goes to the owner
    root = [text for event, text in matrix.edits if event == task.thread][-1]
    assert "done" in root and "Merged." in root
    assert "No open tasks" in tools.tasks(cap) and f"#{task.id} Add a login test · done" in tools.tasks(cap, all=True)


async def test_tool_errors(env):
    tools, reg, matrix, _ = env
    cap, dev_other = reg.bot("web", "cap"), reg.bot("other", "dev")
    with pytest.raises(Exception, match="isn't in this squad"):
        await tools.task(cap, "x", owner="ghost")
    await tools.task(cap, "x")
    task = reg.tasks("web")[0]
    with pytest.raises(Exception, match="No task"):
        await tools.task_update(dev_other, task.id, "done")  # another squad's task
    with pytest.raises(Exception, match="State must be"):
        await tools.task_update(cap, task.id, "finished")
    squad = reg.squad("web")
    squad.paused = "paused by you"
    reg.save_squad(squad)
    with pytest.raises(Exception, match="paused"):
        await tools.post(cap, "hi")


async def test_read_shows_ids_names_and_task_state(env):
    tools, reg, matrix, _ = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "Ship it")
    task = reg.tasks("web")[0]
    matrix.history = [
        {"event_id": "$u1", "sender": USER, "origin_server_ts": 0, "content": {"body": "hello"}},
        {"event_id": task.thread, "sender": "@squads:squads.local", "origin_server_ts": 0,
         "content": {"body": "old root text"}, "unsigned": {"m.relations": {"m.thread": {"count": 2}}}},
        {"event_id": "$b1", "sender": "@sq_dev:squads.local", "origin_server_ts": 0, "content": {"body": "hi"}},
    ]
    out = await tools.read(cap)
    assert "[$u1] " in out and "maya: hello" in out and "dev: hi" in out
    assert f"squads: 📋 task #{task.id} Ship it · open [thread, 2 replies]" in out


async def test_no_reply_is_not_posted_and_turns_know_their_task(env):
    tools, reg, matrix, tokenia = env
    router = tools.router
    await tools.task(reg.bot("web", "cap"), "Ship it", owner="dev")
    task = reg.tasks("web")[0]
    text = turn_input(reg.squad("web"), [Incoming("cap", "go", "", task.thread)],
                      task)
    assert f"thread {task.thread} of task #{task.id} Ship it · assigned · dev" in text

    async def no_reply(response):  # a preamble before NO_REPLY still means no reply
        return {"status": "completed", "output_text": f"I'll update the task.\n\n{NO_REPLY}"}
    tokenia.wait_turn = no_reply
    sent = len(matrix.sent)
    await router.on_message(msg("hi"))
    await settle(router)
    assert len(tokenia.inputs) == 1
    assert [c for _, _, c in matrix.sent[sent:]] == [  # no message: a 👍 on the user's, read
        {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$e1", "key": "👍"}}]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_mcp_over_http(env):
    tools, reg, matrix, tokenia = env
    await tools.router._ensure_session(reg.squad("web"), reg.bot("web", "cap"))
    token = token_of(tokenia, "sess-sq-cap@web")
    port = free_port()
    stop = asyncio.Event()
    server = asyncio.create_task(serve_app(build_app(tools, "127.0.0.1"), "127.0.0.1", port, stop))
    url = f"http://127.0.0.1:{port}/mcp"
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    async def rpc(http, method, params, auth=token, rid=1):
        h = dict(headers, **({"Authorization": f"Bearer {auth}"} if auth else {}))
        async with http.post(url, headers=h, data=json.dumps(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": params})) as r:
            return r.status, (await r.json(content_type=None) if r.status == 200 else None)

    try:
        async with aiohttp.ClientSession() as http:
            for _ in range(100):
                try:
                    status, _ = await rpc(http, "ping", {}, auth=None)
                    break
                except aiohttp.ClientConnectorError:
                    await asyncio.sleep(0.05)
            assert status == 401
            assert (await rpc(http, "tools/list", {}, auth="wrong"))[0] == 401
            status, init = await rpc(http, "initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"}})
            assert status == 200 and init["result"]["serverInfo"]["name"] == "squads"
            status, listed = await rpc(http, "tools/list", {}, rid=2)
            names = {t["name"] for t in listed["result"]["tools"]}
            assert names == {"members", "read", "post", "post_file", "share", "task", "task_update", "tasks", "wake", "wakes", "wake_cancel", "choose"}
            status, called = await rpc(http, "tools/call", {"name": "members", "arguments": {}}, rid=3)
            assert "@cap · captain" in called["result"]["content"][0]["text"]
            status, called = await rpc(http, "tools/call", {"name": "task_update",
                                                            "arguments": {"task_id": 99, "state": "done"}}, rid=4)
            assert called["result"]["content"][0]["text"].startswith("Error: No task #99")
            url = f"http://127.0.0.1:{port}/gate"  # Claude's permission tool, as Claude calls it
            status, listed = await rpc(http, "tools/list", {}, rid=5)
            assert {t["name"] for t in listed["result"]["tools"]} == {"approve"}
            call = asyncio.create_task(rpc(http, "tools/call", {"name": "approve", "arguments": {
                "tool_name": "Bash", "input": {"command": "make test"}, "tool_use_id": "toolu_9"}}, rid=6))
            for _ in range(100):
                await asyncio.sleep(0.02)
                if polls_sent(matrix):
                    break
            await vote(tools, last_poll_id(matrix), "a1")
            status, called = await call
            assert json.loads(called["result"]["content"][0]["text"]) == {
                "behavior": "allow", "updatedInput": {"command": "make test"}}
            assert "structuredContent" not in called["result"]  # Claude would read that instead, and fail
    finally:
        stop.set()
        await asyncio.wait_for(server, 5)


# crew tools, the board

async def test_task_board_is_pinned_and_kept_current(env):
    tools, reg, matrix, _ = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "First", owner="dev")
    board = reg.get("board:web")
    assert matrix.pinned == [board] and board in [f"$notice{i}" for i in range(1, 4)]
    await tools.task(cap, "Second")
    first, second = reg.tasks("web")
    await tools.task_update(cap, first.id, "done")
    text = [t for e, t in matrix.edits if e == board][-1]
    assert f"#{second.id} Second · open" in text and "First" not in text and "_1 done._" in text
    assert matrix.pinned == [board]  # pinned once


async def test_ask_answers_within_the_turn(env):
    tools, reg, matrix, tokenia = env
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    out = await tools.ask(cap, "@dev", "Which file handles login?")
    assert out.startswith("dev answers:") and "Which file handles login?" in out
    session, _, text, _ = tokenia.inputs[-1]
    assert session == "sess-sq-dev@web" and "private question from your captain cap" in text
    # Recorded in the squad room for the user, as notices: they wake nobody.
    (asker, room, question), (answerer, _, answer) = matrix.sent
    assert asker == "@sq_cap:squads.local" and room == ROOM and question["msgtype"] == "m.notice"
    assert question["body"].startswith("❓ Private question to @dev") and "Which file handles login?" in question["body"]
    assert answerer == "@sq_dev:squads.local" and answer["msgtype"] == "m.notice"
    assert answer["m.relates_to"]["event_id"] == "$sent1" and answer["body"] in out
    c = reg.conversations("web")[0]
    assert (c.kind, c.opener, c.thread, c.used, c.budget, c.state, c.by) == ("ask", "cap", "$sent1", 1, 1, "closed", "dev")
    assert reg.usage("2000-01-01")[0].turns == 1  # counted like any turn
    with pytest.raises(Exception, match="Only the squad's captain"):
        await tools.ask(dev, "cap", "hi")
    with pytest.raises(Exception, match="That's you"):
        await tools.ask(cap, "cap", "hi")
    with pytest.raises(Exception, match="isn't in this squad"):
        await tools.ask(cap, "ghost", "hi")


async def test_a_slow_ask_is_answered_in_the_room(env, monkeypatch):
    tools, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "ask_timeout", 0.05)
    tokenia.gate = asyncio.Event()
    out = await tools.ask(reg.bot("web", "cap"), "dev", "Review this, please")
    assert "still working on it" in out
    assert tools.members(reg.bot("web", "cap")).count("(busy)") == 1
    tokenia.gate.set()
    for _ in range(100):
        if matrix.sent[-1][0] == "@sq_dev:squads.local":
            break
        await asyncio.sleep(0.01)
    assert matrix.sent[-1][0] == "@sq_dev:squads.local"
    late = matrix.sent[-1][2]
    assert late["body"].startswith("@cap (the answer to your question)") and late["msgtype"] == "m.text"
    assert late["m.relates_to"]["event_id"] == "$sent1" and late["squads.bypass"]  # in the question's thread
    assert reg.conversations("web")[0].state == "closed"


async def test_assign_cancel_and_request_member(env):
    tools, reg, matrix, tokenia = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "Fix the header")
    task = reg.tasks("web")[0]
    assert (await tools.assign(cap, "dev", task.id, "Make it sticky.")).endswith("open → assigned. It reaches @dev.")
    task = reg.task(task.id)
    assert task.owner == "dev" and task.state == "assigned"
    assert matrix.sent[-1][2]["body"] == f"@dev #{task.id} → **assigned**: Make it sticky."

    tokenia.gate = asyncio.Event()  # dev's turn on the brief keeps running
    await tools.router.on_message(msg("@dev go", event_id="$g"))
    await asyncio.sleep(0.05)
    out = await tools.cancel(cap, "dev", reason="plan changed")
    assert out.startswith("Stopped dev's work") and tokenia.cancelled
    assert "cap stopped dev's work: plan changed" in matrix.notices[-1]
    assert (await tools.cancel(cap, "dev")).endswith("nothing to stop.")

    await tools.request_member(cap, 'dev" workspace="/home/you', "sneaky")
    assert 'role="dev workspace/home/you"' in matrix.alerts[-1]  # no quotes or =: one harmless value
    out = await tools.request_member(cap, "designer", "Nobody here does UI.")
    assert "Asked the user" in out
    assert "asks for a new bot: **designer**" in matrix.alerts[-1] and "`bot add web <name>" in matrix.alerts[-1]
    assert 'bot add web <name> agent=… role="designer"' in matrix.alerts[-1]


async def test_crew_endpoint_is_for_captains_only(env):
    tools, reg, matrix, tokenia = env
    for bot in ("cap", "dev"):
        await tools.router._ensure_session(reg.squad("web"), reg.bot("web", bot))
    cap, dev = token_of(tokenia, "sess-sq-cap@web"), token_of(tokenia, "sess-sq-dev@web")
    port, stop = free_port(), asyncio.Event()
    server = asyncio.create_task(serve_app(build_app(tools, "127.0.0.1"), "127.0.0.1", port, stop))
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    try:
        async with aiohttp.ClientSession() as http:
            for _ in range(100):
                try:
                    async with http.post(f"http://127.0.0.1:{port}/crew", data=body,
                                         headers=dict(headers, Authorization=f"Bearer {dev}")) as r:
                        assert r.status == 401  # a member's token doesn't open the crew tools
                    break
                except aiohttp.ClientConnectorError:
                    await asyncio.sleep(0.05)
            async with http.post(f"http://127.0.0.1:{port}/crew", data=body,
                                 headers=dict(headers, Authorization=f"Bearer {cap}")) as r:
                names = {t["name"] for t in (await r.json(content_type=None))["result"]["tools"]}
            assert names == {"ask", "assign", "cancel", "request_member", "squads", "request_liaison", "liaise"}
            async with http.post(f"http://127.0.0.1:{port}/mcp", data=body,
                                 headers=dict(headers, Authorization=f"Bearer {dev}")) as r:
                assert r.status == 200
    finally:
        stop.set()
        await asyncio.wait_for(server, 5)


async def test_parallel_tasks_make_one_board(env):
    """Two task calls at once make one board, pinned once."""
    tools, reg, matrix, _ = env
    cap = reg.bot("web", "cap")
    await asyncio.gather(tools.task(cap, "A"), tools.task(cap, "B"))
    assert len(matrix.pinned) == 1
    text = [t for e, t in matrix.edits if e == matrix.pinned[0]][-1]
    assert "A · open" in text and "B · open" in text


async def test_a_leaving_bot_gives_back_its_tasks(env):
    """C2: a bot removed from the squad: its unfinished tasks are open again."""
    tools, reg, matrix, _ = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "Mine", owner="dev")
    await tools.task(cap, "Done one", owner="dev")
    done = reg.tasks("web")[1]
    await tools.task_update(reg.bot("web", "dev"), done.id, "done")
    await tools.release_tasks("web", "dev")
    mine = reg.tasks("web")[0]
    assert (mine.state, mine.owner, mine.note) == ("open", None, "dev left the squad")
    assert reg.task(done.id).state == "done" and reg.task(done.id).owner == "dev"
    assert "dev left the squad, so task" in matrix.notices[-1]


async def test_an_abandoned_ask_is_answered_in_the_room(env, monkeypatch):
    """The captain's client gives up (its tool timeout); the answer still reaches the room."""
    monkeypatch.setattr(T, "disconnect_check", 0.05)
    tools, reg, matrix, tokenia = env
    await tools.router._ensure_session(reg.squad("web"), reg.bot("web", "cap"))
    token = token_of(tokenia, "sess-sq-cap@web")
    tokenia.gate = asyncio.Event()
    port, stop = free_port(), asyncio.Event()
    server = asyncio.create_task(serve_app(build_app(tools, "127.0.0.1"), "127.0.0.1", port, stop))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "ask", "arguments": {"bot": "dev", "prompt": "which file?"}}})
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Authorization": f"Bearer {token}"}
    try:
        async with aiohttp.ClientSession() as http:
            for _ in range(100):
                try:
                    async with http.post(f"http://127.0.0.1:{port}/crew", data=body, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=0.3)) as r:
                        await r.read()
                except aiohttp.ClientConnectorError:
                    await asyncio.sleep(0.05)
                    continue
                except TimeoutError:
                    break  # the client gave up, as a CLI's tool timeout would
        await asyncio.sleep(0.2)
        tokenia.gate.set()
        for _ in range(200):
            if matrix.sent and matrix.sent[-1][0] == "@sq_dev:squads.local":
                break
            await asyncio.sleep(0.01)
        assert matrix.sent[-1][0] == "@sq_dev:squads.local"
        assert matrix.sent[-1][2]["body"].startswith("@cap (the answer to your question)")
    finally:
        stop.set()
        await asyncio.wait_for(server, 5)


async def test_bots_read_only_their_own_threads(env):
    """Another bots' back-and-forth stays out of a bot's context: only its own threads are readable."""
    tools, reg, matrix, _ = env
    thread = [
        {"event_id": "$root", "sender": "@sq_cap:squads.local", "origin_server_ts": 0,
         "content": {"body": "@cur please look at the CSS"}},
        {"event_id": "$r1", "sender": "@sq_cur:squads.local", "origin_server_ts": 0, "content": {"body": "on it"}},
    ]
    matrix.history = thread
    dev, cur, cap = reg.bot("web", "dev"), reg.bot("web", "cur"), reg.bot("web", "cap")
    with pytest.raises(Exception, match="isn't yours"):
        await tools.read(dev, thread="$root")
    assert "on it" in await tools.read(cur, thread="$root")  # it posted there, and was named
    assert "on it" in await tools.read(cap, thread="$root")  # captains read every thread
    matrix.history = thread + [{"event_id": "$r2", "sender": USER, "origin_server_ts": 0,
                                "content": {"body": "@dev have a look too"}}]
    assert "have a look" in await tools.read(dev, thread="$root")  # named there now
    # a task's thread is its owner's
    await tools.task(cap, "Fix the API", owner="dev")
    task = reg.tasks("web")[0]
    matrix.history = [{"event_id": task.thread, "sender": "@squads:squads.local", "origin_server_ts": 0,
                       "content": {"body": "task"}}]
    assert "No messages" not in await tools.read(dev, thread=task.thread)


def test_wake_times():

    from squads_core.errors import WakeError
    from squads_core.wakes import parse_duration, parse_time, plan
    assert parse_duration("1h30m") == 5400 and parse_duration("20 m") == 1200 and parse_duration("1d") == 86400
    for bad in ("soon", "20", "5x"):
        with pytest.raises(WakeError):
            parse_duration(bad)
    noon = datetime(2026, 12, 14, 12, 0).timestamp()
    assert datetime.fromtimestamp(parse_time("15:00", noon)).hour == 15
    assert parse_time("09:00", noon) - noon == 21 * 3600  # past today: tomorrow's
    assert plan("20m", None, None, None, noon) == (noon + 1200, None, None)
    assert plan(None, None, "1h", "8h", noon) == (noon + 3600, 3600, noon + 8 * 3600)
    for args, why in (((None, None, None, None), "Say when"), (("1m", None, "1m", None), "at most every"),
                      (("40d", None, None, None), "30 days"), (("1m", None, None, "2h"), "recurring"),
                      ((None, "25:00", None, None), "time of day"), ((None, "12:75", None, None), "time of day"),
                      ((None, "2026-12-13 09:00", None, None), "passed already")):
        with pytest.raises(WakeError, match=why):
            plan(*args, now=noon)
    w = Wake(1, "web", "dev", "check", None, noon, 3600, noon + 7200, 0, "")
    assert next_due(w, noon + 10) == noon + 3600
    assert next_due(w, noon + 5 * 3600) is None  # past `until`
    w.until = None
    assert next_due(w, noon + 5 * 3600 + 5) == noon + 6 * 3600  # missed ones: once, then at its usual times
    w.every = None
    assert next_due(w, noon) is None


async def test_a_wake_gives_the_bot_a_turn_later(env):
    """The bot sets a wake, Squads starts its turn when it's due, with the note, in its thread."""
    import time
    tools, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    reply = tools.wake(dev, "check the build log in out/build.log", after="20m", thread="$th")
    assert reply.startswith("Set: #1 at ") and "in thread $th" in reply
    assert tools.router.fire_wakes() == 0  # not due yet
    tools.router.fire_wakes(time.time() + 1201)
    await settle(tools.router)
    session, _, text, _ = tokenia.inputs[-1]
    assert "⏰ Your wake #1 went off: check the build log in out/build.log" in text and "thread $th" in text
    assert reg.wakes() == []  # a one-time wake is done


async def test_recurring_wakes_and_who_may_cancel(env):
    import time
    tools, reg, matrix, tokenia = env
    dev, cap, cur = reg.bot("web", "dev"), reg.bot("web", "cap"), reg.bot("web", "cur")
    tools.wake(dev, "look at the queue", every="1h", until="3h")
    now = time.time()
    assert tools.router.fire_wakes(now + 3601) == 1
    assert reg.wakes()[0].fired == 1 and abs(reg.wakes()[0].due - (now + 7200)) < 5
    assert "#1 at" in tools.wakes(dev) and "every 1h" in tools.wakes(dev)
    with pytest.raises(Exception, match="only your own"):
        tools.wake_cancel(cur, 1)
    assert tools.wake_cancel(cap, 1) == "Cancelled wake #1 of dev."  # the captain may
    assert reg.wakes() == []


async def test_a_paused_squads_wakes_wait(env):
    import time
    tools, reg, matrix, tokenia = env
    tools.wake(reg.bot("web", "dev"), "follow up", after="1m")
    squad = reg.squad("web")
    squad.paused = "by the user"
    reg.save_squad(squad)
    assert tools.router.fire_wakes(time.time() + 120) == 0 and len(reg.wakes()) == 1
    now = time.time()
    reg.db.execute("update wakes set due = ?", (now - 60,))  # overdue while it's paused:
    assert tools.router._next_look(now) == 30.0  # the wake loop doesn't look every second for it
    squad.paused = None
    reg.save_squad(squad)
    assert tools.router.fire_wakes(time.time() + 120) == 1


def poll_ends(matrix):
    return [c for who, room, c in matrix.sent if "org.matrix.msc3381.poll.end" in c]


async def test_choose_asks_the_user_with_a_poll(env):
    """The bot's question is a poll in the room, as the bot; only the user's vote answers it."""
    tools, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    asking = asyncio.create_task(tools.choose(dev, "Which database?", ["Postgres", "SQLite"], thread="$th"))
    await asyncio.sleep(0.01)
    (who, poll), = polls_sent(matrix)
    start = poll["org.matrix.msc3381.poll.start"]
    assert who == dev.mxid and start["question"]["org.matrix.msc1767.text"] == "Which database?"
    assert [a["org.matrix.msc1767.text"] for a in start["answers"]] == ["Postgres", "SQLite"]
    assert start["max_selections"] == 1 and poll["m.relates_to"]["event_id"] == "$th"
    await vote(tools, last_poll_id(matrix), "a2", sender="@sq_cap:squads.local")  # a bot can't answer
    assert not asking.done()
    await vote(tools, last_poll_id(matrix), "a2")
    assert await asking == "The user chose: SQLite"
    assert poll_ends(matrix)[-1]["org.matrix.msc1767.text"] == "Answered: SQLite"
    assert reg.keys("poll:") == []


async def test_a_late_answer_reaches_the_bot_as_a_message(env, monkeypatch):
    tools, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "choose_wait", 0.01)
    reply = await tools.choose(reg.bot("web", "dev"), "Ship it today?", ["Yes", "No"])
    assert reply.startswith("No answer in 0 minutes") and reg.keys("poll:")
    await vote(tools, last_poll_id(matrix), "a1")
    await settle(tools.router)
    assert tokenia.inputs[-1][0] == "sess-sq-dev@web" and '(your question "Ship it today?") Yes' in tokenia.inputs[-1][2]


async def test_answering_a_poll_in_your_own_words(env):
    tools, reg, matrix, tokenia = env
    asking = asyncio.create_task(tools.choose(reg.bot("web", "dev"), "Which port?", ["8080", "8081"]))
    await asyncio.sleep(0.01)
    poll = last_poll_id(matrix)
    from mautrix.types import MessageEvent
    reply = MessageEvent.deserialize({"type": "m.room.message", "room_id": ROOM, "event_id": "$r", "sender": USER,
                                      "origin_server_ts": 1, "content": {"msgtype": "m.text", "body": "9000, please",
                                      "m.relates_to": {"m.in_reply_to": {"event_id": poll}}}})
    await tools.router.on_message(reply)
    assert await asking == "The user answered in their own words: 9000, please"
    await settle(tools.router)
    assert tokenia.inputs == []  # it answered the poll; it isn't a message to the bots too


async def test_claude_approvals_are_polls(env, monkeypatch):
    """Claude's permission prompts come to Squads' gate tool and become Allow/Deny polls."""
    tools, reg, matrix, tokenia = env
    cap = reg.bot("web", "cap")
    asking = asyncio.create_task(tools.approve(cap, "Bash", {"command": "python3 -c 'print(1)'"}))
    await asyncio.sleep(0.01)
    start = polls_sent(matrix)[-1][1]["org.matrix.msc3381.poll.start"]
    assert start["question"]["org.matrix.msc1767.text"] == "May I run this command?\npython3 -c 'print(1)'"
    await vote(tools, last_poll_id(matrix), "a1")
    assert json.loads(await asking) == {"behavior": "allow", "updatedInput": {"command": "python3 -c 'print(1)'"}}

    monkeypatch.setattr(T, "approve_wait", 0.01)
    answer = json.loads(await tools.approve(cap, "Write", {"file_path": "/etc/x"}))
    assert answer["behavior"] == "deny" and "No answer" in answer["message"]
    assert poll_ends(matrix)[-1]["org.matrix.msc1767.text"] == "No answer in time: not allowed."
    await vote(tools, last_poll_id(matrix), "a1")  # too late: nothing is allowed after the fact
    assert reg.keys("poll:") == []


async def test_claudes_questions_are_polls(env):
    tools, reg, matrix, tokenia = env
    question = {"question": "Which color?", "header": "Color", "multiSelect": False,
                "options": [{"label": "Red", "description": "warm"}, {"label": "Blue", "description": "cool"}]}
    asking = asyncio.create_task(tools.approve(reg.bot("web", "cap"), "AskUserQuestion", {"questions": [question]}))
    await asyncio.sleep(0.01)
    start = polls_sent(matrix)[-1][1]["org.matrix.msc3381.poll.start"]
    assert [a["org.matrix.msc1767.text"] for a in start["answers"]] == ["Red — warm", "Blue — cool"]
    await vote(tools, last_poll_id(matrix), "a2")
    assert json.loads(await asking) == {"behavior": "allow", "updatedInput": {
        "questions": [question], "answers": {"Which color?": "Blue"}}}


async def test_votes_reach_the_polls_from_matrix():
    """Votes are their own event type, not messages: Matrix hands them to the polls."""
    from types import SimpleNamespace

    from mautrix.types import Event

    from squads_core.matrix import Matrix
    got = []

    async def on_vote(event):
        got.append(event)
    stub = SimpleNamespace(on_poll_vote=on_vote, on_room_message=None)
    for kind in ("org.matrix.msc3381.poll.response", "m.poll.response"):
        evt = Event.deserialize({"type": kind, "room_id": ROOM, "event_id": "$v", "sender": USER,
                                 "origin_server_ts": 1, "content": {
                                     "m.relates_to": {"rel_type": "m.reference", "event_id": "$p"},
                                     kind: {"answers": ["a1"]}}})
        await Matrix._on_event(stub, evt)
    assert [e["type"] for e in got] == ["org.matrix.msc3381.poll.response", "m.poll.response"]


async def test_deletions_reach_the_router_from_matrix():
    from types import SimpleNamespace

    from mautrix.types import Event

    from squads_core.matrix import Matrix
    got = []

    async def on_redaction(room, sender, event):
        got.append((room, sender, event))
    stub = SimpleNamespace(on_poll_vote=None, on_room_message=None, on_redaction=on_redaction)
    evt = Event.deserialize({"type": "m.room.redaction", "room_id": ROOM, "event_id": "$r", "sender": USER,
                             "origin_server_ts": 1, "redacts": "$f1", "content": {"redacts": "$f1"}})
    await Matrix._on_event(stub, evt)
    assert got == [(ROOM, USER, "$f1")]


async def test_a_poll_with_several_answers_waits_for_the_last_click(env, monkeypatch):
    """Element sends a vote per click (one option each): a `multi` poll takes the last one after a pause,
    and a reply with numbers picks several."""
    tools, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "multi_settle", 0.05)
    dev = reg.bot("web", "dev")
    asking = asyncio.create_task(tools.choose(dev, "Which targets?", ["linux", "mac", "win"], multi=True))
    await asyncio.sleep(0.01)
    start = polls_sent(matrix)[-1][1]["org.matrix.msc3381.poll.start"]
    assert "Reply to this poll with their numbers" in start["question"]["org.matrix.msc1767.text"]
    await vote(tools, last_poll_id(matrix), "a1")
    await asyncio.sleep(0.01)
    assert not asking.done()  # not on the first click
    await tools.router.polls.on_vote({"type": "m.poll.response", "sender": USER, "event_id": "$v2", "content": {
        "m.relates_to": {"rel_type": "m.reference", "event_id": last_poll_id(matrix)},
        "m.selections": ["a1", "a2"]}})  # the stable form, from a client that takes several
    assert await asking == "The user chose: linux, mac"

    asking = asyncio.create_task(tools.choose(dev, "Which targets?", ["linux", "mac", "win"], multi=True))
    await asyncio.sleep(0.01)
    await vote(tools, last_poll_id(matrix), "a1")
    assert await tools.router.polls.on_reply(last_poll_id(matrix), USER, "1, 3", "$r")  # replied before the pause
    assert await asking == "The user chose: linux, win"
    await asyncio.sleep(0.1)
    assert poll_ends(matrix)[-1]["org.matrix.msc1767.text"] == "Answered: linux, win"  # the vote didn't follow


async def test_a_question_to_answer_in_words_ignores_votes(env):
    tools, reg, matrix, tokenia = env
    question = {"question": "What name?", "options": []}
    asking = asyncio.create_task(tools.approve(reg.bot("web", "cap"), "AskUserQuestion", {"questions": [question]}))
    await asyncio.sleep(0.01)
    poll = last_poll_id(matrix)
    await vote(tools, poll, "a1")  # the hint, clicked: not an answer
    await asyncio.sleep(0.01)
    assert not asking.done()
    assert await tools.router.polls.on_reply(poll, USER, "3", "$r")  # a number here is their answer
    assert json.loads(await asking)["updatedInput"]["answers"] == {"What name?": "3"}


async def test_an_approval_squads_cant_post_is_a_clear_no(env):
    tools, reg, matrix, tokenia = env
    from squads_core.tools import build_gate_server

    async def refuse(*args, **kwargs):
        raise RuntimeError("the homeserver refused the poll")
    from types import SimpleNamespace
    tools.router.polls.ask = refuse
    server = build_gate_server(tools)
    cap = reg.bot("web", "cap")
    reg.bot_by_token = lambda token: cap if token == "t" else None
    ctx = SimpleNamespace(headers={"authorization": "Bearer t"}, request_context=None)
    approve = server._tool_manager.get_tool("approve").fn
    answer = json.loads(await approve(ctx, "Bash", {"command": "ls"}))
    assert answer["behavior"] == "deny" and "homeserver refused" in answer["message"]


def test_numbers_in_a_reply_to_a_poll():
    """A reply of numbers picks options by place, unless the options are numbers themselves; a long
    reply is words, and costs nothing to read."""
    import time

    from squads_core.polls import picked
    targets = {"kind": "choose", "answers": {"a1": "linux", "a2": "mac", "a3": "win"}, "multi": True}
    assert picked(targets, " 1 and 3. ") == ["linux", "win"] and picked(targets, "mac") == ["mac"]
    assert picked(targets, "4") is None and picked(targets, "yes, 1") is None
    workers = {"kind": "choose", "answers": {"a1": "1", "a2": "2", "a3": "4", "a4": "8"}, "multi": False}
    assert picked(workers, "4") == ["4"] and picked(workers, "3") is None  # "3": their words, as they are
    start = time.perf_counter()
    assert picked(targets, "1" + " " * 60_000 + "x") is None
    assert picked(targets, "1" + " 1" * 40 + "x") is None
    assert time.perf_counter() - start < 0.05


def inputs_of(tokenia, session):
    return [text for s, _, text, _ in tokenia.inputs if s == session]


# the page's Cancel

async def test_a_task_cancelled_on_the_page_reaches_its_owner_and_stays_cancelled(env):
    tools, reg, matrix, tokenia = env
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    await tools.task(cap, "Build the API", brief="the users endpoint", owner="dev")
    task = reg.tasks("web")[0]
    await tools.router.on_message(echo(matrix, event_id="$brief"))  # the brief opens the thread's conversation
    await settle(tools.router)
    assert reg.conversation_in(task.thread).state == "open"
    before = len(inputs_of(tokenia, "sess-sq-dev@web"))

    text = await tools.user_task("web", task.id, "cancel")
    await settle(tools.router)
    assert text.startswith(f"✖️ maya cancelled task #{task.id}.")
    assert reg.conversation_in(task.thread).state == "closed"  # its conversation ends with it
    told = inputs_of(tokenia, "sess-sq-dev@web")[before:]
    assert told and f"maya cancelled task #{task.id} (Build the API): stop working on it." in told[-1]
    with pytest.raises(ToolError, match=f"Task #{task.id} was cancelled by maya"):
        await tools.task_update(dev, task.id, "done", note="finished anyway")
    assert reg.task(task.id).state == "cancelled"


# a thread from another room

async def test_a_thread_of_another_room_is_refused(env, tmp_path):
    tools, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    theirs = reg.add_task("other", "Their task", "dev")  # another squad's task thread
    theirs.thread = "$theirs"
    reg.update_task(theirs)
    sent = len(matrix.sent)
    with pytest.raises(ToolError, match=r"Thread \$theirs is in another room, and this goes to the squad room"):
        await tools.post(dev, "an update", thread="$theirs")
    with pytest.raises(ToolError, match="another room"):
        await tools.choose(dev, "Which?", ["a", "b"], thread="$theirs")
    with pytest.raises(ToolError, match="another room"):
        tools.wake(dev, "look again", after="10m", thread="$theirs")
    dev.workspace = str(tmp_path)
    (tmp_path / "chart.png").write_bytes(b"PNG")
    with pytest.raises(ToolError, match="another room"):
        await tools.post_file(dev, "chart.png", thread="$theirs")
    assert len(matrix.sent) == sent and not reg.wakes()
    # its own squad's threads, and threads Squads knows nothing about, are fine
    mine = reg.add_task("web", "Ours", "cap", "dev")
    mine.thread = "$ours"
    reg.update_task(mine)
    assert (await tools.post(dev, "an update", thread="$ours")).startswith("Posted")
    assert (await tools.post(dev, "an update", thread="$unknown")).startswith("Posted")


# blocked tasks on Needs you

async def test_blocked_tasks_are_on_needs_you_whoever_opened_them(env):
    tools, reg, matrix, tokenia = env
    attention = Attention(tools.config, reg, matrix, tools.router, tools)
    owned = reg.add_task("web", "Deploy", "cap", "dev")
    owned.state, owned.note = "blocked", "needs the server's SSH key"
    reg.update_task(owned)
    loose = reg.add_task("web", "Pick a font", "cap")
    loose.state = "blocked"
    reg.update_task(loose)
    review = reg.add_task("web", "Tidy the CSS", "cap", "dev")  # waits on cap, not the user
    review.state = "review"
    reg.update_task(review)
    items = attention.items(USER)
    assert [(i.kind, i.text) for i in items] == [
        ("blocked", f"⛔ **dev** is blocked on task #{owned.id} in **web** (Deploy): needs the server's SSH key"),
        ("blocked", f"⛔ Task #{loose.id} in **web** (Pick a font) is blocked: no reason given")]


# post_file says where it posted

async def test_post_file_says_it_posted_in_the_direct_chat(env, tmp_path):
    tools, reg, matrix, tokenia = env
    reg.set_dm_room("web", "dev", "!dm:x")
    dev = reg.bot("web", "dev")
    dev.workspace = str(tmp_path)
    (tmp_path / "chart.png").write_bytes(b"PNG")
    reg.add_turn(Turn(response="r1", squad="web", bot="dev", room_id="!dm:x", started_at=now()))
    out = await tools.post_file(dev, "chart.png")
    assert matrix.sent[-1][1] == "!dm:x" and out.endswith("in your chat with the user.")
    reg.db.execute("delete from turns")  # no turn: the squad room
    assert (await tools.post_file(dev, "chart.png")).endswith("in the squad room.")


# polls of a bot or squad that's gone

async def test_a_gone_bots_polls_are_dropped(env, monkeypatch):
    tools, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "choose_wait", 0.01)
    attention = Attention(tools.config, reg, matrix, tools.router, tools)
    polls = tools.router.polls
    await tools.choose(reg.bot("web", "dev"), "Ship it?", ["Yes", "No"])
    first = last_poll_id(matrix)
    await tools.choose(reg.bot("web", "cur"), "Which color?", ["Red", "Blue"])
    second = last_poll_id(matrix)
    assert set(polls.open_polls()) == {first, second}

    reg.delete_bot("web", "dev")  # removed: its poll goes, and a vote on it reaches nobody
    assert set(polls.open_polls()) == {second} and not reg.get(f"poll:{first}")
    sent = len(tokenia.inputs)
    await vote(tools, first, "a1")
    await settle(tools.router)
    assert len(tokenia.inputs) == sent

    # cur is removed and made again under its name: the new cur doesn't inherit the old one's poll
    reg.delete_bot("web", "cur")
    later = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 5))
    reg.save_bot(Bot(squad="web", name="cur", mxid="@sq_cur:squads.local", agent="cursor", model="cursor",
                     created_at=later))
    assert [i for i in attention.items(USER) if i.kind == "question"] == []
    assert not reg.keys("poll:")


async def test_a_deleted_squads_polls_are_dropped(env, monkeypatch):
    tools, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "choose_wait", 0.01)
    await tools.choose(reg.bot("other", "dev"), "Ship it?", ["Yes", "No"])
    assert tools.router.polls.open_polls()
    reg.delete_squad("other")
    reg.save_squad(Squad(name="other", room_id="!other2:x", space_id="!s3:x",
                             created_at=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 5))))
    reg.save_bot(Bot(squad="other", name="dev", mxid="@sq_other_dev:squads.local", agent="codex", model="codex"))
    assert tools.router.polls.open_polls() == {} and not reg.keys("poll:")
