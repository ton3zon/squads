"""Direct chats: each bot's own chat with the user, where no @ is needed."""

import asyncio
import time
from datetime import datetime

import pytest
from mautrix.types import MessageEvent

from squads_core.config import Config
from squads_core.documents import Documents
from squads_core.errors import ToolError
from squads_core.messages import Incoming
from squads_core.registry import Bot, Registry, Squad, Turn, now
from squads_core.router import Router
from squads_core.service import Squads
from squads_core.tools import SquadTools

from fakes import CATALOG, ROOM, USER, FakeMatrix, FakeSessions, FakeTokenia, SquadMatrix, one_tokenia
from helpers import posted, settle

DEV_CHAT = "!dev-chat:squads.local"
QA_CHAT = "!qa-chat:squads.local"


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    for name, extra in (("cap", {"captain": True}), ("dev", {}), ("qa", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent="codex", model="codex",
                         **extra))
    reg.set_dm_room("web", "dev", DEV_CHAT)
    reg.set_dm_room("web", "qa", QA_CHAT)
    matrix, tokenia = FakeMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    router.documents = tools.documents = Documents(config, reg, matrix, router)
    return router, reg, matrix, tokenia, tools


def said(body, room=DEV_CHAT, sender=USER, event_id="$d1", mentions=None, thread=None):
    content = {"msgtype": "m.text", "body": body}
    if mentions is not None:
        content["m.mentions"] = {"user_ids": mentions}
    if thread:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread}
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": room, "event_id": event_id,
                                     "sender": sender, "origin_server_ts": 1, "content": content})


async def test_a_message_in_a_direct_chat_goes_to_its_bot(env):
    router, reg, matrix, tokenia, tools = env
    await router.on_message(said("how is the login page going?"))
    await settle(router)
    session, _, text, _ = tokenia.inputs[-1]
    assert session == reg.bot("web", "dev").session
    assert text.startswith("[Squads · squad web, your direct chat with maya (private: no other bot sees it)")
    assert ("@sq_dev:squads.local", DEV_CHAT, "answer to [maya: how is the login page going?]") in posted(matrix)
    assert reg.recent_turns("web", 1)[0].room_id == DEV_CHAT

    # naming another bot there still reaches only this one, and says so once
    await router.on_message(said("@qa what do you think?", event_id="$d2", mentions=["@sq_qa:squads.local"]))
    await router.on_message(said("@qa and now?", event_id="$d3", mentions=["@sq_qa:squads.local"]))
    await settle(router)
    assert {s for s, *_ in tokenia.inputs} == {reg.bot("web", "dev").session}
    assert [n for n in matrix.notices if "This is dev's chat" in n] == [
        "This is dev's chat: only dev reads it. To ask @qa, write in the squad room or in their own chat."]

    await router.on_message(said("ignored", sender="@sq_dev:squads.local", event_id="$d4"))  # its own
    await router.on_message(said("hi", sender="@eve:squads.local", event_id="$d5"))  # nobody else
    await settle(router)
    assert len(tokenia.inputs) == 2  # the two @qa messages went together


async def test_the_squad_room_and_a_direct_chat_are_answered_apart(env):
    router, reg, matrix, tokenia, tools = env
    router.deliver("web", "dev", Incoming("maya", "in the room", "$r1", None, from_user=True))
    router.deliver("web", "dev", Incoming("maya", "in the chat", "$c1", None, from_user=True, room=DEV_CHAT))
    await settle(router)
    assert len(tokenia.inputs) == 2  # two turns, not one
    rooms = {body: room for _, room, body in posted(matrix)}
    assert rooms["answer to [maya: in the room]"] == ROOM and rooms["answer to [maya: in the chat]"] == DEV_CHAT


async def test_a_message_steers_only_a_turn_in_the_same_room(env):
    router, reg, matrix, tokenia, tools = env
    tokenia.steerable = True
    reg.add_turn(Turn(response="resp-room", squad="web", bot="dev", room_id=ROOM, started_at=now()))
    squad = reg.squad("web")
    assert not await router._steer(squad, "dev", Incoming("maya", "x", "$c1", None, from_user=True, room=DEV_CHAT))
    reg.finish_turn("resp-room", "completed")
    reg.add_turn(Turn(response="resp-chat", squad="web", bot="dev", room_id=DEV_CHAT, started_at=now()))
    assert await router._steer(squad, "dev", Incoming("maya", "y", "$c2", None, from_user=True, room=DEV_CHAT))
    assert tokenia.steered[-1][0] == "resp-chat"
    assert matrix.sent[-1][1] == DEV_CHAT  # its 👀 goes on the message, where it was sent


async def test_tools_post_where_the_turn_answers(env):
    router, reg, matrix, tokenia, tools = env
    dev = reg.bot("web", "dev")
    reg.add_turn(Turn(response="resp1", squad="web", bot="dev", room_id=DEV_CHAT, started_at=now()))
    assert (await tools.post(dev, "working on it")).endswith("in your chat with the user.")
    assert matrix.sent[-1][1] == DEV_CHAT
    await tools.post(dev, "@qa can you check the form?", room="squad", replies=1)
    assert matrix.sent[-1][1] == ROOM
    await tools.post(dev, "in the task", thread="$task-thread")  # a thread of the squad room
    assert matrix.sent[-1][1] == ROOM
    with pytest.raises(ToolError, match='"squad" or "direct"'):
        await tools.post(dev, "x", room="elsewhere")

    tools.wake(dev, "check the build", after="10m")
    wake = reg.wakes("web", "dev")[0]
    assert wake.room == DEV_CHAT
    await tools.share(dev, "Plan", "# Plan\n\nSteps.")
    doc = reg.docs("web")[0]
    assert doc.room == DEV_CHAT and matrix.sent[-1][1] == DEV_CHAT
    await tools.documents.comment(doc, "maya", "Fine.")
    assert router.workers[("web", "dev")].pending[-1].room == DEV_CHAT  # the comment, there too

    reg.finish_turn("resp1", "completed")  # a turn in the squad room now: "direct" reports back
    reg.add_turn(Turn(response="resp2", squad="web", bot="dev", room_id=ROOM, started_at=now()))
    await tools.post(dev, "qa says the form is fine", room="direct")
    assert matrix.sent[-1][1] == DEV_CHAT
    with pytest.raises(ToolError, match="no direct chat"):
        await tools.post(reg.bot("web", "cap"), "x", room="direct")


async def test_a_wake_goes_off_in_its_chat(env):
    router, reg, matrix, tokenia, tools = env
    reg.add_wake("web", "dev", "check the build", None, time.time() - 1, room=DEV_CHAT)
    reg.add_wake("web", "qa", "old chat", None, time.time() - 1, room="!closed:x")  # its chat is gone
    assert router.fire_wakes() == 2
    assert router.workers[("web", "dev")].pending[0].room == DEV_CHAT
    assert router.workers[("web", "qa")].pending[0].room is None  # the squad room, then


async def test_a_reply_where_the_running_turn_posted_goes_into_it(env):
    """A turn in the squad room posts in the direct chat; the user's reply there goes into that turn,
    with where it came from and how to answer there, and the bot's answer there is to the user."""
    router, reg, matrix, tokenia, tools = env
    tokenia.steerable = True
    dev = reg.bot("web", "dev")
    reg.add_turn(Turn(response="resp-room", squad="web", bot="dev", room_id=ROOM, started_at=now()))
    await tools.post(dev, "Progress: half done.", room="direct")
    await router.on_message(said("which of these are mine?", event_id="$r1"))
    response, text = tokenia.steered[-1]
    assert response == "resp-room"
    assert 'They wrote in your direct chat with them' in text and '`post` with room="direct"' in text
    assert text.endswith("maya: which of these are mine?")
    assert router.answering_user("web", "dev", DEV_CHAT, None)
    assert not router.answering_user("web", "dev", ROOM, None)
    assert not any("Busy" in (body or "") for _, _, body in posted(matrix))

    # a squad thread it posted in, the same way
    await tools.post(dev, "@qa [1] a look at the form?", thread="$t1")
    await router.on_message(said("and the form?", room=ROOM, event_id="$r2", thread="$t1",
                                 mentions=["@sq_dev:squads.local"]))
    assert tokenia.steered[-1][0] == "resp-room" and '`post` with thread="$t1"' in tokenia.steered[-1][1]

    router._turn_over("resp-room")  # the turn ended: a reply there waits for the next one
    assert not await router._steer(reg.squad("web"), "dev",
                                   Incoming("maya", "z", "$r3", None, from_user=True, room=DEV_CHAT))


async def test_a_message_that_waits_for_a_turn_elsewhere_says_so(env):
    """The user writes where the bot's running turn neither answers nor posted: the message waits,
    and the bot says so once per place, with where it's busy."""
    router, reg, matrix, tokenia, tools = env
    tokenia.steerable = True
    tokenia.gate = asyncio.Event()  # the new turn it starts waits, so nothing else is said
    started = "2026-12-17T07:14:09+00:00"
    reg.add_turn(Turn(response="resp-room", squad="web", bot="dev", room_id=ROOM, started_at=started))
    await router.on_message(said("which of these are mine?", event_id="$w1"))
    await router.on_message(said("and another thing", event_id="$w2"))
    since = datetime.fromisoformat(started).astimezone().strftime("%H:%M")
    busy = [(room, body) for _, room, body in posted(matrix) if body.startswith("⏳")]
    assert busy == [(DEV_CHAT, f"⏳ Busy with a turn in the squad room since {since}: I'll read this when it ends.")]
    assert not getattr(tokenia, "steered", None)
    tokenia.gate.set()
    await settle(router)


async def test_where_a_busy_bot_is(env):
    router, reg, matrix, tokenia, tools = env
    squad = reg.squad("web")
    on_ask = Turn(response="a", squad="web", bot="dev", room_id=ROOM, asker="cap")
    assert router._where_turn(squad, on_ask) == "answering @cap's question"
    assert router._where_turn(squad, Turn(response="b", squad="web", bot="dev", room_id=DEV_CHAT)) \
        == "in our direct chat"
    assert router._where_turn(squad, Turn(response="c", squad="web", bot="dev", room_id=ROOM, thread="$x")) \
        == "in a thread of the squad room"
    task = reg.add_task("web", "Login page", "cap", owner="dev")
    task.thread = "$task"
    reg.update_task(task)
    assert router._where_turn(squad, Turn(response="d", squad="web", bot="dev", room_id=ROOM, thread="$task")) \
        == f"on task #{task.id}"


async def test_a_message_answered_with_nothing_gets_a_thumbs_up(env):
    """The user's "ok", answered NO_REPLY with nothing posted, is marked 👍 so they know it was read;
    a turn that posted with `post` first, or answered, isn't."""
    router, reg, matrix, tokenia, tools = env

    def reactions():
        return [(room, c["m.relates_to"]["event_id"]) for _, room, c in matrix.sent
                if isinstance(c, dict) and c.get("m.relates_to", {}).get("key") == "👍"]

    tokenia.results = [{"status": "completed", "output_text": "NO_REPLY"}]
    await router.on_message(said("ok", event_id="$ok"))
    await settle(router)
    assert reactions() == [(DEV_CHAT, "$ok")]

    tokenia.results = [{"status": "completed", "output_text": "Fine."}]  # an answer: no 👍
    await router.on_message(said("thanks", event_id="$th"))
    await settle(router)
    assert reactions() == [(DEV_CHAT, "$ok")]

    async def posts_then_no_reply(response):  # said it with `post`, then NO_REPLY: no 👍 either
        await tools.post(reg.bot("web", "dev"), "Done: see the PR.")
        return {"status": "completed", "output_text": "NO_REPLY"}
    tokenia.wait_turn = posts_then_no_reply
    await router.on_message(said("and?", event_id="$and"))
    await settle(router)
    assert reactions() == [(DEV_CHAT, "$ok")]


# bots added at once get one direct chat each

class SlowChats(SquadMatrix):
    async def open_direct_chat(self, bot_mxid, user, name, topic, space=None):
        await asyncio.sleep(0.01)
        return await super().open_direct_chat(bot_mxid, user, name, topic, space)


async def test_bots_added_at_once_get_one_chat_each(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg, matrix = Registry(":memory:"), SlowChats()

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=FakeSessions(config))
    await squads.open_squad("web", {})
    await asyncio.gather(*(squads.add_bot("web", n, {"agent": "codex"}) for n in ("a", "b", "c")))
    chats = [c[1] for c in matrix.calls if c[0] == "chat"]
    assert sorted(chats) == ["@sq_web_a:squads.local", "@sq_web_b:squads.local", "@sq_web_c:squads.local"]
