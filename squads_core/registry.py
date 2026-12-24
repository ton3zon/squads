"""The registry: squads and their bots, tasks and turns, in SQLite.

Each bot belongs to one squad, so a bot is keyed by (squad, name). The tables keep the name
`project` for a squad (the `projects` table, and a `project` column in the others); `_fields` reads
it as the dataclasses' `squad`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path

from .keys import BOARD, GONE_FILES, MARKED, RESUMED, ROOM_HELD, SENT_FILE
from .mxids import localpart

SCHEMA = """
create table if not exists kv (
  key text primary key,
  value text not null
);
create table if not exists accounts (         -- the people who use Squads; the admin is one of them
  mxid text primary key,
  control_room text,                         -- their own control room
  created_at text not null,
  suspended_at text,                         -- set while the admin has suspended them
  tokenias text                              -- JSON list of the Tokenias it may use; null: the primary only
);
create table if not exists projects (
  name text primary key,
  about text,
  workspace text,
  space_id text,
  room_id text,
  created_at text not null,
  limits text not null default '{}',         -- governor limits (JSON), see governor.LIMIT_KEYS
  paused text,                               -- why the governor or the user paused it; null if running
  owner text,                                -- the account it belongs to
  label text,                                -- the name as typed, for display; null: the name
  tokenia text                               -- the Tokenia its bots run on; null: the primary
);
create table if not exists bots (
  project text not null references projects(name) on delete cascade,  -- its squad
  name text not null,                        -- unique within the squad: what everyone types (@dev)
  mxid text not null,                        -- its Matrix account, e.g. @sq_web_dev:squads.local
  agent text,                                -- Tokenia vendor: claude, codex, cursor, ...
  model text,                                -- Tokenia model id
  workspace text,                            -- overrides the squad's workspace
  scope text not null default '[]',          -- JSON list of extra folders
  prompt text,                               -- optional system prompt
  access text not null default 'yolo',       -- Tokenia extra_access: none, ro, yolo
  about text,                                -- what it's good at
  role text,                                 -- its role in the squad
  captain integer not null default 0,
  created_at text not null,
  session text,                              -- its Tokenia session id, made on the first turn
  session_hash text,                         -- workspace, scope and instructions it was given
  mcp_hash text,                             -- sha256 of its Squads MCP token (the token is only in Tokenia)
  imported text,                             -- the CLI conversation its session was imported from
  dm_room text,                              -- its direct chat with the squad's user
  tools text,                                -- JSON list of tool servers; null: its model's defaults
  label text,                                -- the name as typed, for display; null: the name
  primary key (project, name)
);
create table if not exists turns (
  response text primary key,                 -- Tokenia response id
  project text not null,
  bot text not null,
  room_id text not null,
  thread text,                               -- thread root to answer in, if any
  reply_to text,                             -- the event the turn answers
  asker text,                                -- for a captain's private `ask`: the captain
  status text not null default 'running',    -- running | completed | failed | cancelled
  started_at text not null,
  finished_at text,
  input_tokens integer,
  output_tokens integer,
  cached_tokens integer,
  total_tokens integer,
  cost_usd real
);
create table if not exists tasks (
  id integer primary key autoincrement,      -- shown as #id
  project text not null references projects(name) on delete cascade,
  title text not null,
  state text not null default 'open',        -- open | assigned | working | review | done | blocked | cancelled
  owner text,                                -- the bot doing it
  created_by text not null,                  -- a bot name, or the user's localpart
  thread text,                               -- the event id of its thread root in the squad room
  note text,                                 -- the last state change's note
  created_at text not null,
  updated_at text not null
);
create table if not exists docs (             -- documents bots share for the user to read and comment on
  id integer primary key autoincrement,      -- shown as 📄 #id; each version is a file, <squad>/<id>/v<n>.md
  project text not null references projects(name) on delete cascade,
  bot text not null,                         -- who shared it (and gets the comments)
  title text not null,
  version integer not null default 1,
  state text not null default 'review',      -- review (waits for the user) | seen | approved
  thread text,                               -- where its cards and comments go: a thread root
  card text,                                 -- the latest version's card
  note text,                                 -- what the latest version changed
  created_at text not null,
  updated_at text not null,
  room text                                  -- a document shared in a direct chat: that room
);
create table if not exists wakes (            -- a bot's timers; Squads starts a turn when one is due
  id integer primary key autoincrement,      -- shown as #id
  project text not null,
  bot text not null,
  note text not null,                        -- what the bot asked to be reminded of
  thread text,                               -- where its turn answers: a thread root, or the room
  due real not null,                         -- when it next goes off (Unix time)
  every integer,                             -- seconds between, for a recurring one
  until real,                                -- a recurring one stops after this (Unix time)
  fired integer not null default 0,          -- how many times it went off
  created_at text not null,
  room text,                                 -- a wake set in a direct chat goes off there
  foreign key (project, bot) references bots(project, name) on delete cascade
);
create table if not exists conversations (    -- exchanges between bots, each with a message budget
  id integer primary key autoincrement,      -- shown as 💬 #id
  project text not null references projects(name) on delete cascade,
  room_id text not null,
  thread text not null,                      -- its thread's root
  opener text not null,                      -- the bot that opened it (or asked, for an `ask`)
  topic text not null,
  kind text not null default 'talk',         -- talk | ask (a captain's private question)
  budget integer not null,                   -- messages allowed after the opening
  used integer not null default 0,           -- bot messages after the opening
  reason text,                               -- why the budget is above the default
  extended text not null default '[]',       -- JSON [{"bot", "why"}]: who used their one extension
  counts text not null default '{}',         -- JSON {bot: messages}: who is in it, and how much they said
  state text not null default 'open',        -- open | held (asked the user) | closed
  summary text,                              -- closing summary, or what the user is asked
  by text,                                   -- who closed it or asked the user (squads: nobody chose)
  task integer,                              -- the task whose thread it's in, if any
  created_at text not null,
  updated_at text not null
);
create index if not exists conversations_thread on conversations (thread);
create table if not exists links (            -- liaison between two squads' captains, made by the user
  id integer primary key autoincrement,
  a text not null,                           -- the two squads, a < b (their lowercase names)
  b text not null,
  room_id text not null,                     -- the liaison room: the user, the two captains, Squads
  state text not null default 'open',        -- open | closed (read-only, its history kept)
  created_at text not null,
  updated_at text not null,
  unique (a, b)
);
"""

# Columns added after a table was first created: (table, column, definition). A registry that
# lacks one gets it when Squads opens it.
MIGRATIONS: list[tuple[str, str, str]] = []

TASK_STATES = ("open", "assigned", "working", "review", "done", "blocked", "cancelled")
OPEN_STATES = ("open", "assigned", "working", "review", "blocked")  # tasks not finished


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Bot:
    squad: str  # its squad
    name: str
    mxid: str = ""
    agent: str | None = None
    model: str | None = None
    workspace: str | None = None
    scope: list[str] = field(default_factory=list)
    prompt: str | None = None
    access: str = "yolo"  # what most bots need: running their own commands, builds and servers
    about: str | None = None
    role: str | None = None
    captain: bool = False
    created_at: str = ""
    session: str | None = None
    session_hash: str | None = None
    mcp_hash: str | None = None
    imported: str | None = None  # the CLI conversation its session came from, if imported
    dm_room: str | None = None  # its direct chat with the user
    tools: list[str] | None = None  # the gateway's tool servers it gets: None, its model's defaults
    label: str | None = None  # its name as typed ("Dev"), for display; `name` is the lowercase key

    @property
    def shown(self) -> str:
        return self.label or self.name


@dataclass
class Link:
    """A liaison between two squads: their captains talk in its room, the user with them."""
    id: int
    a: str
    b: str
    room_id: str
    state: str = "open"
    created_at: str = ""
    updated_at: str = ""

    def other(self, squad: str) -> str:
        return self.b if squad == self.a else self.a

    def has(self, squad: str) -> bool:
        return squad in (self.a, self.b)


@dataclass
class Squad:
    name: str
    about: str | None = None
    workspace: str | None = None
    space_id: str | None = None
    room_id: str | None = None
    created_at: str = ""
    limits: dict = field(default_factory=dict)
    paused: str | None = None
    owner: str | None = None
    label: str | None = None  # its name as typed ("WebApp"), for display; `name` is the lowercase key
    tokenia: str | None = None  # the Tokenia its bots run on; None: the primary

    @property
    def shown(self) -> str:
        return self.label or self.name


@dataclass
class Account:
    mxid: str
    control_room: str | None = None
    created_at: str = ""
    suspended_at: str | None = None
    tokenias: list[str] | None = None  # the Tokenias it may use besides the primary's default; None: the primary only

    @property
    def name(self) -> str:
        return localpart(self.mxid)


@dataclass
class Doc:
    """A document a bot shared."""
    id: int
    squad: str
    bot: str
    title: str
    version: int
    state: str
    thread: str | None
    card: str | None
    note: str | None
    created_at: str
    updated_at: str
    room: str | None = None  # a direct chat, or the squad room


@dataclass
class Conversation:
    """An exchange between bots."""
    id: int
    squad: str
    room_id: str
    thread: str
    opener: str
    topic: str
    kind: str
    budget: int
    used: int
    reason: str | None
    extended: list
    counts: dict
    state: str
    summary: str | None
    by: str | None
    task: int | None
    created_at: str
    updated_at: str

    def extended_by(self, bot: str) -> bool:
        return any(e.get("bot") == bot for e in self.extended)

    def members(self) -> list[str]:
        return list(self.counts)


@dataclass
class Task:
    id: int
    squad: str
    title: str
    state: str
    owner: str | None
    created_by: str
    thread: str | None
    note: str | None
    created_at: str
    updated_at: str

    def line(self) -> str:
        owner = f" · {self.owner}" if self.owner else ""
        return f"#{self.id} {self.title} · {self.state}{owner}"


@dataclass
class Wake:
    id: int
    squad: str
    bot: str
    note: str
    thread: str | None
    due: float
    every: int | None
    until: float | None
    fired: int
    created_at: str
    room: str | None = None  # where it goes off: a direct chat, or the squad room


@dataclass
class Turn:
    response: str
    squad: str
    bot: str
    room_id: str
    thread: str | None = None
    reply_to: str | None = None
    status: str = "running"
    started_at: str = ""
    finished_at: str | None = None
    asker: str | None = None  # set for a captain's private `ask`: the answer goes to them
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None


@dataclass
class Usage:
    squad: str
    bot: str
    turns: int
    tokens: int
    cost_usd: float | None


class Registry:
    def __init__(self, path: Path | str, admin: str | None = None):
        """`admin`: the Squads admin, who always has an account."""
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma foreign_keys = on")
        self.db.executescript(SCHEMA)
        for table, column, definition in MIGRATIONS:
            columns = {r["name"] for r in self.db.execute(f"pragma table_info({table})")}
            if column not in columns:
                self.db.execute(f"alter table {table} add column {column} {definition}")
        if admin:
            self.db.execute("insert or ignore into accounts (mxid, created_at) values (?, ?)", (admin, now()))
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def _tables(self) -> set[str]:
        return {r[0] for r in self.db.execute("select name from sqlite_master where type = 'table'")}

    # kv

    def get(self, key: str) -> str | None:
        row = self.db.execute("select value from kv where key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set(self, key: str, value: str) -> None:
        self.db.execute("insert or replace into kv (key, value) values (?, ?)", (key, value))
        self.db.commit()

    def unset(self, key: str) -> None:
        self.db.execute("delete from kv where key = ?", (key,))
        self.db.commit()

    def keys(self, prefix: str) -> list[tuple[str, str]]:
        return [(r["key"], r["value"]) for r in
                self.db.execute("select key, value from kv where key like ? escape '\\'",
                                (prefix.replace("_", "\\_").replace("%", "\\%") + "%",))]

    # bots (each in one squad)

    def bot(self, squad: str, name: str) -> Bot | None:
        """A squad's bot by name, in any case."""
        row = self.db.execute("select * from bots where project = ? and name = ?",
                              (squad.lower(), name.lower())).fetchone()
        return _bot(row) if row else None

    def bots(self, squad: str | None = None) -> list[Bot]:
        """A squad's bots, captain first; or every bot."""
        if squad:
            rows = self.db.execute("select * from bots where project = ? order by captain desc, name", (squad,))
        else:
            rows = self.db.execute("select * from bots order by project, captain desc, name")
        return [_bot(r) for r in rows]

    def bot_by_mxid(self, squad: str, mxid: str) -> Bot | None:
        row = self.db.execute("select * from bots where project = ? and mxid = ?", (squad, mxid)).fetchone()
        return _bot(row) if row else None

    def bot_by_session(self, session: str) -> Bot | None:
        row = self.db.execute("select * from bots where session = ?", (session,)).fetchone()
        return _bot(row) if row else None

    def captain(self, squad: str) -> Bot | None:
        row = self.db.execute("select * from bots where project = ? and captain = 1", (squad,)).fetchone()
        return _bot(row) if row else None

    def set_dm_room(self, squad: str, name: str, room: str | None) -> None:
        """The bot's direct chat with the user, or None once it's closed."""
        self.db.execute("update bots set dm_room = ? where project = ? and name = ?", (room, squad, name))
        self.db.commit()

    def bot_by_dm(self, room: str) -> Bot | None:
        row = self.db.execute("select * from bots where dm_room = ?", (room,)).fetchone()
        return _bot(row) if row else None

    def save_bot(self, bot: Bot) -> None:
        """Save a bot's settings, role and captaincy (its session and token have their own setters).
        Making it captain takes the role from the squad's other bots."""
        if not bot.created_at:
            bot.created_at = now()
        with self.db:
            if bot.captain:
                self.db.execute("update bots set captain = 0 where project = ? and name != ?",
                                (bot.squad, bot.name))
            self.db.execute(
                "insert into bots (project, name, mxid, agent, model, workspace, scope, prompt, access,"
                " about, role, captain, created_at, tools, label)"
                " values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " on conflict (project, name) do update set"
                " agent = excluded.agent, model = excluded.model,"
                " workspace = excluded.workspace, scope = excluded.scope, prompt = excluded.prompt,"
                " access = excluded.access, about = excluded.about, role = excluded.role,"
                " captain = excluded.captain, tools = excluded.tools, label = excluded.label",
                (bot.squad, bot.name, bot.mxid, bot.agent, bot.model, bot.workspace,
                 json.dumps(bot.scope), bot.prompt, bot.access, bot.about, bot.role, int(bot.captain),
                 bot.created_at, None if bot.tools is None else json.dumps(bot.tools),
                 bot.label if bot.label and bot.label != bot.name else None),
            )

    def delete_bot(self, squad: str, name: str) -> None:
        self.db.execute("delete from bots where project = ? and name = ?", (squad, name))
        self.db.commit()

    def set_session(self, squad: str, bot: str, session: str | None, session_hash: str | None) -> None:
        self.db.execute("update bots set session = ?, session_hash = ? where project = ? and name = ?",
                        (session, session_hash, squad, bot))
        self.db.commit()

    def set_imported(self, squad: str, bot: str, imported: str | None) -> None:
        self.db.execute("update bots set imported = ? where project = ? and name = ?", (imported, squad, bot))
        self.db.commit()

    # squads

    def squad(self, name: str) -> Squad | None:
        """A squad by name, in any case."""
        row = self.db.execute("select * from projects where name = ?", (name.lower(),)).fetchone()
        return _squad(row) if row else None

    def squad_by_room(self, room_id: str) -> Squad | None:
        row = self.db.execute("select * from projects where room_id = ?", (room_id,)).fetchone()
        return _squad(row) if row else None

    def squads(self, owner: str | None = None) -> list[Squad]:
        """All squads, or one account's."""
        if owner:
            return [_squad(r) for r in self.db.execute(
                "select * from projects where owner = ? order by name", (owner,))]
        return [_squad(r) for r in self.db.execute("select * from projects order by name")]

    # accounts

    def account(self, mxid: str) -> Account | None:
        row = self.db.execute("select * from accounts where mxid = ?", (mxid,)).fetchone()
        return _account(row) if row else None

    def accounts(self) -> list[Account]:
        return [_account(r) for r in self.db.execute("select * from accounts order by created_at, mxid")]

    def account_by_control_room(self, room_id: str) -> Account | None:
        row = self.db.execute("select * from accounts where control_room = ?", (room_id,)).fetchone()
        return _account(row) if row else None

    def save_account(self, account: Account) -> None:
        if not account.created_at:
            account.created_at = now()
        self.db.execute(
            "insert into accounts (mxid, control_room, created_at, suspended_at, tokenias) values (?, ?, ?, ?, ?)"
            " on conflict (mxid) do update set control_room = excluded.control_room,"
            " suspended_at = excluded.suspended_at, tokenias = excluded.tokenias",
            (account.mxid, account.control_room, account.created_at, account.suspended_at,
             json.dumps(account.tokenias) if account.tokenias is not None else None))
        self.db.commit()

    def delete_account(self, mxid: str) -> None:
        self.db.execute("delete from accounts where mxid = ?", (mxid,))
        self.db.commit()

    def delete_squad(self, name: str) -> None:
        """Forget a squad: its bots, tasks, turns and board (the Matrix side is the caller's)."""
        with self.db:
            self.db.execute("delete from turns where project = ?", (name,))
            self.db.execute("delete from kv where key in (?, ?, ?)", (BOARD + name, RESUMED + name, MARKED + name))
            self.db.execute("delete from kv where key in (select ? || room_id from projects where name = ?)",
                            (ROOM_HELD, name))
            for prefix in (SENT_FILE, GONE_FILES):  # `/` is in no squad's name
                self.db.execute("delete from kv where substr(key, 1, ?) = ?", (len(prefix) + len(name) + 1,
                                                                              f"{prefix}{name}/"))
            self.db.execute("delete from projects where name = ?", (name,))  # bots and tasks cascade

    def save_squad(self, squad: Squad) -> None:
        if not squad.created_at:
            squad.created_at = now()
        self.db.execute(
            "insert into projects (name, about, workspace, space_id, room_id, created_at,"
            " limits, paused, owner, label, tokenia) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) on conflict (name)"
            " do update set about = excluded.about, workspace = excluded.workspace, space_id = excluded.space_id,"
            " room_id = excluded.room_id,"
            " limits = excluded.limits, paused = excluded.paused, owner = excluded.owner, label = excluded.label,"
            " tokenia = excluded.tokenia",
            (squad.name, squad.about, squad.workspace, squad.space_id, squad.room_id,
             squad.created_at, json.dumps(squad.limits),
             squad.paused, squad.owner, squad.label if squad.label and squad.label != squad.name else None,
             squad.tokenia or None),
        )
        self.db.commit()

    # turns

    def add_turn(self, turn: Turn) -> None:
        if not turn.started_at:
            turn.started_at = now()
        self.db.execute(
            "insert or replace into turns"
            " (response, project, bot, room_id, thread, reply_to, asker, status, started_at)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (turn.response, turn.squad, turn.bot, turn.room_id, turn.thread, turn.reply_to, turn.asker,
             turn.status, turn.started_at),
        )
        self.db.commit()

    def finish_turn(self, response: str, status: str = "completed", usage: dict | None = None) -> None:
        usage = usage or {}
        cached = (usage.get("input_tokens_details") or {}).get("cached_tokens")
        self.db.execute(
            "update turns set status = ?, finished_at = ?, input_tokens = ?, output_tokens = ?,"
            " cached_tokens = ?, total_tokens = ?, cost_usd = ? where response = ?",
            (status, now(), usage.get("input_tokens"), usage.get("output_tokens"), cached,
             usage.get("total_tokens"), usage.get("cost_usd"), response),
        )
        self.db.commit()

    def turns_since(self, squad: str, since: str) -> int:
        return self.db.execute("select count(*) from turns where project = ? and started_at >= ?",
                               (squad, since)).fetchone()[0]

    def usage(self, since: str, squad: str | None = None) -> list[Usage]:
        sql = ("select project, bot, count(*) as turns, coalesce(sum(total_tokens), 0) as tokens,"
               " sum(cost_usd) as cost_usd from turns where started_at >= ?")
        args: list = [since]
        if squad:
            sql, args = sql + " and project = ?", args + [squad]
        rows = self.db.execute(sql + " group by project, bot order by project, turns desc, bot", args)
        return [Usage(**_fields(r)) for r in rows]

    def recent_turns(self, squad: str, limit: int = 10) -> list[Turn]:
        rows = self.db.execute("select * from turns where project = ? order by started_at desc limit ?",
                               (squad, limit))
        return [Turn(**_fields(r)) for r in rows]

    def running_turns(self, squad: str | None = None, bot: str | None = None) -> list[Turn]:
        sql, args = "select * from turns where status = 'running'", []
        if squad:
            sql, args = sql + " and project = ?", args + [squad]
        if bot:
            sql, args = sql + " and bot = ?", args + [bot]
        return [Turn(**_fields(r)) for r in self.db.execute(sql + " order by started_at", args)]

    # Squads MCP tokens

    def set_mcp_token(self, squad: str, bot: str, token: str) -> None:
        self.db.execute("update bots set mcp_hash = ? where project = ? and name = ?",
                        (token_hash(token), squad, bot))
        self.db.commit()

    def clear_mcp_token(self, squad: str, bot: str) -> None:
        self.db.execute("update bots set mcp_hash = null where project = ? and name = ?", (squad, bot))
        self.db.commit()

    def bot_by_token(self, token: str) -> Bot | None:
        row = self.db.execute("select * from bots where mcp_hash = ?", (token_hash(token),)).fetchone()
        return _bot(row) if row else None

    # tasks

    def add_task(self, squad: str, title: str, created_by: str, owner: str | None = None) -> Task:
        stamp = now()
        cur = self.db.execute(
            "insert into tasks (project, title, state, owner, created_by, created_at, updated_at)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (squad, title, "assigned" if owner else "open", owner, created_by, stamp, stamp))
        self.db.commit()
        return self.task(cur.lastrowid)

    def task(self, task_id: int) -> Task | None:
        row = self.db.execute("select * from tasks where id = ?", (task_id,)).fetchone()
        return Task(**_fields(row)) if row else None

    def task_by_thread(self, thread: str) -> Task | None:
        row = self.db.execute("select * from tasks where thread = ?", (thread,)).fetchone()
        return Task(**_fields(row)) if row else None

    def tasks(self, squad: str, states: tuple[str, ...] | None = None) -> list[Task]:
        sql, args = "select * from tasks where project = ?", [squad]
        if states:
            sql += f" and state in ({','.join('?' * len(states))})"
            args += list(states)
        return [Task(**_fields(r)) for r in self.db.execute(sql + " order by id", args)]

    def update_task(self, task: Task) -> None:
        task.updated_at = now()
        self.db.execute("update tasks set title = ?, state = ?, owner = ?, thread = ?, note = ?, updated_at = ?"
                        " where id = ?", (task.title, task.state, task.owner, task.thread, task.note,
                                          task.updated_at, task.id))
        self.db.commit()

    # documents

    def add_doc(self, squad: str, bot: str, title: str) -> Doc:
        stamp = now()
        cur = self.db.execute("insert into docs (project, bot, title, created_at, updated_at) values (?, ?, ?, ?, ?)",
                              (squad, bot, title, stamp, stamp))
        self.db.commit()
        return self.doc(cur.lastrowid)

    def drop_doc(self, doc_id: int) -> None:
        """A document that never got its first version written."""
        self.db.execute("delete from docs where id = ?", (doc_id,))
        self.db.commit()

    def doc(self, doc_id: int) -> Doc | None:
        row = self.db.execute("select * from docs where id = ?", (doc_id,)).fetchone()
        return Doc(**_fields(row)) if row else None

    def doc_by_thread(self, thread: str) -> Doc | None:
        row = self.db.execute("select * from docs where thread = ? order by updated_at desc", (thread,)).fetchone()
        return Doc(**_fields(row)) if row else None

    def docs(self, squad: str, states: tuple[str, ...] | None = None) -> list[Doc]:
        sql, args = "select * from docs where project = ?", [squad]
        if states:
            sql += f" and state in ({','.join('?' * len(states))})"
            args += list(states)
        return [Doc(**_fields(r)) for r in self.db.execute(sql + " order by updated_at desc, id desc", args)]

    def update_doc(self, doc: Doc) -> None:
        doc.updated_at = now()
        self.db.execute("update docs set title = ?, version = ?, state = ?, thread = ?, card = ?, note = ?,"
                        " room = ?, updated_at = ? where id = ?", (doc.title, doc.version, doc.state, doc.thread,
                                                                   doc.card, doc.note, doc.room, doc.updated_at,
                                                                   doc.id))
        self.db.commit()

    # conversations between bots

    @staticmethod
    def _conversation(row) -> Conversation:
        d = _fields(row)
        d["extended"] = json.loads(d["extended"] or "[]")
        d["counts"] = json.loads(d["counts"] or "{}")
        return Conversation(**d)

    # liaison

    def add_link(self, a: str, b: str, room_id: str) -> Link:
        a, b = sorted((a, b))
        stamp = now()
        cur = self.db.execute("insert into links (a, b, room_id, state, created_at, updated_at)"
                              " values (?, ?, ?, 'open', ?, ?)", (a, b, room_id, stamp, stamp))
        self.db.commit()
        return Link(cur.lastrowid, a, b, room_id, "open", stamp, stamp)

    def link(self, a: str, b: str) -> Link | None:
        a, b = sorted((a, b))
        row = self.db.execute("select * from links where a = ? and b = ?", (a, b)).fetchone()
        return Link(**_fields(row)) if row else None

    def link_by_room(self, room_id: str) -> Link | None:
        row = self.db.execute("select * from links where room_id = ?", (room_id,)).fetchone()
        return Link(**_fields(row)) if row else None

    def links(self, squad: str | None = None) -> list[Link]:
        """All links, or one squad's."""
        sql, args = "select * from links", ()
        if squad:
            sql, args = sql + " where a = ? or b = ?", (squad, squad)
        return [Link(**_fields(r)) for r in self.db.execute(sql + " order by a, b", args)]

    def set_link_state(self, link: Link, state: str) -> None:
        link.state, link.updated_at = state, now()
        self.db.execute("update links set state = ?, updated_at = ? where id = ?", (state, link.updated_at, link.id))
        self.db.commit()
        if state != "open":  # nobody can speak there: what waited for the user goes too
            self.unset(ROOM_HELD + link.room_id)

    def delete_link(self, link: Link) -> None:
        self.db.execute("delete from links where id = ?", (link.id,))
        self.db.commit()
        self.unset(ROOM_HELD + link.room_id)

    def add_conversation(self, squad: str, room_id: str, thread: str, opener: str, topic: str, budget: int,
                         members: list[str], reason: str | None = None, kind: str = "talk",
                         task: int | None = None) -> Conversation:
        stamp = now()
        counts = {name: 0 for name in dict.fromkeys([opener, *members])}
        cur = self.db.execute(
            "insert into conversations (project, room_id, thread, opener, topic, kind, budget, reason, counts, task,"
            " created_at, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (squad, room_id, thread, opener, topic, kind, budget, reason, json.dumps(counts), task, stamp, stamp))
        self.db.commit()
        return self.conversation(cur.lastrowid)

    def conversation(self, conversation_id: int) -> Conversation | None:
        row = self.db.execute("select * from conversations where id = ?", (conversation_id,)).fetchone()
        return self._conversation(row) if row else None

    def conversation_in(self, thread: str) -> Conversation | None:
        """The latest conversation in a thread, whatever its state."""
        row = self.db.execute("select * from conversations where thread = ? and kind = 'talk'"
                              " order by id desc limit 1", (thread,)).fetchone()
        return self._conversation(row) if row else None

    def conversations(self, squad: str | None = None, states: tuple[str, ...] | None = None,
                      limit: int | None = None, room: str | None = None) -> list[Conversation]:
        """A squad's conversations, or all; `room`: only that room's (a liaison room's)."""
        sql, args = "select * from conversations where 1", []
        if squad:
            sql += " and project = ?"
            args.append(squad)
        if room:
            sql += " and room_id = ?"
            args.append(room)
        if states:
            sql += f" and state in ({','.join('?' * len(states))})"
            args += list(states)
        sql += " order by id desc" + (f" limit {int(limit)}" if limit else "")
        return [self._conversation(r) for r in self.db.execute(sql, args)]

    def update_conversation(self, c: Conversation) -> None:
        c.updated_at = now()
        self.db.execute("update conversations set opener = ?, topic = ?, budget = ?, used = ?, reason = ?, extended = ?,"
                        " counts = ?, state = ?, summary = ?, by = ?, updated_at = ? where id = ?",
                        (c.opener, c.topic, c.budget, c.used, c.reason, json.dumps(c.extended), json.dumps(c.counts),
                         c.state, c.summary, c.by, c.updated_at, c.id))
        self.db.commit()

    # wakes

    def add_wake(self, squad: str, bot: str, note: str, thread: str | None, due: float,
                 every: int | None = None, until: float | None = None, room: str | None = None) -> Wake:
        cur = self.db.execute(
            "insert into wakes (project, bot, note, thread, due, every, until, created_at, room)"
            " values (?, ?, ?, ?, ?, ?, ?, ?, ?)", (squad, bot, note, thread, due, every, until, now(), room))
        self.db.commit()
        return self.wake(cur.lastrowid)

    def wake(self, wake_id: int) -> Wake | None:
        row = self.db.execute("select * from wakes where id = ?", (wake_id,)).fetchone()
        return Wake(**_fields(row)) if row else None

    def wakes(self, squad: str | None = None, bot: str | None = None) -> list[Wake]:
        sql, args = "select * from wakes where 1", []
        if squad:
            sql, args = sql + " and project = ?", args + [squad]
        if bot:
            sql, args = sql + " and bot = ?", args + [bot]
        return [Wake(**_fields(r)) for r in self.db.execute(sql + " order by due", args)]

    def wake_fired(self, wake_id: int, next_due: float | None) -> None:
        """It went off: due again at `next_due`, or gone (a one-time wake, or past its `until`)."""
        if next_due is None:
            self.db.execute("delete from wakes where id = ?", (wake_id,))
        else:
            self.db.execute("update wakes set due = ?, fired = fired + 1 where id = ?", (next_due, wake_id))
        self.db.commit()

    def delete_wake(self, wake_id: int) -> None:
        self.db.execute("delete from wakes where id = ?", (wake_id,))
        self.db.commit()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _fields(row: sqlite3.Row) -> dict:
    """A row as its dataclass's fields: the tables' `project` column is a squad (`squad`)."""
    data = dict(row)
    if "project" in data:
        data["squad"] = data.pop("project")
    return data


def _known(cls, row: sqlite3.Row) -> dict:
    """A row's columns that `cls` has a field for: a column an older version used is left out."""
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in _fields(row).items() if k in names}


def _bot(row: sqlite3.Row) -> Bot:
    data = _known(Bot, row)
    data["scope"] = json.loads(data["scope"] or "[]")
    data["captain"] = bool(data["captain"])
    data["tools"] = json.loads(data["tools"]) if data.get("tools") is not None else None
    return Bot(**data)


def _account(row: sqlite3.Row) -> Account:
    data = _known(Account, row)
    raw = data.get("tokenias")
    try:
        data["tokenias"] = json.loads(raw) if raw else None
    except ValueError:
        data["tokenias"] = None
    return Account(**data)


def _squad(row: sqlite3.Row) -> Squad:
    data = _known(Squad, row)
    data["limits"] = json.loads(data.get("limits") or "{}")
    return Squad(**data)
