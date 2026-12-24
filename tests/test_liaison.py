"""Liaison between squads: the user links two squads; their captains talk in a room of their own,
each speaking for its squad and addressed by the squad's name."""

import asyncio
import json

import pytest
from mautrix.types import MessageEvent

from squads_core.commands import Commands
from squads_core.config import Config
from squads_core.errors import ToolError
from squads_core.liaison import Liaison
from squads_core.registry import Account, Bot, Registry, Squad, Turn, now
from squads_core.router import Router
from squads_core.service import Squads
from squads_core.tools import SquadTools

from fakes import BOB, CATALOG, ROOM, USER, FakeMatrix, FakeSessions, FakeTokenia, ServiceMatrix, one_tokenia
from helpers import last_poll_id, make_router, msg, polls_sent, posted, settle, vote

API_ROOM, LINK = "!api-room:squads.local", "!link:squads.local"
WEB_CAP, API_CAP = "@sq_web_cap:squads.local", "@sq_api_cap:squads.local"


# lifecycle: the user's commands, captains changing, squads going

class LinkMatrix(ServiceMatrix):
    async def create_link_room(self, name, topic, user, captains, spaces):
        self.calls.append(("link_room", name, user, tuple(captains), tuple(spaces)))
        return "!link1:x"


@pytest.fixture
def cmds(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    registry = Registry(":memory:")
    registry.save_account(Account(mxid=USER))
    registry.save_account(Account(mxid=BOB))
    matrix = LinkMatrix()

    async def models():
        return CATALOG

    squads = Squads(config, registry, matrix, models, sessions=FakeSessions(config))
    squads.liaison = Liaison(config, registry, matrix)
    return Commands(squads), registry, matrix


def calls(matrix, kind):
    return [c[1:] for c in matrix.calls if c[0] == kind]


async def test_the_user_links_two_squads(cmds):
    cmd, reg, matrix = cmds
    for line in ("squad open Web", "squad open api", "bot add web cap agent=claude", "bot add api cap agent=claude"):
        assert (await cmd.handle(line)).startswith("✅")
    reply = await cmd.handle("liaison open web api")
    assert reply.startswith("✅ Linked **web** and **api**") and "“api ↔ Web”" in reply
    assert calls(matrix, "link_room") == [("api ↔ Web", USER, ("@sq_web_cap:squads.local", "@sq_api_cap:squads.local"),
                                           ("!space2:x", "!space1:x"))]
    link = reg.link("web", "api")
    assert (link.a, link.b, link.room_id, link.state) == ("api", "web", "!link1:x", "open")
    said_ = [text for room, text in calls(matrix, "notice")]
    assert any("Linked with squad **api**" in t for t in said_) and any("Linked with squad **Web**" in t for t in said_)
    assert any(t.startswith("🔗 **Liaison between api and Web.**") and "`@web`" in t for t in said_)
    assert "linked already" in await cmd.handle("liaison open api web")
    assert "**api ↔ Web** · open" in await cmd.handle("liaison list")
    assert "itself" in await cmd.handle("liaison open web web")

    # only the account's own squads
    await cmd.handle("squad open theirs", account=BOB)
    assert "No squad called `theirs`" in await cmd.handle("liaison open web theirs")
    assert "No squad called `web`" in await cmd.handle("liaison open web theirs", account=BOB)
    assert "No links yet" in await cmd.handle("liaison", account=BOB)

    # closing: read-only, its history kept; opening again: the same room
    assert (await cmd.handle("liaison close web api")).startswith("✅ Closed the link")
    assert ("!link1:x", True) in calls(matrix, "read_only") and reg.link("web", "api").state == "closed"
    assert "aren't linked" in await cmd.handle("liaison close web api")
    matrix.calls.clear()
    assert (await cmd.handle("!liaison open api", squad="web")).startswith("✅ Linked")  # typed in web's room
    assert calls(matrix, "read_only") == [("!link1:x", False)] and not calls(matrix, "link_room")
    assert ("@sq_web_cap:squads.local", "!link1:x") in calls(matrix, "join")


async def test_links_follow_captains_and_squads(cmds):
    cmd, reg, matrix = cmds
    for line in ("squad open web", "squad open api", "bot add web cap agent=claude", "bot add api cap agent=claude",
                 "bot add web helper agent=claude", "liaison open web api"):
        await cmd.handle(line)
    matrix.calls.clear()
    await cmd.handle("bot set web helper captain")  # the new captain speaks for web; the old one leaves
    assert ("@sq_web_helper:squads.local", "!link1:x") in calls(matrix, "join")
    assert ("@sq_web_cap:squads.local", "!link1:x") in calls(matrix, "leave")
    assert any("**helper** speaks for web" in t for _, t in calls(matrix, "notice"))

    matrix.calls.clear()
    await cmd.handle("bot remove api cap")
    assert ("@sq_api_cap:squads.local", "!link1:x") in calls(matrix, "leave")

    matrix.calls.clear()
    await cmd.squads.delete_squad("api", confirmed=True)
    assert ("!link1:x", True) in calls(matrix, "read_only")
    assert any("Squad **api** was deleted" in t for _, t in calls(matrix, "notice"))
    assert reg.links() == []  # a later squad called api starts with no link
    await cmd.handle("squad set web name=WEB")
    assert "No links yet" in await cmd.handle("liaison list")


# talking: routing in the liaison room

@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s1:x", about="the site"))
    reg.save_squad(Squad(name="api", room_id=API_ROOM, space_id="!s2:x", about="the backend"))
    reg.save_squad(Squad(name="theirs", room_id="!theirs:x", owner=BOB))
    # both captains are called cap: in the liaison room they're @web and @api
    reg.save_bot(Bot(squad="web", name="cap", mxid=WEB_CAP, agent="claude", model="claude", captain=True))
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="claude", model="claude"))
    reg.save_bot(Bot(squad="api", name="cap", mxid=API_CAP, agent="claude", model="claude", captain=True))
    reg.add_link("web", "api", LINK)
    matrix, tokenia = FakeMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    tools.liaison = Liaison(config, reg, matrix)
    return router, reg, matrix, tokenia, tools


def inputs(tokenia, reg, squad):
    session = reg.bot(squad, "cap").session
    return [text for s, _, text, _ in tokenia.inputs if s == session]


async def test_the_users_message_goes_to_the_captains_it_names(env):
    router, reg, matrix, tokenia, tools = env
    await router.on_message(msg("how do we split the auth work?", room=LINK, event_id="$u1"))
    await settle(router)
    for squad, other in (("web", "api"), ("api", "web")):
        text = inputs(tokenia, reg, squad)[-1]
        assert text.startswith(f"[Squads · liaison room api ↔ web: you speak for squad {squad} here, to squad "
                               f"{other}'s captain (@{other}), with maya reading along · your answer goes there]")
        assert text.endswith("maya: how do we split the auth work?")
        assert "[Squads · maya wrote to both captains here, naming neither squad: you both read it." in text
    rooms = {mxid: room for mxid, room, _ in posted(matrix)}
    assert rooms == {WEB_CAP: LINK, API_CAP: LINK}  # each answers there

    await router.on_message(msg("@api just you", room=LINK, event_id="$u2"))
    await settle(router)
    assert inputs(tokenia, reg, "api")[-1].endswith("maya: @api just you") and len(inputs(tokenia, reg, "web")) == 1
    assert "wrote to both captains" not in inputs(tokenia, reg, "api")[-1]  # named: no note

    # a non-captain, or someone else, isn't listened to; a file is refused with a note
    await router.on_message(msg("@api me too", room=LINK, sender="@sq_web_dev:squads.local", event_id="$u3"))
    await router.on_message(msg("hello", room=LINK, sender=BOB, event_id="$u4"))
    await settle(router)
    assert len(tokenia.inputs) == 3


async def test_captains_messages_past_the_chain_wait_for_the_user_wherever_they_come_back(env):
    router, reg, matrix, tokenia, tools = env
    web = reg.squad("web")
    web.limits = {"chain": 1}
    reg.save_squad(web)
    for i in range(2):
        await router.on_message(msg(f"@api [1] question {i}", room=LINK, sender=WEB_CAP, event_id=f"$h{i}"))
    await settle(router)
    assert len(inputs(tokenia, reg, "api")) == 1
    kept, = router.governor.kept_for("api", "cap")
    assert kept["room"] == LINK and kept["thread"] == "$h1"
    await router.on_message(msg("hello", event_id="$u9"))  # in web's own room
    await settle(router)
    assert "question 1" in inputs(tokenia, reg, "api")[-1] and not router.governor.holds()


async def test_captains_talk_under_the_conversation_rules(env):
    router, reg, matrix, tokenia, tools = env
    tokenia.gate = __import__("asyncio").Event()
    await router.on_message(msg("@api [2] can you expose /v1/users?", room=LINK, sender=WEB_CAP, event_id="$c1"))
    c = reg.conversation_in("$c1")
    assert (c.squad, c.opener, c.budget, c.counts) == ("web", "web", 2, {"web": 0, "api": 0})
    assert router.workers[("api", "cap")].pending[-1].room == LINK
    assert router.workers[("api", "cap")].pending[-1].thread == "$c1"
    assert router.workers[("api", "cap")].pending[-1].sender == "web"
    tokenia.gate.set()
    await settle(router)
    text = inputs(tokenia, reg, "api")[-1]
    assert "between you and web: 0 of 2 messages used" in text and text.endswith("web (opening 💬 #1: up to 2 messages may follow, all of you together): @api [2] can you expose /v1/users?")

    # api's answer in the thread, naming nobody, goes to web (the other in it) and counts
    await router.on_message(msg("✅ Yes, by Friday.", room=LINK, sender=API_CAP, event_id="$c2", thread="$c1"))
    await settle(router)
    c = reg.conversation_in("$c1")
    assert (c.state, c.by, c.used) == ("closed", "api", 1)
    assert inputs(tokenia, reg, "web")[-1].endswith("api (message 1 of 2 in 💬 #1, closing it): ✅ Yes, by Friday.")  # the opener goes on


async def test_a_captains_post_names_the_other_squad(env):
    router, reg, matrix, tokenia, tools = env
    await router._post("web", "cap", LINK, None, None, "@api thanks, and @maya FYI")
    content = matrix.sent[-1][2]
    assert content["m.mentions"]["user_ids"] == [API_CAP, USER]
    assert API_CAP in content["formatted_body"]


async def test_the_captains_tools(env):
    router, reg, matrix, tokenia, tools = env
    web, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    out = tools.squads(web)
    assert "- api: the backend · captain cap · linked" in out and "theirs" not in out  # BOB's squad
    with pytest.raises(ToolError, match="captain"):
        tools.squads(dev)

    said_ = await tools.liaise(web, "api", "Can you expose /v1/users?", replies=2)
    assert said_.startswith("Posted (") and "liaison room with api" in said_ and "up to 2 messages" in said_
    assert matrix.sent[-1][:2] == (WEB_CAP, LINK) and matrix.sent[-1][2]["body"] == "@api [2] Can you expose /v1/users?"
    with pytest.raises(ToolError, match="set `replies`"):
        await tools.liaise(web, "api", "and another thing")
    with pytest.raises(ToolError, match="No squad called `theirs`"):
        await tools.liaise(web, "theirs", "hi", replies=1)

    reg.save_squad(Squad(name="docs", room_id="!docs:x"))
    with pytest.raises(ToolError, match="aren't linked"):
        await tools.liaise(web, "docs", "hi", replies=1)
    assert (await tools.request_liaison(web, "docs", "we share the style guide")).startswith("Asked the user")
    assert "asks to link it with **docs**" in matrix.alerts[-1] and "`liaison open web docs`" in matrix.alerts[-1]
    with pytest.raises(ToolError, match="linked already"):
        await tools.request_liaison(web, "api", "x")


async def test_in_a_liaison_turn_post_stays_and_the_rest_goes_home(env):
    """A captain's turn in the liaison room: `post` answers there; a wake (like files, documents and polls)
    goes to its own squad room, where Squads follows it."""
    from squads_core.registry import Turn, now
    router, reg, matrix, tokenia, tools = env
    web = reg.bot("web", "cap")
    reg.add_turn(Turn(response="r1", squad="web", bot="cap", room_id=LINK, started_at=now()))
    assert (await tools.post(web, "Working on it.")).endswith("in the liaison room with api. It names nobody, so "
                                                              "no bot is asked: news for the room.")
    assert matrix.sent[-1][1] == LINK
    tools.wake(web, "check the API", after="10m")
    assert reg.wakes("web", "cap")[0].room is None  # the squad room


@pytest.fixture
def link_router(tmp_path):
    router, reg, matrix, tokenia = make_router(tmp_path, matrix=FakeMatrix())
    reg.save_squad(Squad(name="api", room_id=API_ROOM, space_id="!s2:x"))
    reg.save_bot(Bot(squad="api", name="dev", mxid="@sq_api_dev:squads.local", agent="claude", model="claude"))
    reg.add_link("web", "api", LINK)
    return router, reg, matrix, tokenia


def in_link(body, event_id="$u1", sender=USER):
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": LINK, "event_id": event_id,
                                     "sender": sender, "origin_server_ts": 1,
                                     "content": {"msgtype": "m.text", "body": body}})


async def test_naming_a_squad_without_a_captain_asks_nobody_in_its_place(link_router):
    router, reg, matrix, tokenia = link_router
    await router.on_message(in_link("@api can you expose /v1/users?"))
    await settle(router)
    assert tokenia.inputs == []
    assert "Squad api has no captain, so it wasn't asked." in matrix.notices[-1]
    await router.on_message(in_link("@web and @api: status?", event_id="$u2"))  # web's captain still is
    await settle(router)
    assert [s for s, *_ in tokenia.inputs] == ["sess-sq-cap@web"]


async def test_an_ex_captains_post_in_a_liaison_room_is_dropped(link_router):
    router, reg, matrix, tokenia = link_router
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    cap.captain, dev.captain = False, True
    reg.save_bot(cap)
    reg.save_bot(dev)
    assert await router._post("web", "cap", LINK, None, None, "@api here's the plan") is None
    assert matrix.sent == []
    assert await router._post("web", "dev", LINK, None, None, "@api here's the plan")
    assert matrix.sent[-1][0] == "@sq_dev:squads.local"


@pytest.fixture
def link_tools(tmp_path):
    """web and api, linked, as the squads' tools see them: their captains talk in LINK."""
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s1:x"))
    reg.save_squad(Squad(name="api", room_id=API_ROOM, space_id="!s2:x"))
    reg.save_bot(Bot(squad="web", name="cap", mxid="@sq_web_cap:squads.local", agent="claude", model="claude",
                     captain=True))
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="claude", model="claude"))
    reg.save_bot(Bot(squad="api", name="cap", mxid="@sq_api_cap:squads.local", agent="claude", model="claude",
                     captain=True))
    reg.add_link("web", "api", LINK)
    matrix, tokenia = FakeMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    tools.liaison = Liaison(config, reg, matrix)
    return tools, reg, matrix


async def test_a_liaison_thread_is_refused_in_the_squad_room(link_tools):
    tools, reg, matrix = link_tools
    web = reg.bot("web", "cap")
    reg.add_conversation("web", LINK, "$talk", "web", "auth", 3, ["api"])
    with pytest.raises(ToolError, match="is in the liaison room with api, and this goes to the squad room.*`liaise`"):
        await tools.post(web, "@dev [1] what do you think?", thread="$talk")
    assert not matrix.sent


async def test_an_approval_in_a_liaison_turn_is_asked_in_the_squad_room_not_under_its_thread(link_tools):
    tools, reg, matrix = link_tools
    web = reg.bot("web", "cap")
    reg.add_turn(Turn(response="r1", squad="web", bot="cap", room_id=LINK, thread="$talk", started_at=now()))
    asking = asyncio.create_task(tools.approve(web, "Bash", {"command": "ls"}))
    await asyncio.sleep(0.01)
    (who, poll), = polls_sent(matrix)
    room = next(r for _, r, c in matrix.sent if c is poll)
    assert room == ROOM and "m.relates_to" not in poll  # not threaded under a liaison-room event
    await vote(tools, last_poll_id(matrix), "a1")
    assert json.loads(await asking)["behavior"] == "allow"


# liaise to a squad without a captain

async def test_liaise_to_a_squad_without_a_captain_is_refused(link_tools):
    tools, reg, matrix = link_tools
    theirs = reg.bot("api", "cap")
    theirs.captain = False
    reg.save_bot(theirs)
    with pytest.raises(ToolError, match="api has no captain right now"):
        await tools.liaise(reg.bot("web", "cap"), "api", "can you expose /v1/users?", replies=2)
    assert not matrix.sent


# liaison rooms when squads, links and captains change

class Dropping(FakeSessions):
    """Drops as Router.drop does: a removed bot's row goes."""

    def __init__(self, config, registry):
        super().__init__(config)
        self.registry = registry

    async def drop(self, squad, bot, remove=False, keep=False):
        if remove:
            self.registry.delete_bot(squad, bot)
        return await super().drop(squad, bot, remove, keep)


@pytest.fixture
def link_cmds(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_account(Account(mxid=USER))
    matrix = LinkMatrix()

    async def models():
        return CATALOG
    squads = Squads(config, reg, matrix, models, sessions=Dropping(config, reg))
    squads.liaison = Liaison(config, reg, matrix)
    return Commands(squads), reg, matrix


async def open_link(cmd):
    for line in ("squad open web", "squad open api", "bot add web cap agent=claude", "bot add web helper agent=claude",
                 "bot add api cap agent=claude", "liaison open web api"):
        assert (await cmd.handle(line)).startswith("✅"), line


async def test_a_deleted_squads_bots_leave_its_liaison_rooms(link_cmds):
    cmd, reg, matrix = link_cmds
    await open_link(cmd)
    matrix.calls.clear()
    await cmd.squads.delete_squad("api", confirmed=True)
    assert ("@sq_api_cap:squads.local", "!link1:x") in calls(matrix, "leave")


async def test_closing_a_link_closes_its_conversations(link_cmds):
    cmd, reg, matrix = link_cmds
    await open_link(cmd)
    talk = reg.add_conversation("web", "!link1:x", "$t1", "web", "auth", 4, ["api"])
    held = reg.add_conversation("api", "!link1:x", "$t2", "api", "users", 4, ["web"])
    held.state = "held"
    reg.update_conversation(held)
    home = reg.add_conversation("web", "!room1:x", "$t3", "cap", "build", 4, ["helper"])
    await cmd.handle("liaison close web api")
    for c in (talk, held):
        c = reg.conversation(c.id)
        assert (c.state, c.by) == ("closed", "maya") and "the link closed" in c.summary
    assert reg.conversation(home.id).state == "open"  # the squad room's own go on

    await cmd.handle("liaison open web api")
    again = reg.add_conversation("web", "!link1:x", "$t4", "web", "more", 4, ["api"])
    await cmd.squads.delete_squad("api", confirmed=True)
    c = reg.conversation(again.id)
    assert (c.state, c.by) == ("closed", "link") and "api was deleted" in c.summary


async def test_an_ex_captain_leaves_when_the_link_opens_again(link_cmds):
    cmd, reg, matrix = link_cmds
    await open_link(cmd)
    await cmd.handle("liaison close web api")
    await cmd.handle("bot set web helper captain")  # while it's closed
    matrix.calls.clear()
    await cmd.handle("liaison open web api")
    assert ("@sq_web_cap:squads.local", "!link1:x") in calls(matrix, "leave")
    assert ("@sq_web_helper:squads.local", "!link1:x") in calls(matrix, "join")
