"""Helpers shared by the tests: Matrix events, waiting for the router, scripted turn ends."""

import asyncio
import json
import time

from mautrix.types import MessageEvent

from squads_core.config import Config
from squads_core.messages import Incoming
from squads_core.registry import Bot, Registry, Squad
from squads_core.router import Router

from fakes import ROOM, USER, FakeTokenia, TagMatrix, one_tokenia


def msg(body, sender=USER, mentions=None, thread=None, event_id="$e1", html=None, room=ROOM):
    content = {"msgtype": "m.text", "body": body}
    if html:
        content.update(format="org.matrix.custom.html", formatted_body=html)
    if mentions is not None:
        content["m.mentions"] = {"user_ids": mentions}
    if thread:
        content["m.relates_to"] = {"rel_type": "m.thread", "event_id": thread}
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": room, "event_id": event_id,
                                     "sender": sender, "origin_server_ts": 1, "content": content})


async def settle(router):
    for _ in range(50):
        await asyncio.sleep(0)
    for worker in list(router.workers.values()):
        while (((worker.pending and not worker.waiting) or worker.wake.is_set())  # a waiting bot keeps them
               and worker.task and not worker.task.done()):  # a worker that ended (Squads stopped) does nothing
            await asyncio.sleep(0.01)
    for _ in range(50):
        await asyncio.sleep(0)


async def briefly(n=50):
    """Let the event loop run a little, without waiting for the router."""
    for _ in range(n):
        await asyncio.sleep(0)


async def wait_for(check, tries=200):
    """Until `check()` is true: fails the test if it never is (in about 2 s)."""
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def cut(code, **extra):
    return {"status": "failed", "error": {"code": code, "message": code, **extra}}


def end_hold(router, vendor):
    """As if the limit's reset time had come."""
    hold = json.loads(router.registry.get("limit:" + vendor))
    router.registry.set("limit:" + vendor, json.dumps(hold | {"until": time.time() - 1}))
    router.limits._wake()


def held_turns(tokenia):
    """Each turn waits until the test lets it end (`holds[response].set()`)."""
    holds, real = {}, tokenia.wait_turn

    async def wait_turn(response):
        await holds.setdefault(response, asyncio.Event()).wait()
        return await real(response)
    tokenia.wait_turn = wait_turn
    return lambda response: holds.setdefault(response, asyncio.Event()).set()


async def sign_in(client, user="maya", password="right") -> dict:
    """Sign in to the Squads page: the headers for its API."""
    res = await client.post("/squads/auth/login", json={"user": user, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": "Bearer " + res.json()["token"]}


def posted(matrix):
    """(sender, room, body) of what bots posted."""
    return [(mxid, room, c.get("body")) for mxid, room, c in matrix.sent if isinstance(c, dict) and "body" in c]


def echo(matrix, index=-1, event_id=None):
    """A message a bot posted (FakeMatrix.sent), as the event Squads gets back from the homeserver."""
    mxid, room, content = matrix.sent[index]
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": room, "event_id": event_id or f"$echo{index}",
                                     "sender": mxid, "origin_server_ts": 1, "content": content})


def turns_of(tokenia, bot):
    return [text for session, _, text, _ in tokenia.inputs if session == f"sess-sq-{bot}@web"]


def say(router, squad, bot, text, event="$e"):
    router.deliver(squad, bot, Incoming("maya", text, event, None, from_user=True))


def polls_sent(matrix):
    return [(who, c) for who, room, c in matrix.sent if "org.matrix.msc3381.poll.start" in c]


async def vote(tools, poll_event, *answer_ids, sender=USER):
    await tools.router.polls.on_vote({"type": "org.matrix.msc3381.poll.response", "sender": sender,
                                      "event_id": "$vote", "room_id": ROOM, "content": {
                                          "m.relates_to": {"rel_type": "m.reference", "event_id": poll_event},
                                          "org.matrix.msc3381.poll.response": {"answers": list(answer_ids)}}})


def last_poll_id(matrix):
    return f"$sent{max(i for i, (_, _, c) in enumerate(matrix.sent, 1) if 'org.matrix.msc3381.poll.start' in c)}"


def make_router(tmp_path, owner=None, matrix=None):
    """A router for squad web: cap (its captain), dev and qa, all on claude; a TagMatrix unless given one."""
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x", owner=owner))
    for name, extra in (("cap", {"captain": True}), ("dev", {}), ("qa", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent="claude", model="claude",
                         **extra))
    matrix, tokenia = matrix or TagMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    return router, reg, matrix, tokenia


def config_with(tmp_path, **tokenias) -> Config:
    """A config with these Tokenias (`name={"url": …, …}`), its data under tmp_path/data."""
    return Config("as", "hs", USER, data_dir=str(tmp_path / "data"), tokenias=tokenias)
