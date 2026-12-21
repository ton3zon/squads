"""Squads' Matrix side: joining for the user (rooms Squads makes are joined as the account it invites, if
Squads joins for it, so there's no invite to accept), commands in the control room, liaison invites and
reading threads."""

from types import SimpleNamespace

import pytest
from mautrix.errors import MForbidden
from mautrix.types import EventType, MessageEvent

from squads_core.config import Config
from squads_core.matrix import Matrix
from squads_core.registry import Account, Bot, Registry, Squad

pytestmark = pytest.mark.filterwarnings("ignore:loop argument is deprecated")  # mautrix's AppService

MAYA, OTHER = "@maya:squads.local", "@nico:squads.local"


class Intent:
    def __init__(self, world, mxid):
        self.world, self.mxid = world, mxid

    def user(self, mxid):
        return Intent(self.world, mxid)

    async def join_room(self, room, max_retries=0):
        if room in self.world.refuse:
            raise MForbidden(403, "not invited")
        self.world.joins.append((self.mxid, room))

    async def get_account_data(self, kind):
        return self.world.data.get((self.mxid, str(kind)), {})

    async def set_account_data(self, kind, content):
        self.world.data[(self.mxid, str(kind))] = content

    async def create_room(self, alias_localpart=None, **kwargs):
        self.world.made += 1
        return f"!made{self.world.made}:x"

    async def get_state_event(self, room, kind, state_key=""):
        assert kind == EventType.ROOM_MEMBER
        return {"membership": self.world.membership.get((room, state_key), "leave")}


def world(tmp_path, join_for):
    config = Config.new(MAYA, data_dir=str(tmp_path), join_for=join_for)
    reg = Registry(":memory:")
    matrix = Matrix(config, reg)
    w = SimpleNamespace(joins=[], data={}, made=0, refuse=set(), membership={})
    matrix.appservice = SimpleNamespace(intent=Intent(w, config.bot_mxid))
    return matrix, reg, w


async def test_a_room_squads_makes_is_joined_for_the_user(tmp_path):
    matrix, reg, w = world(tmp_path, [MAYA])
    room = await matrix._create_room("web · squad")
    assert w.joins == [(MAYA, room)]
    assert await matrix.join_for("!dm:x", MAYA, direct_with="@sq_web_dev:squads.local")
    assert w.data[(MAYA, "m.direct")] == {"@sq_web_dev:squads.local": ["!dm:x"]}  # Element lists it under People
    await matrix.join_for("!dm:x", MAYA, direct_with="@sq_web_dev:squads.local")
    assert w.data[(MAYA, "m.direct")] == {"@sq_web_dev:squads.local": ["!dm:x"]}  # once

    assert not await matrix.join_for("!r:x", OTHER)  # not one Squads joins for: the invite stays
    w.refuse.add("!gone:x")
    assert not await matrix.join_for("!gone:x", MAYA)  # refused: the invite stays, nothing breaks
    assert (OTHER, "!r:x") not in w.joins


async def test_nothing_is_joined_when_it_is_off(tmp_path):
    matrix, reg, w = world(tmp_path, [])
    await matrix._create_room("web · squad")
    assert w.joins == []


async def test_invites_from_before_are_joined_at_start(tmp_path):
    matrix, reg, w = world(tmp_path, [MAYA])
    reg.save_account(Account(mxid=MAYA, control_room="!control:x"))
    reg.save_squad(Squad(name="web", room_id="!room:x", space_id="!space:x"))
    reg.save_squad(Squad(name="theirs", room_id="!their-room:x", space_id="!their-space:x", owner=OTHER))
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:squads.local", agent="claude"))
    reg.set_dm_room("web", "dev", "!dm:x")
    w.membership = {("!room:x", MAYA): "invite", ("!dm:x", MAYA): "invite", ("!space:x", MAYA): "join",
                    ("!control:x", MAYA): "leave", ("!their-room:x", MAYA): "invite"}
    assert await matrix.join_invited() == 2
    assert sorted(w.joins) == [(MAYA, "!dm:x"), (MAYA, "!room:x")]  # not one it left, nor another's squad
    assert w.data[(MAYA, "m.direct")] == {"@sq_web_dev:squads.local": ["!dm:x"]}


# Matrix

def message(room, body, rel=None):
    content = {"msgtype": "m.text", "body": body}
    if rel:
        content["m.relates_to"] = rel
        content["m.new_content"] = {"msgtype": "m.text", "body": body.lstrip("* ")}
    return MessageEvent.deserialize({"type": "m.room.message", "room_id": room, "event_id": "$e", "sender": MAYA,
                                     "origin_server_ts": 1, "content": content})


async def test_an_edit_in_the_control_room_isnt_a_command(tmp_path):
    matrix, reg, w = world(tmp_path, [])
    reg.save_account(Account(mxid=MAYA, control_room="!control:x"))
    ran, said = [], []

    async def on_control(text, account):
        ran.append(text)
        return "ok"

    async def notice(room, text, *a, **k):
        said.append(text)
    matrix.on_control, matrix.notice = on_control, notice
    await matrix._on_event(message("!control:x", "* bot list", {"rel_type": "m.replace", "event_id": "$x"}))
    assert ran == [] and said == []
    await matrix._on_event(message("!control:x", "bot list"))
    assert ran == ["bot list"] and said == ["ok"]


async def test_liaison_invites_are_joined_at_start(tmp_path):
    matrix, reg, w = world(tmp_path, [MAYA])
    reg.save_squad(Squad(name="web", room_id="!web:x"))
    reg.save_squad(Squad(name="api", room_id="!api:x"))
    reg.save_squad(Squad(name="theirs", room_id="!theirs:x", owner="@nico:squads.local"))
    reg.add_link("web", "api", "!link:x")
    reg.add_link("web", "theirs", "!other-link:x")
    w.membership = {("!link:x", MAYA): "invite", ("!other-link:x", MAYA): "invite"}
    assert await matrix.join_invited() == 1
    assert w.joins == [(MAYA, "!link:x")]


async def test_a_thread_read_keeps_to_its_room(tmp_path):
    matrix, reg, w = world(tmp_path, [])

    def ev(event_id, room, body):
        return {"type": "m.room.message", "event_id": event_id, "room_id": room, "sender": MAYA,
                "content": {"msgtype": "m.text", "body": body,
                            "m.relates_to": {"rel_type": "m.thread", "event_id": "$root"}}}

    async def request(method, path, query_params=None):
        if "relations" in str(path):
            return {"chunk": [ev("$2", "!other:x", "secret"), ev("$1", "!room:x", "mine")]}
        return {"type": "m.room.message", "event_id": "$root", "room_id": "!other:x", "sender": MAYA,
                "content": {"msgtype": "m.text", "body": "their root"}}
    matrix.appservice.intent.api = SimpleNamespace(request=request)
    got = await matrix.messages("!room:x", thread="$root")
    assert [e["content"]["body"] for e in got] == ["mine"]


async def test_bots_dont_read_deleted_messages_or_notices_for_the_user(tmp_path):
    """A file the user deleted leaves no trace in what bots read: not its empty message, not Squads'
    notice about it."""
    from squads_core.matrix import NOT_FOR_BOTS
    matrix, reg, w = world(tmp_path, [])
    chunk = [  # newest first, as the server sends them
        {"type": "m.room.message", "event_id": "$4", "room_id": "!room:x", "sender": "@squads:squads.local",
         "content": {"msgtype": "m.notice", "body": "🗑 Deleted `secret.png`: no bot got it.", NOT_FOR_BOTS: True}},
        {"type": "m.room.message", "event_id": "$3", "room_id": "!room:x", "sender": MAYA, "content": {},
         "unsigned": {"redacted_because": {"type": "m.room.redaction"}}},
        {"type": "m.room.message", "event_id": "$2", "room_id": "!room:x", "sender": MAYA,
         "content": {"msgtype": "m.text", "body": "hello"}}]

    async def request(method, path, query_params=None):
        return {"chunk": chunk}
    matrix.appservice.intent.api = SimpleNamespace(request=request)
    sent = []

    async def send(room, kind, content):
        sent.append(content)
        return "$n"
    matrix.appservice.intent.send_message_event = send
    got = await matrix.messages("!room:x")
    assert [e["event_id"] for e in got] == ["$2"]
    await matrix.notice("!room:x", "for the user", for_bots=False)
    await matrix.notice("!room:x", "for everyone")
    assert sent[0][NOT_FOR_BOTS] is True and NOT_FOR_BOTS not in sent[1]
