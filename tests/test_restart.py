"""What outlives a restart, Squads stopping, or Tokenia going away; and messages sent into a turn
just as it ends."""

import asyncio
import json
import time

import aiohttp
import pytest

from squads_core import conversations as talk
from squads_core.errors import TokeniaError, ToolError
from squads_core.keys import QUEUES, STEERED_IN
from squads_core.messages import AGAIN_NOTE, Incoming
from squads_core.router import Router
from squads_core.tokenia import TokeniaClient
from squads_core.tuning import T

from fakes import ROOM, FakeMatrix, one_tokenia
from helpers import briefly, cut, echo, end_hold, held_turns, make_router, msg, settle, wait_for


@pytest.fixture
def env(tmp_path):
    return make_router(tmp_path)


# a message waiting out a usage limit outlives a restart, and the hold still applies

async def test_a_message_waiting_out_a_limit_outlives_a_restart(env):
    router, reg, matrix, tokenia = env
    web = reg.squad("web")
    web.limits = {"on_limit": "continue"}
    reg.save_squad(web)
    tokenia.results = [cut("usage_limited", vendor="claude", resets_at=time.time() + 3600)]
    await router.on_message(msg("@qa test the login", event_id="$l1"))
    await settle(router)
    assert len(tokenia.inputs) == 1 and router.workers[("web", "qa")].waiting
    await router.close()
    [kept] = json.loads(reg.get(QUEUES))
    assert (kept["event_id"], kept["again"]) == ("$l1", "limit")

    router2 = Router(router.config, reg, matrix, one_tokenia(router.config, tokenia))
    await router2.resume()
    await settle(router2)
    assert len(tokenia.inputs) == 1 and "until" in router2.workers[("web", "qa")].waiting  # still on hold
    end_hold(router2, "claude")
    await wait_for(lambda: len(tokenia.inputs) == 2)
    assert AGAIN_NOTE["limit"] in tokenia.inputs[1][2] and tokenia.inputs[1][2].endswith("maya: @qa test the login")
    await settle(router2)


# shutdown: nothing starts, and a second close adds to what was kept (see also test_conversations)

async def test_nothing_starts_once_squads_stops(env):
    router, reg, matrix, tokenia = env
    await router.close()
    with pytest.raises(ToolError, match="stopping"):
        await router.ask("web", "dev", "cap", "which file?", 5)
    router.deliver("web", "dev", Incoming("maya", "hello", "$h", None, from_user=True))
    await briefly()
    assert tokenia.inputs == [] and [m["event_id"] for m in json.loads(reg.get(QUEUES))] == ["$h"]
    router.deliver("web", "dev", Incoming("maya", "hello", "$h", None, from_user=True))  # the same again
    assert len(json.loads(reg.get(QUEUES))) == 1


# a message sent in as the turn ends: what Tokenia took is what's sent again, never twice

async def test_only_messages_tokenia_took_count_as_sent_in(tmp_path):
    router, reg, matrix, tokenia = make_router(tmp_path, matrix=FakeMatrix())
    tokenia.steerable = True
    end = held_turns(tokenia)
    tokenia.results = [{"status": "completed", "output_text": "done", "undelivered_input": 1}]
    taken = tokenia.send_input

    async def send_input(response, text):
        if "port 9001" in text:  # in flight as the turn ends: refused, the turn being over
            end(response)
            await wait_for(lambda: not reg.running_turns("web", "dev"))
            await briefly()
            return False
        return await taken(response, text)
    tokenia.send_input = send_input
    await router.on_message(msg("@dev build the API", event_id="$r1"))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    await router.on_message(msg("@dev use port 9000", event_id="$r2"))  # taken, never read
    await router.on_message(msg("@dev no, port 9001", event_id="$r3"))
    await wait_for(lambda: len(tokenia.inputs) == 2)
    second = tokenia.inputs[1][2]
    assert "use port 9000" in second and "no, port 9001" in second  # each once, none lost
    assert second.count("port 9001") == 1
    end("resp2")
    await settle(router)
    assert len(tokenia.inputs) == 2 and router._steered == {} and router._sends == {}


# a captain's `ask` over a restart: its record stays open, and the answer goes to its thread

async def test_an_ask_answered_after_a_restart_goes_to_its_thread(env):
    router, reg, matrix, tokenia = env
    tokenia.gate = asyncio.Event()
    asking = asyncio.create_task(router.ask("web", "dev", "cap", "which file?", 30))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    record = next(c for c in reg.conversations("web") if c.kind == "ask")
    await router.close()
    with pytest.raises(ToolError):
        await asking
    assert reg.conversation(record.id).state == "open"  # not "no answer: stopped": it's still running

    router2 = Router(router.config, reg, matrix, one_tokenia(router.config, tokenia))
    await router2.resume()
    tokenia.gate.set()
    await wait_for(lambda: reg.conversation(record.id).state == "closed")
    content = matrix.sent[-1][2]
    assert content["body"].startswith("@cap (the answer to your question)") and content.get(talk.BYPASS)
    assert content["m.relates_to"]["event_id"] == record.thread
    assert reg.conversation(record.id).by == "dev"
    await router2.on_message(echo(matrix, event_id="$late"))
    assert len(reg.conversations("web")) == 1  # it opened no conversation


# what was sent into a running turn outlives a restart

async def test_messages_sent_in_outlive_a_restart(env):
    router, reg, matrix, tokenia = env
    tokenia.steerable = True
    tokenia.gate = asyncio.Event()
    await router.on_message(msg("@dev build the API", event_id="$s1"))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    await router.on_message(msg("@dev use port 9000", event_id="$s2"))
    assert [m["event_id"] for m in json.loads(reg.get(STEERED_IN + "resp1"))] == ["$s2"]
    await router.close()
    assert reg.get(STEERED_IN + "resp1") is not None  # the turn goes on: kept

    reg.set(STEERED_IN + "gone", "[]")  # a turn that ended while Squads was down
    tokenia.results = [cut("interrupted")]
    router2 = Router(router.config, reg, matrix, one_tokenia(router.config, tokenia))
    await router2.resume()
    assert reg.get(STEERED_IN + "gone") is None
    tokenia.gate.set()
    await wait_for(lambda: len(tokenia.inputs) == 2)
    assert "use port 9000" in tokenia.inputs[1][2]  # cut off: sent again with the carry-on
    await settle(router2)
    assert reg.get(STEERED_IN + "resp1") is None and router2._steered == {}


# Tokenia down while a session is set up: the batch waits and tries again

async def test_a_session_set_up_while_tokenia_is_down_waits(env, monkeypatch):
    router, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "start_retry", 0.01)
    real, fails = tokenia.create_session, [aiohttp.ClientConnectionError("refused"), TokeniaError(502, "bad gateway")]

    async def create_session(*args, **kwargs):
        if fails:
            raise fails.pop(0)
        return await real(*args, **kwargs)
    tokenia.create_session = create_session
    await router.on_message(msg("@dev build it", event_id="$t1"))
    await wait_for(lambda: len(tokenia.inputs) == 1)
    await settle(router)
    assert tokenia.inputs[0][2].endswith("maya: @dev build it")
    assert not any("failed" in (c.get("body") or "") for _, _, c in matrix.sent)

    async def refused(*args, **kwargs):
        raise TokeniaError(400, "bad workspace")
    tokenia.create_session = refused  # not Tokenia being down: fails at once, as before
    await router.on_message(msg("@qa test it", event_id="$t2"))
    await settle(router)
    assert "My turn failed" in matrix.sent[-1][2]["body"]


async def test_whether_a_session_is_held_when_tokenia_cant_say(monkeypatch):
    client = TokeniaClient("http://x")

    async def down(method, path, body=None):
        raise aiohttp.ClientConnectionError("refused")
    monkeypatch.setattr(client, "_call", down)
    assert await client.in_terminal("s") is None

    async def failing(method, path, body=None):
        raise TokeniaError(503, "restarting")
    monkeypatch.setattr(client, "_call", failing)
    assert await client.in_terminal("s") is None

    async def gone(method, path, body=None):
        raise TokeniaError(404, "no session")
    monkeypatch.setattr(client, "_call", gone)
    assert await client.in_terminal("s") is False


async def test_a_bot_in_a_terminal_stays_waiting_while_tokenia_cant_say(env, monkeypatch):
    router, reg, matrix, tokenia = env
    monkeypatch.setattr(T, "back_check", 0.01)

    async def unknown(session):
        return None
    tokenia.in_terminal = unknown
    router._set_in_terminal(("web", "dev"), True)
    waiting = asyncio.create_task(router._until_terminal_closed(("web", "dev"), "sess"))
    await asyncio.sleep(0.05)
    assert not waiting.done() and ("web", "dev") in router.in_terminal
    waiting.cancel()


# Squads stopping lets a compaction finish

async def test_stopping_squads_doesnt_cancel_a_compaction(env):
    router, reg, matrix, tokenia = env
    await router._ensure_session(reg.squad("web"), reg.bot("web", "dev"))
    gate = asyncio.Event()

    async def wait_turn(response):
        await gate.wait()
        return {"status": "completed", "usage": {}}
    tokenia.wait_turn = wait_turn
    router.compact(reg.squad("web"), reg.bot("web", "dev"))
    await wait_for(lambda: tokenia.compacts)
    await router.close()
    await briefly()
    assert tokenia.cancelled == []


# a message sent in as the turn ends leaves no stale place behind

async def test_a_steer_landing_as_the_turn_ends_leaves_no_place(env):
    router, reg, matrix, tokenia = env
    tokenia.steerable = True
    end = held_turns(tokenia)
    taken = tokenia.send_input

    async def send_input(response, text):  # taken, but the turn ends before the call returns
        end(response)
        await wait_for(lambda: not reg.running_turns("web", "dev"))
        await briefly()
        return await taken(response, text)
    tokenia.send_input = send_input
    await router.on_message(msg("@dev build the API", event_id="$p1"))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    await router._post("web", "dev", ROOM, "$t", None, "@qa [1] the form?")
    await router.on_message(msg("@dev and the form?", thread="$t", event_id="$p2"))
    await briefly()
    assert ("web", "dev") not in router._for_user or (ROOM, "$t") not in router._for_user[("web", "dev")]
    for r in ("resp2", "resp3"):
        end(r)
    await settle(router)


# an ask's turn forgets what was kept about it

async def test_an_asks_turn_forgets_who_was_told_to_wait(env):
    router, reg, matrix, tokenia = env
    tokenia.gate = asyncio.Event()
    asking = asyncio.create_task(router.ask("web", "dev", "cap", "which file?", 30))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    await router.on_message(msg("@dev a quick one", event_id="$w1"))
    assert router._told_waiting
    tokenia.gate.set()
    await asking
    await settle(router)
    assert router._told_waiting == set()
