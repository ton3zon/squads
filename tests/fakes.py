"""Stand-ins for Matrix, Tokenia, Tuwunel and the sessions layer, shared by the tests.

Three fake Matrix classes, one per layer a test drives:
- `FakeMatrix`: what the router uses (posting as bots, notices, edits, pins, history);
- `SquadMatrix`: that, plus what the service needs to open squads and add bots (the page's tests);
- `AccountsMatrix`: that, plus a control room per account (the accounts' tests);
and `ServiceMatrix`, the service alone (commands), which records every call in `calls`.
"""

import asyncio

from squads_core.errors import TokeniaError, UserError
from squads_core.gateways import Gateways

ROOM = "!room:squads.local"
USER = "@maya:squads.local"
BOB = "@bob:squads.local"
CATALOG = {"claude": ["claude", "claude-flash"], "codex": ["codex", "codex-flash"],
           "opencode": ["opencode-free", "opencode-local"], "cursor": ["cursor"]}


class FakeIntent:
    def __init__(self, log, mxid):
        self.log, self.mxid = log, mxid

    async def ensure_joined(self, room_id):
        pass

    async def send_message_event(self, room_id, event_type, content):
        self.log.append((self.mxid, room_id, content))
        return f"$sent{len(self.log)}"

    async def set_typing(self, room_id, timeout=0):
        pass

    async def upload_media(self, data, mime_type=None, filename=None, size=None):
        self.log.append((self.mxid, "upload", {"name": filename, "mime": mime_type, "size": size}))
        return f"mxc://squads.local/{filename}"


class FakeMatrix:
    control_room = "!control:squads.local"

    def control_room_of(self, mxid):
        return self.control_room

    async def react(self, room_id, event_id, key):
        return "$reaction"  # TagMatrix keeps them

    def __init__(self):
        self.sent, self.notices, self.alerts = [], [], []
        self.edits, self.history, self.pinned = [], [], []
        outer = self

        self.media = {}  # mxc -> bytes, the files users "uploaded"

        class AS:
            class intent:
                @staticmethod
                def user(mxid):
                    return FakeIntent(outer.sent, mxid)

                @staticmethod
                async def download_media(url):
                    return outer.media[url]
        self.appservice = AS

    async def notice(self, room_id, text, mention=None, thread=None, mentions=None, for_bots=True):
        (self.alerts if room_id == self.control_room else self.notices).append(text)
        if mention:
            assert room_id == self.control_room and mention == USER
        return f"$notice{len(self.notices) + len(self.alerts)}"

    async def edit_notice(self, room_id, event_id, text):
        self.edits.append((event_id, text))

    async def pin(self, room_id, event_id):
        self.pinned.append(event_id)

    async def messages(self, room_id, thread=None, limit=20):
        return self.history[-limit:]


class FakeTokenia:
    def __init__(self):
        self.sessions, self.inputs, self.deleted, self.cancelled = {}, [], [], []
        self.gate = None  # an asyncio.Event to hold turns open
        self.start_gate = None  # an asyncio.Event to hold start_turn itself
        self.fail = None
        self.windows, self.quota_calls = [], 0
        self.priorities = []
        self.open_in_terminal, self.events = set(), asyncio.Queue()
        self.results = []  # scripted ends for the next turns: {"status": "failed", "error": {...}}, …
        self.compacts = []

    async def tool_servers(self):
        return None  # can't say: no tool servers offered

    async def models(self):
        return []

    async def close(self):
        pass

    async def create_session(self, vendor, name, workspace, scope, instructions, **extra):
        sid = f"sess-{name}"
        self.sessions[sid] = dict(vendor=vendor, workspace=workspace, scope=scope, instructions=instructions,
                                  **extra)
        return sid

    async def update_session(self, session, workspace, scope, instructions, **extra):
        self.sessions[session].update(workspace=workspace, scope=scope, instructions=instructions, **extra)

    # conversations had in the CLIs: id -> the folder each ran in
    cli: dict = {}

    async def get_session(self, session):
        if session not in self.sessions:
            raise TokeniaError(404, f"no session {session!r}")
        return {"id": session, **self.sessions[session]}

    async def import_session(self, session, name, workspace=None):
        if session not in self.cli:
            raise TokeniaError(404, f"no {session.split(':')[0]} conversation {session.split(':', 1)[1]}")
        self.sessions[session] = dict(name=name, workspace=workspace or self.cli[session], shared=True,
                                      open_in_terminal=session in self.open_in_terminal)
        return {"id": session, **self.sessions[session], "last_exchange": self.last.get(session)}

    last: dict = {}  # session -> its last exchange

    async def history(self, session, limit=1):
        return [self.last[session]] if session in self.last else []

    async def rename_session(self, session, name):
        self.sessions[session]["name"] = name
        return {"id": session, **self.sessions[session]}

    async def delete_session(self, session):
        self.deleted.append(session)

    async def in_terminal(self, session):
        return session in self.open_in_terminal

    async def session_events(self):
        while True:
            yield await self.events.get()

    async def start_turn(self, session, model, text, access, priority="normal", terminal_note=None, on_terminal=None,
                         on_busy=None):
        if self.start_gate:
            await self.start_gate.wait()
        self.priorities.append(priority)
        self.inputs.append((session, model, text, access))
        return f"resp{len(self.inputs)}"

    async def wait_turn(self, response):
        if self.gate:
            await self.gate.wait()
        if self.fail:
            return {"status": "failed", "error": {"message": self.fail}}
        if self.results:
            return self.results.pop(0)
        n = int(response[4:])
        session, _, text, _ = self.inputs[n - 1]
        return {"status": "completed", "output_text": f"answer to [{text.splitlines()[-1]}]",
                "usage": {"total_tokens": 5}}

    async def cancel_turn(self, response):
        self.cancelled.append(response)

    async def send_input(self, response, text):
        if not getattr(self, "steerable", False):  # as for Cursor, or a turn that has just ended
            return False
        self.steered = getattr(self, "steered", []) + [(response, text)]
        return True

    async def compact(self, session, instructions=None):
        self.compacts.append((session, instructions))
        return f"compact{len(self.compacts)}"

    async def follow_turn(self, response, starting_after=None):
        for event in getattr(self, "activity", []):  # a turn's live events, then the stream ends
            yield event

    async def quota(self):
        self.quota_calls += 1
        return [{"vendor": "claude", "plan": "max", "error": None, "windows": self.windows}]


class SquadMatrix(FakeMatrix):
    """The router's fake Matrix, plus what the service needs to open squads and add bots."""

    def __init__(self):
        super().__init__()
        self.rooms, self.calls = 0, []

    async def create_squad_rooms(self, name, about, owner=None, label=None):
        self.rooms += 1
        self.calls.append(("rooms", name, label or name))
        return f"!space{self.rooms}:x", f"!room{self.rooms}:x"

    async def set_room_name(self, room_id, name):
        self.calls.append(("room_name", room_id, name))

    async def ensure_bot_user(self, mxid, displayname):
        self.calls.append(("user", mxid))
        self.__dict__.setdefault("display", {})[mxid] = displayname  # what Element shows for it

    async def join(self, mxid, room_id):
        self.calls.append(("join", mxid, room_id))

    async def leave(self, mxid, room_id):
        self.calls.append(("leave", mxid, room_id))

    async def set_read_only(self, room_id, read_only):
        self.calls.append(("read_only", room_id, read_only))

    async def remove_rooms(self, room_ids, name, user=None):
        self.calls.append(("remove", name))

    async def open_direct_chat(self, bot_mxid, user, name, topic, space=None):
        self.calls.append(("chat", bot_mxid, user, name, space))
        return f"!chat-{bot_mxid.split(':')[0].lstrip('@')}:x"

    async def close_direct_chat(self, bot_mxid, room, user, reason):
        self.calls.append(("close chat", room, user))


class AccountsMatrix(SquadMatrix):
    """The page's fake Matrix, with a control room per account."""

    def __init__(self, registry):
        super().__init__()
        self.registry, self.removed, self.to = registry, [], []

    def control_room_of(self, mxid):
        account = self.registry.account(mxid)
        return account.control_room if account else None

    async def ensure_control_room(self, mxid):
        account = self.registry.account(mxid)
        if not account.control_room:
            account.control_room = f"!control-{account.name}:x"
            self.registry.save_account(account)
        return account.control_room

    async def notice(self, room_id, text, mention=None, thread=None, mentions=None, for_bots=True):
        self.to.append((room_id, mention, text))
        return "$n"

    async def remove_rooms(self, room_ids, name, user=None):
        self.removed.append((tuple(room_ids), user))

    timeline: dict = {}  # room -> its events, newest first
    redacted: list = []

    async def all_events(self, room_id):
        return list(self.timeline.get(room_id, []))

    async def redact(self, room_id, event_id, reason=None):
        self.redacted.append(event_id)
        for event in self.timeline.get(room_id, []):  # as Matrix does: the content goes, links included
            if event.get("event_id") == event_id:
                event["content"] = {}


class FakeTuwunel:
    """What the admin's session would do on the homeserver."""

    def __init__(self):
        self.passwords = {USER: "admin-pw"}
        self.locked, self.commands = set(), []
        self.rooms_deleted, self.media_deleted = [], []
        self.uploaders: dict[str, str | None] = {}  # who uploaded a file; unlisted: the admin

    async def uploader(self, session, mxc):
        if mxc in self.media_deleted:
            return None
        found = self.uploaders.get(mxc, USER)
        if isinstance(found, Exception):
            raise found
        return found

    async def login(self, config, http, mxid, password):
        return "token" if self.passwords.get(mxid) == password and mxid not in self.locked else None

    async def logout(self, config, http, token):
        pass

    async def command(self, session, text):
        self.commands.append(text)
        words = text.split()
        if words[:3] == ["!admin", "users", "create-user"]:
            self.passwords[f"@{words[3]}:squads.local"] = words[4]
            return f"Created user with user_id: @{words[3]}:squads.local and password: `{words[4]}`"
        if words[:3] == ["!admin", "users", "reset-password"]:
            self.passwords[f"@{words[3]}:squads.local"] = words[4]
            return "Successfully reset the password"
        if words[:3] == ["!admin", "rooms", "delete"]:
            self.rooms_deleted.append(words[3])
            return "Successfully deleted the room from our database."
        if words[:3] == ["!admin", "media", "delete-list"]:
            listed = [w for w in text.splitlines()[2:-1]]
            self.media_deleted += listed
            return f"Finished bulk MXC deletion, deleted {len(listed)} total MXCs from our database and the filesystem."
        if words[:3] == ["!admin", "users", "deactivate"]:
            self.passwords.pop(words[3], None)
            return f"User {words[3]} has been deactivated"
        return "unknown command"

    async def lock(self, session, mxid, locked):
        (self.locked.add if locked else self.locked.discard)(mxid)
        return locked


class ServiceMatrix:
    """The service alone: every call is recorded in `calls`."""

    control_room = "!control:x"

    def control_room_of(self, mxid):
        return self.control_room

    def __init__(self):
        self.calls = []
        self.rooms = 0

    async def ensure_bot_user(self, mxid, displayname):
        self.calls.append(("user", mxid, displayname))

    async def create_squad_rooms(self, name, about, owner=None, label=None):
        self.rooms += 1
        self.calls.append(("rooms", name, label or name))
        return f"!space{self.rooms}:x", f"!room{self.rooms}:x"

    async def set_room_name(self, room_id, name):
        self.calls.append(("room_name", room_id, name))

    async def join(self, mxid, room_id):
        self.calls.append(("join", mxid, room_id))

    async def leave(self, mxid, room_id):
        self.calls.append(("leave", mxid, room_id))

    async def set_read_only(self, room_id, read_only):
        self.calls.append(("read_only", room_id, read_only))

    async def remove_rooms(self, room_ids, name, user=None):
        self.calls.append(("remove", tuple(room_ids), name))

    async def notice(self, room_id, text, mention=None, thread=None, mentions=None, for_bots=True):
        self.calls.append(("notice", room_id, text))
        return "$n"


class FakeSessions:
    """The router's side the service reaches: sessions, and Squads' Tokenias (`gateways`, from the config's,
    each with a FakeTokenia, unless given)."""

    def __init__(self, config=None, gateways=None):
        self.dropped, self.stopped = [], []
        self.gateways = gateways or Gateways(config, clients={n: FakeTokenia() for n in config.tokenia_specs()})

    async def adopt(self, squad, bot, session, workspace):
        raise UserError("Importing a conversation needs Tokenia.")

    def in_thread(self, squad, bot, thread):
        pass

    async def drop(self, squad, bot, remove=False, keep=False):
        self.dropped.append((squad, bot))
        return f"claude:kept-{bot}" if keep else None

    async def stop(self, squad, bot):
        self.stopped.append((squad, bot))
        return 0

    def compact(self, squad, bot, keep=None):
        self.compacted = getattr(self, "compacted", []) + [(squad.name, bot.name, keep)]
        return False

    async def context(self, squad, bot):
        return {"used": 90_000, "window": 100_000, "model": "opus"} if bot.agent == "claude" else None


async def fake_quota():
    return [{"vendor": "claude", "plan": None, "error": "not signed in", "windows": []},
            {"vendor": "codex", "plan": "plus", "error": None,
             "windows": [{"name": "5h", "budget_left_pct": 65, "time_left_pct": 26, "resets_at": 1796619190},
                         {"name": "week", "budget_left_pct": 88, "time_left_pct": 44, "resets_at": 1796888307}]}]


class TagMatrix(FakeMatrix):
    """Records the reactions Squads puts on messages."""

    def __init__(self):
        super().__init__()
        self.tags = []

    async def react(self, room_id, event_id, key):
        self.tags.append((event_id, key))


class WorkTokenia(FakeTokenia):
    """The second Tokenia: its turns have ids of their own, as real ones do (no two Tokenias share one)."""

    async def start_turn(self, *args, **kwargs):
        return "w" + await super().start_turn(*args, **kwargs)

    async def wait_turn(self, response):
        return await super().wait_turn(response.removeprefix("w"))


class QuotaClient:
    """A Tokenia client that only answers `quota` (or fails to)."""

    def __init__(self, quota=None, fails=False):
        self._quota, self.fails, self.closed = quota or [], fails, False

    async def quota(self):
        if self.fails:
            raise ConnectionError("down")
        return self._quota

    async def close(self):
        self.closed = True

    async def tool_servers(self):
        return None

    async def models(self):
        return []


def one_tokenia(config, client) -> Gateways:
    """Squads' Tokenias with just the primary, reached with `client` (a FakeTokenia)."""
    return Gateways(config, clients={config.primary_tokenia: client})
