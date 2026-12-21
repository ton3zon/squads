"""What the user can do to squads and their bots, independent of Matrix details.

A squad has one room, a workspace, its bots and its tasks; every bot belongs to one squad, and may
have a workspace and a direct chat of its own.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import os
import re
import stat
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Protocol

from . import agents, safefs, toolbox
from .config import FILES_MARK, Config, visible_dir
from .errors import TokeniaError, UserError
from .gateways import Gateways
from .governor import LIMIT_HELP, LIMIT_KEYS, Governor
from .keys import JOINED, MARKED
from .mxids import localpart
from .registry import Bot, Registry, Squad, now
from .toolbox import Toolbox
from .tuning import T

log = logging.getLogger("squads.service")
SESSION_ID = re.compile(r"(claude|codex|cursor|opencode):([A-Za-z0-9_-]{1,128})")  # a CLI conversation
MARK = "🔶"  # Element names of a squad on another Tokenia end with it and the Tokenia's name

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$", re.I)  # any case as typed; kept lowercase
ACCESS = ("none", "ro", "yolo")
BOT_KEYS = ("agent", "model", "access", "role", "about", "prompt", "workspace", "scope", "tools")
SQUAD_KEYS = ("about", "workspace", "tokenia")


def lowered(*params: str):
    """Squads' and bots' names may be typed in any case, and are kept lowercase: these arguments
    are lowercased before the method sees them."""
    def wrap(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def inner(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            for p in params:
                if isinstance(bound.arguments.get(p), str):
                    bound.arguments[p] = bound.arguments[p].lower()
            return fn(*bound.args, **bound.kwargs)
        return inner
    return wrap


class MatrixOps(Protocol):
    """The Matrix side effects the service needs (implemented in matrix.py, faked in tests)."""

    async def ensure_bot_user(self, mxid: str, displayname: str) -> None: ...
    async def create_squad_rooms(self, name: str, about: str | None, owner: str | None = None,
                                   label: str | None = None) -> tuple[str, str]: ...
    async def set_room_name(self, room_id: str, name: str) -> None: ...
    async def join(self, mxid: str, room_id: str) -> None: ...
    async def leave(self, mxid: str, room_id: str) -> None: ...
    async def set_read_only(self, room_id: str, read_only: bool) -> None: ...
    async def remove_rooms(self, room_ids: list[str], name: str, user: str | None = None) -> None: ...
    async def notice(self, room_id: str, text: str, mention: str | None = None,
                     thread: str | None = None, mentions: list[str] | None = None, for_bots: bool = True) -> str: ...
    async def open_direct_chat(self, bot_mxid: str, user: str, name: str, topic: str,
                               space: str | None = None) -> str: ...
    async def close_direct_chat(self, bot_mxid: str, room: str, user: str, reason: str) -> None: ...


class Sessions(Protocol):
    """The bots' agent sessions (implemented by router.Router), and the Tokenias they run on."""

    gateways: Gateways

    async def drop(self, squad: str, bot: str, remove: bool = False, keep: bool = False) -> str | None: ...
    async def stop(self, squad: str, bot: str) -> int: ...
    async def adopt(self, squad: Squad, bot: Bot, session: str, workspace: str | None) -> dict: ...
    def in_thread(self, squad: str, bot: str, thread: str) -> None: ...
    def compact(self, squad: Squad, bot: Bot, keep: str | None = None) -> bool: ...
    async def context(self, squad: Squad, bot: Bot) -> dict | None: ...


# Returns {agent: [model ids]} from Tokenia, or None when Tokenia cannot be reached.
AgentModels = Callable[[], Awaitable[dict[str, list[str]] | None]]


def one_change_at_a_time(fn):
    """Adding, copying and changing bots wait for each other: an exclusive tool server is checked free,
    and only saved for the bot several awaits later, so two at once could both take it."""
    @functools.wraps(fn)
    async def inner(self, *args, **kwargs):
        async with self._bot_changes:
            return await fn(self, *args, **kwargs)
    return inner


class Squads:
    def __init__(self, config: Config, registry: Registry, matrix: MatrixOps, agent_models: AgentModels,
                 sessions: Sessions, governor: Governor | None = None):
        self.config = config
        self.registry = registry
        self.matrix = matrix
        self.agent_models = agent_models
        self.sessions = sessions
        self.governor = governor or Governor(config, registry, matrix)
        # Called when a bot leaves its squad (tools.SquadTools.release_tasks: its open tasks reopen).
        self.on_member_left: Callable[[str, str], Awaitable[None]] | None = None
        self.liaison = None  # liaison.Liaison: links follow captains, renames and deletions
        self._dm_locks: dict[str, asyncio.Lock] = {}  # per squad: one opening of direct chats at a time
        self._bot_changes = asyncio.Lock()  # one_change_at_a_time

    # Tokenias

    @property
    def gateways(self) -> Gateways:
        """Squads' Tokenias: the router's."""
        return self.sessions.gateways

    @property
    def several(self) -> bool:
        """Whether the config names more than one Tokenia: only then are they shown and chosen."""
        return len(self.config.tokenia_specs()) > 1

    def allowed_tokenias(self, owner: str | None) -> list[str]:
        return self.gateways.allowed(self.registry, owner)

    def tokenia_refusal(self, squad: Squad) -> str | None:
        return tokenia_refusal(self.config, self.registry, self.gateways, squad)

    async def models_for(self, squad_name: str, primary: AgentModels | None = None) -> dict[str, list[str]] | None:
        """The agents and models a squad's bots may have: its Tokenia's. `primary`: how the
        primary's are asked (the service's own if not given)."""
        gateway = self.gateways.of(self.registry.squad(squad_name))
        if gateway is None or gateway.primary:
            return await (primary or self.agent_models)()
        return await gateway.client.agent_models()

    def toolbox_of(self, squad_name: str) -> Toolbox:
        """A squad's Tokenia's tool servers; the primary's if it's unknown."""
        return (self.gateways.of(self.registry.squad(squad_name)) or self.gateways.primary).toolbox

    def _choose_tokenia(self, owner: str, value: str | None, squad: Squad | None = None) -> str | None:
        """The Tokenia `tokenia=` names for a squad: one the owner may use, and for a squad
        with bots only the one it has. Empty: the primary, or the account's first if it may not use
        that. Returns what's stored: None for the primary unless named."""
        name = (value or "").strip().lower()
        if squad and name == tokenia_name(self.config, squad):
            return squad.tokenia  # unchanged, allowed or not
        allowed = self.allowed_tokenias(owner)
        stored: str | None = name
        if not name:  # the primary, or the account's first if it may not use that
            if not allowed:
                raise UserError("This account may use no Tokenia: ask the admin.")
            name = self.config.primary_tokenia if self.config.primary_tokenia in allowed else allowed[0]
            stored = None if name == self.config.primary_tokenia else name
        if name not in self.config.tokenia_specs():
            raise UserError(f"Squads has no Tokenia `{name}`. Yours: {', '.join(allowed) or 'none'}.")
        if name not in allowed:
            raise UserError(f"`{name}` isn't one of the Tokenias this account may use ({', '.join(allowed) or 'none'}): "
                            "ask the admin.")
        if squad and name == tokenia_name(self.config, squad):
            return squad.tokenia  # the one it has, said another way (empty for the primary): unchanged
        if squad and self.registry.bots(squad.name):  # whatever named the new one, empty included
            raise UserError(f"**{squad.shown}**'s Tokenia can't change while it has bots: their conversations live "
                            f"in {tokenia_name(self.config, squad)}. Remove its bots first.")
        return stored

    def _folder_notes(self, squad: Squad | None, paths: list[str]) -> list[str]:
        """Warnings about folders given for a squad or bot: one that doesn't exist yet; and on a Tokenia
        with a root, one outside it, where Squads doesn't read. Such a folder is fine when that
        Tokenia's own Linux user reaches it (a bot taken over with its own folder, say): Squads just can't
        check it, nor post files from it."""
        spec = self.config.tokenia_spec(squad.tokenia) if squad else None
        notes = []
        for path in paths:
            # Outside a root, the same note whether the folder is there or not: what's there for Squads'
            # user is none of another account's business.
            if spec is not None and spec.root is not None and not spec.keeps(Path(path)):
                notes.append(f"Squads won't read in `{path}`: it's outside `{spec.root}`, the folder it shares "
                             f"with Tokenia {spec.name}. That's fine if Tokenia {spec.name} can reach it; files there "
                             "go to the chat once a bot copies them into the squad's files folder.")
            elif not visible_dir(Path(path)):  # False too where Squads may not look
                notes.append(f"Folder `{path}` doesn't exist yet.")
        return notes

    def _usable(self, squad: Squad) -> None:
        if why := self.tokenia_refusal(squad):
            raise UserError(f"**{squad.shown}** can't have new bots now. {why}")

    # squads

    async def open_squad(self, name: str, opts: dict[str, str], owner: str | None = None) -> tuple[Squad, list[str]]:
        """A new squad, owned by `owner` (the admin if not given)."""
        owner = owner or self.config.admin
        label, name = name, check_name(name, "squad")
        if name.endswith("-squad") or name.startswith("squads-control"):
            raise UserError(f"`{name}` would take a room address Squads uses (a squad's room is `#<name>-squad`, "
                            "a control room `#squads-control…`). Pick another name.")
        self._known(opts, SQUAD_KEYS)
        if self.registry.squad(name):
            raise UserError(f"There is already a squad called `{name}`.")
        workspace = folder(opts.get("workspace"))
        tokenia = self._choose_tokenia(owner, opts.get("tokenia"))
        warnings = self._folder_notes(Squad(name=name, tokenia=tokenia), [workspace] if workspace else [])
        space_id, room_id = await self.matrix.create_squad_rooms(name, opts.get("about"), owner, label=label)
        squad = Squad(name=name, about=opts.get("about") or None, workspace=workspace,
                        space_id=space_id, room_id=room_id, created_at=now(), owner=owner, label=label,
                        tokenia=tokenia)
        if self.registry.squad(name):  # opened elsewhere meanwhile (the page and a command at once)
            await self.matrix.remove_rooms([room_id, space_id], name, owner)
            raise UserError(f"There is already a squad called `{name}`.")
        self.registry.save_squad(squad)
        warnings += await self.mark_rooms(name)  # on another Tokenia: its names carry the mark
        return squad, warnings

    @lowered("name")
    async def delete_squad(self, name: str, confirmed: bool, keep: bool = False,
                           before_rooms: Callable[[], Awaitable[None]] | None = None) -> tuple[list[str], list[str]]:
        """Remove a squad for good: its bots and their sessions, its tasks, and its space and room.
        Everyone leaves them, the user included, and their addresses are freed for a new squad. With
        `keep`, its bots' conversations stay in Tokenia; imported ones always do. Returns the
        bots' names, and notes on the conversations kept."""
        squad = self._squad(name)
        bots = self.registry.bots(name)
        if not confirmed:
            raise UserError(f"This removes **{name}** for good: {len(bots)} bot(s), their sessions, the "
                            f"squad's tasks, and its room with its history. To go ahead: "
                            f"`squad delete {name} confirm` (add `keep` to keep the bots' conversations).")
        squad.paused = DELETING  # no new turns while its bots go, one by one
        self.registry.save_squad(squad)
        for bot in bots:  # all of them stop before any session goes: none can wake another meanwhile
            await self.sessions.stop(name, bot.name)
        notes = []
        for bot in bots:
            try:
                kept = await self._drop_bot(squad, bot, keep)
            except UserError as e:  # what went already is said, and a new try picks up the rest
                done = [b.name for b in bots[:bots.index(bot)]]
                raise UserError(" ".join([str(e), *notes] + ([f"Removed already: {', '.join(done)}. Deleting "
                                         f"**{name}** again finishes it; until then it stays paused."]
                                         if done else []))) from None
            if kept:
                notes.append(kept_note(bot, kept))
            if squad.room_id:
                await self.matrix.leave(bot.mxid, squad.room_id)
            await self.close_direct_chat(squad, bot, f"{name} was deleted.")
            if self.liaison:  # out of the squad's liaison rooms, as it goes
                await self.liaison.bot_leaving(name, bot.mxid)
        if before_rooms:  # every bot is gone, so the delete won't stop half way now; Squads is still in its rooms
            await before_rooms()
        if self.liaison:  # its links close, their rooms read-only
            await self.liaison.squad_deleted(squad)
        await self.matrix.remove_rooms([r for r in (squad.room_id, squad.space_id) if r], name,
                                       self.config.owner_of(squad))
        self.registry.delete_squad(name)
        # Its folders, reached from a folder only Squads' user controls without following a link: on a
        # Tokenia with a root, its user may write the folders above them and leave a link there.
        files = self.config.files_root_for(squad.tokenia) / name  # files sent in its room, if Squads made the folder
        top, names = self.config.safe_place(files, squad.tokenia)
        if await asyncio.to_thread(marked, top, names):
            notes += await remove_folder(top, names, files, "its files folder")
        documents = self.config.docs_root / name  # Squads' own copies of its documents
        notes += await remove_folder(self.config.docs_root, [name], documents, "its documents")
        if not squad.workspace:  # the folder Squads made for it: its files go too, not to a later squad
            default = self.config.workspaces_for(squad.tokenia) / name
            top, names = self.config.safe_place(default, squad.tokenia)
            notes += await remove_folder(top, names, default, "its workspace")
        return [b.name for b in bots], notes

    async def _drop_bot(self, squad: Squad, bot: Bot, keep: bool) -> str | None:
        """Remove a bot with its session, or keeping its conversation: an imported one always is."""
        try:
            return await self.sessions.drop(squad.name, bot.name, remove=True, keep=keep or bool(bot.imported))
        except TokeniaError as e:
            raise UserError(f"Tokenia couldn't set **{bot.name}**'s conversation aside ({e.message}), so "
                            "it wasn't removed. Try again in a moment.") from None
        except (TimeoutError, OSError) as e:  # Tokenia down: aiohttp's errors are OSErrors
            raise UserError(f"Tokenia didn't answer ({e}), so **{bot.name}** wasn't removed. Try again in "
                            "a moment.") from None

    @lowered("name")
    async def set_squad(self, name: str, opts: dict[str, str]) -> tuple[Squad, list[str]]:
        squad = self._squad(name)
        allowed = {*SQUAD_KEYS, *LIMIT_KEYS, "on_limit", "direct_chats", "name"}
        if set(opts) - allowed or not opts:
            raise UserError(f"Settings: about, workspace, {', '.join(LIMIT_KEYS)} (0 = no limit), "
                            "on_limit=wait|continue, direct_chats=on|off, name= (its case only)"
                            + (", tokenia= (while it has no bots)." if self.several else "."))
        warnings = []
        relabel = "name" in opts and new_case(squad.name, opts["name"], "squad", squad.shown)
        if relabel:
            squad.label = relabel
        limits = dict(squad.limits)
        if "on_limit" in opts:  # after a plan's usage limit resets, carry on by themselves or wait for you
            choice = opts["on_limit"].strip().lower()
            if choice not in ("wait", "continue", ""):
                raise UserError("`on_limit` is `wait` (the bots wait for you once a usage limit resets; the "
                                "default) or `continue` (they carry on by themselves).")
            limits.pop("on_limit", None)
            if choice == "continue":
                limits["on_limit"] = "continue"
        if "direct_chats" in opts:  # a chat with each bot, from 2 bots on (the default)
            choice = opts["direct_chats"].strip().lower()
            if choice not in ("on", "off", ""):
                raise UserError("`direct_chats` is `on` (each bot gets a direct chat with you once the squad has "
                                "2 or more bots; the default) or `off` (no new ones; open ones stay).")
            limits.pop("direct_chats", None)
            if choice == "off":
                limits["direct_chats"] = "off"
        for key in LIMIT_KEYS:
            if key in opts:
                value = opts[key].replace(",", "").replace("_", "")
                if not value:  # `chain=`: back to the default (Settings)
                    limits.pop(key, None)
                    continue
                if not value.isdigit():
                    raise UserError(f"`{key}` is a whole number, 0 for no limit ({LIMIT_HELP[key]}).")
                limits[key] = int(value)
        squad.limits = limits
        if "about" in opts:
            squad.about = opts["about"] or None
        moved = False
        if "tokenia" in opts:
            tokenia = self._choose_tokenia(self.config.owner_of(squad), opts["tokenia"], squad)
            moved, squad.tokenia = tokenia != squad.tokenia, tokenia
        if "workspace" in opts:
            squad.workspace = folder(opts["workspace"])
        if "workspace" in opts or moved:
            warnings += self._folder_notes(squad, [squad.workspace] if squad.workspace else [])
        self.registry.save_squad(squad)
        if relabel:
            warnings += await self._rename_rooms(squad)
        if moved:
            warnings += await self.mark_rooms(squad.name)
            if self.liaison:
                await self.liaison.renamed(squad.name)
        if self.direct_chats_on(squad):
            await self.open_direct_chats(name)
        return squad, warnings

    def mark(self, squad: Squad) -> str:
        """What Element's names of a squad on another Tokenia than the primary end with: " 🔶lab";
        "" on the primary."""
        tokenia = squad.tokenia
        return f" {MARK}{tokenia}" if tokenia and tokenia != self.config.primary_tokenia else ""

    def bot_display(self, bot: Bot, squad: Squad) -> str:
        """A bot's display name: as it's written, and the squad's mark."""
        return bot.shown + self.mark(squad)

    async def mark_rooms(self, name: str) -> list[str]:
        """Give a squad's space, room, direct chats and bots the mark of its Tokenia, or take it off,
        if they don't have it as it should be now (`marked:<squad>` says what they have)."""
        squad = self.registry.squad(name)
        if not squad:
            return []
        want = self.mark(squad)
        if (self.registry.get(MARKED + name) or "") == want:
            return []
        warnings = await self._rename_rooms(squad)
        for bot in self.registry.bots(name):
            try:
                await self.matrix.ensure_bot_user(bot.mxid, self.bot_display(bot, squad))
            except Exception as e:
                log.warning("couldn't rename %s: %s", bot.mxid, e)
                warnings.append(f"Element still shows {bot.shown}'s old name.")
        if not warnings:
            self.registry.set(MARKED + name, want)
        return warnings

    async def _rename_rooms(self, squad: Squad, only: Bot | None = None) -> list[str]:
        """After a change of case or Tokenia: the names Element shows for the squad's space
        and room and the bots' direct chats (or only `only`'s chat)."""
        mark = self.mark(squad)
        rooms = [] if only else [(squad.space_id, squad.shown + mark), (squad.room_id, f"{squad.shown} · squad{mark}")]
        rooms += [(b.dm_room, dm_name(b, squad, mark)) for b in ([only] if only else self.registry.bots(squad.name))]
        failed = []
        for room, name in rooms:
            if room:
                try:
                    await self.matrix.set_room_name(room, name)
                except Exception as e:
                    log.warning("couldn't rename %s: %s", room, e)
                    failed.append(name)
        return [f"Element still shows the old name for: {', '.join(failed)}."] if failed else []

    @lowered("name")
    async def pause_squad(self, name: str) -> Squad:
        squad = self._squad(name)
        if squad.paused:
            raise UserError(f"`{name}` is already paused: {squad.paused}.")
        await self.governor.pause(squad, "paused by you", by_user=True)
        return self.registry.squad(name)

    @lowered("name")
    async def resume_squad(self, name: str) -> Squad:
        squad = self._squad(name)
        if not squad.paused:
            raise UserError(f"`{name}` isn't paused.")
        if why := self.tokenia_refusal(squad):  # only the admin can let it go on
            raise UserError(why)
        await self.governor.resume(squad)
        return squad

    @lowered("name")
    def _squad(self, name: str) -> Squad:
        squad = self.registry.squad(name)
        if not squad:
            raise UserError(f"No squad called `{name}`. `squad list` shows them.")
        return squad

    # bots

    @lowered("squad_name")
    @one_change_at_a_time
    async def add_bot(self, squad_name: str, name: str, opts: dict[str, str],
                      captain: bool = False, prompt_is_text: bool = False) -> tuple[Bot, list[str]]:
        squad = self._squad(squad_name)
        self._usable(squad)
        label, name = name, check_name(name, "bot")
        self._name_free(squad, name)
        if self.registry.bot(squad_name, name):
            raise UserError(f"**{squad_name}** already has a bot called `{name}`. "
                            f"Use `bot set {squad_name} {name} …` to change it.")
        session = (opts.pop("session", None) or "").strip()
        if session:
            opts = self._import_opts(session, opts)
        if "agent" not in opts:
            raise UserError("A bot needs an agent: `agent=claude`, `agent=codex`, `agent=cursor` or `agent=opencode`.")
        bot = Bot(squad=squad_name, name=name, mxid=self.config.bot_user(squad_name, name), created_at=now(),
                  label=label)
        warnings = await self._apply_bot_opts(bot, opts, prompt_is_text)
        # What can refuse goes before the import: a conversation isn't taken over for no bot.
        warnings += await self._prepare(squad, bot, captain)
        exchange = None
        if session:
            more, exchange = await self._import(squad, bot, session)
            warnings += more
            bot.imported = session
        warnings += await self._place(squad, bot)  # records the session too, before it joins
        if session and squad.room_id:
            await self._post_left_off(squad, bot, session, exchange)
        return bot, warnings

    async def _post_left_off(self, squad: Squad, bot: Bot, session: str, exchange: dict | None) -> None:
        """Where an imported conversation left off: one line in the room, the last exchange in a
        thread under it, so it neither floods the room nor other bots' reading."""
        user = localpart(self.config.owner_of(squad))
        try:
            root, body = left_off(bot, user, session, exchange)
            # It names the bot (m.mentions), so the user's replies there without an @ go to it.
            thread = await self.matrix.notice(squad.room_id, root, mentions=[bot.mxid])
            if body and thread:
                await self.matrix.notice(squad.room_id, body, thread=thread, mentions=[bot.mxid])
            if thread:
                self.sessions.in_thread(squad.name, bot.name, thread)
        except Exception as e:  # the bot is in; this is only a courtesy
            log.warning("couldn't post where %s left off: %s", bot.name, e)

    def _import_opts(self, session: str, opts: dict[str, str]) -> dict[str, str]:
        """A bot made from a CLI conversation: its agent is the conversation's."""
        match = SESSION_ID.fullmatch(session)
        if not match:
            raise UserError("`session=` takes a conversation as `<agent>:<its id>`, e.g. `claude:1389…` "
                            "(the id `claude --resume`, `codex resume` or `tokenia sessions` shows).")
        if opts.get("agent") and opts["agent"] != match[1]:
            raise UserError(f"`{session}` is a {match[1]} conversation, so the bot's agent is {match[1]}.")
        if (other := self.registry.bot_by_session(session)) is not None:
            raise UserError(f"`{session}` is already **{other.name}** in **{other.squad}**.")
        return {**opts, "agent": match[1]}

    async def _import(self, squad: Squad, bot: Bot, session: str) -> tuple[list[str], dict | None]:
        """Hand the conversation over to Squads: import it into Tokenia unless it's there already.
        Returns warnings, and the conversation's last exchange (where it left off)."""
        workspace = bot.workspace
        if not agents.agent(bot.agent).folder:  # e.g. OpenCode doesn't record where a conversation ran
            workspace = workspace or squad.workspace
            if not workspace:
                raise UserError(f"{agents.agent(bot.agent).label} doesn't record a conversation's folder: "
                                "give it, `workspace=/path`.")
        try:
            found = await self.sessions.adopt(squad, bot, session, workspace)
        except TokeniaError as e:
            if e.code == "import_unavailable":  # Tokenia b045f1f: switched off after a CLI upgrade broke it
                raise UserError(f"Tokenia can't import {bot.agent} conversations right now: it's switched off "
                                f"in its `{bot.agent}.toml` (`[internals]`), usually after a CLI upgrade. "
                                "Ask whoever runs Tokenia.") from None
            raise UserError(f"Tokenia couldn't take over `{session}`: {e.message}") from None
        bot.session = found.get("id") or session
        warnings = []
        ran_in = found.get("workspace")
        if not bot.workspace and ran_in and ran_in != squad.workspace:
            bot.workspace = ran_in  # it carries on in the folder it worked in
            warnings.append(f"It works in `{ran_in}`, where the conversation ran, rather than the squad's "
                            f"workspace. To change that: `bot set {squad.name} {bot.name} workspace=…`.")
        if found.get("open_in_terminal"):
            cli = (found.get("terminal") or {}).get("cli") or "a terminal"
            warnings.append(f"The conversation is still open in {cli}. The bot's messages wait until you close it.")
        if not found.get("shared", True):
            warnings.append("Tokenia made this session itself, so removing the bot will erase its conversation.")
        return warnings, found.get("last_exchange")

    def _name_free(self, squad: Squad, name: str) -> None:
        """A bot can't be called what @name already means in the squad: its user, or Squads."""
        user = localpart(self.config.owner_of(squad))
        reserved = {user, localpart(self.config.admin), self.config.bot_localpart}
        if name.lower() in reserved:
            raise UserError(f"`{name}` is taken: @{name} already means "
                            f"{'Squads itself' if name == self.config.bot_localpart else 'the user'}.")

    @lowered("squad_name", "name", "to_squad")
    @one_change_at_a_time
    async def copy_bot(self, squad_name: str, name: str, to_squad: str,
                       new_name: str | None = None) -> tuple[Bot, list[str]]:
        """A new bot in another squad with the same settings, starting with a fresh session."""
        source = self._bot(squad_name, name)
        label = new_name or source.shown
        target = self._squad(to_squad)
        self._usable(target)
        new_name = check_name(label, "bot")
        self._name_free(target, new_name)
        if self.registry.bot(to_squad, new_name):
            raise UserError(f"**{to_squad}** already has a bot called `{new_name}`. "
                            f"Give the copy another name: `bot copy {squad_name} {name} {to_squad} <new-name>`.")
        bot = Bot(squad=to_squad, name=new_name, mxid=self.config.bot_user(to_squad, new_name),
                  agent=source.agent, model=source.model, scope=list(source.scope),
                  prompt=source.prompt, access=source.access, about=source.about, role=source.role,
                  created_at=now(), label=label)
        warnings = self._folder_notes(target, bot.scope)  # its Tokenia may reach other folders
        if tokenia_name(self.config, self._squad(squad_name)) == tokenia_name(self.config, target):
            if source.tools is not None:  # the same servers, but an exclusive one stays with the bot that has it
                box = self.toolbox_of(source.squad)
                catalog = await box.catalog() if box else None
                kept = [n for n in source.tools if not (catalog and catalog.exclusive(n))]
                warnings += [f"`{n}` stays with @{source.shown}: it's one identity, for one bot at a time."
                             for n in source.tools if n not in kept]
                bot.tools = kept
        else:
            # another Tokenia: its agent, model and tool servers must be ones that Tokenia has, as for `bot add`
            try:
                warnings += await self._apply_bot_opts(bot, {"agent": source.agent, "model": source.model or ""})
                if source.tools is not None:
                    warnings += await self._apply_tools(bot, ",".join(source.tools) or "none")
            except UserError as e:
                raise UserError(f"**{target.shown}** is on Tokenia {tokenia_name(self.config, target)}: {e} "
                                f"Add a bot there instead: `bot add {to_squad} {new_name} agent=…`.") from None
        warnings += await self._prepare(target, bot, captain=False)
        return bot, warnings + await self._place(target, bot)

    async def _prepare(self, squad: Squad, bot: Bot, captain: bool) -> list[str]:
        """Before a new bot is saved, what can refuse it: whether it leads (the squad's first bot that
        can lead becomes its captain), and its Matrix account."""
        warnings = []
        if captain:
            self._can_lead(bot)
            bot.captain = True
        elif not self.registry.captain(squad.name):
            if not (caps := agents.agent(bot.agent)).tools:
                warnings.append(f"The squad has no captain yet, and a {caps.label} bot can't be one: "
                                f"add a {agents.leaders()} bot to lead it.")
            else:
                bot.captain = True
        await self.matrix.ensure_bot_user(bot.mxid, self.bot_display(bot, squad))
        return warnings

    async def _place(self, squad: Squad, bot: Bot) -> list[str]:
        """Save a new bot (after `_prepare`) and put it in its squad's room. Once it's saved, a Matrix
        error is a warning: the bot is in the squad, and joins when it next posts."""
        self.registry.save_bot(bot)
        if bot.session:  # imported: its session, before anything in the room can wake it
            self.registry.set_session(squad.name, bot.name, bot.session, None)  # setup on its first turn
            self.registry.set_imported(squad.name, bot.name, bot.imported)
            self.registry.set(JOINED + f"{squad.name}/{bot.name}", bot.imported)  # once it's saved
        warnings = []
        try:
            await self.matrix.join(bot.mxid, squad.room_id)
            await self.announce_squad(squad)
        except Exception as e:
            log.warning("%s/%s couldn't join its room: %s", squad.name, bot.name, e)
            warnings.append(f"**{bot.shown}** is in the squad, but couldn't join its room yet ({e}): it "
                            "joins when it next posts.")
        try:
            await self.open_direct_chats(squad.name)  # from the squad's 2nd bot on
            if bot.captain and self.liaison:  # its squad's liaison rooms
                await self.liaison.follow_captain(squad.name)
        except Exception as e:
            log.warning("after adding %s/%s: %s", squad.name, bot.name, e)
            warnings.append(f"Something after adding **{bot.shown}** failed ({e}); the bot is in the squad.")
        return warnings

    @lowered("squad_name", "name")
    @one_change_at_a_time
    async def set_bot(self, squad_name: str, name: str, opts: dict[str, str],
                      captain: bool = False, prompt_is_text: bool = False) -> tuple[Bot, list[str]]:
        squad = self._squad(squad_name)
        bot = self._bot(squad_name, name)
        if not opts and not captain:
            raise UserError(f"Nothing to change. Settings: {', '.join(f'`{k}=`' for k in BOT_KEYS)}, "
                            "`name=` (its case only), or `captain`.")
        opts = dict(opts)
        relabel = "name" in opts and new_case(bot.name, opts.pop("name"), "bot", bot.shown)
        if opts.get("agent", bot.agent) != bot.agent:  # its conversation is that agent's: a bot keeps it
            raise UserError(f"A bot's agent can't change: its context lives in its {bot.agent} session, which "
                            f"no other agent can take over. For another agent, remove `{name}` and add a new "
                            f"bot: `bot remove {squad_name} {name}`, then `bot add {squad_name} <name> agent=…`.")
        before = (bot.role, bot.captain, bot.shown)
        warnings = await self._apply_bot_opts(bot, opts, prompt_is_text)
        if relabel:
            bot.label = relabel
        if captain or bot.captain:
            self._can_lead(bot)
            bot.captain = True
        self.registry.save_bot(bot)
        if relabel:
            await self.matrix.ensure_bot_user(bot.mxid, self.bot_display(bot, squad))
            warnings += await self._rename_rooms(squad, only=bot)
        if (bot.role, bot.captain, bot.shown) != before:
            await self.announce_squad(squad)
        if bot.captain != before[1] and self.liaison:  # it speaks for the squad in its links now
            await self.liaison.follow_captain(squad.name)
        return bot, warnings

    @lowered("squad_name", "name")
    async def remove_bot(self, squad_name: str, name: str, keep: bool = False) -> list[str]:
        """Remove a bot, erasing its conversation unless `keep`; an imported one is always kept."""
        squad = self._squad(squad_name)
        bot = self._bot(squad_name, name)
        kept_as = await self._drop_bot(squad, bot, keep)
        warnings_first = [kept_note(bot, kept_as)] if kept_as else [kept(bot)] if bot.imported else []
        if squad.room_id:
            await self.matrix.leave(bot.mxid, squad.room_id)
        await self.close_direct_chat(squad, bot, f"{name} was removed from {squad_name}.")
        if self.liaison:  # out of its squad's liaison rooms
            await self.liaison.bot_leaving(squad_name, bot.mxid)
        self.registry.delete_bot(squad_name, name)
        if self.on_member_left:
            await self.on_member_left(squad_name, name)
        warnings = warnings_first
        if bot.captain and self.registry.bots(squad_name):
            warnings.append(f"**{squad_name}** has no captain now: `bot set {squad_name} <bot> captain`.")
        await self.announce_squad(squad)
        return warnings

    @lowered("squad_name", "name")
    async def reset_bot(self, squad_name: str, name: str) -> list[str]:
        self._squad(squad_name)
        bot = self._bot(squad_name, name)
        await self.sessions.drop(squad_name, name)
        return [kept(bot)] if bot.imported else []

    @lowered("squad_name", "name")
    def compact_bot(self, squad_name: str, name: str, keep: str | None = None) -> bool:
        """Summarize the bot's conversation now. True: it waits behind its work."""
        squad = self._squad(squad_name)
        bot = self._bot(squad_name, name)
        if not bot.agent:
            raise UserError(f"**{name}** isn't a bot Squads runs.")
        caps = agents.agent(bot.agent, tokenia_name(self.config, squad))  # what its own Tokenia said
        if not caps.compact:
            raise UserError(f"{caps.label} can't compact on request; it compacts on its own when its context is full.")
        if keep and not caps.compact_keep:
            raise UserError(f"{caps.label} doesn't take `keep=…` (what the summary must keep). Compact without it.")
        if not bot.session:
            raise UserError(f"**{name}** has no conversation yet: nothing to compact.")
        return self.sessions.compact(squad, bot, keep)

    @lowered("squad_name", "name")
    async def bots_context(self, squad_name: str, name: str | None = None) -> list[tuple[Bot, dict | None]]:
        """How full the bots' contexts are."""
        squad = self._squad(squad_name)
        bots = [self._bot(squad_name, name)] if name else self.registry.bots(squad_name)
        return [(b, await self.sessions.context(squad, b)) for b in bots if b.agent]

    @lowered("squad_name", "name")
    async def stop_bot(self, squad_name: str, name: str) -> int:
        self._squad(squad_name)
        self._bot(squad_name, name)
        return await self.sessions.stop(squad_name, name)

    async def _apply_bot_opts(self, bot: Bot, opts: dict[str, str], prompt_is_text: bool = False) -> list[str]:
        """Apply settings to a bot. `prompt_is_text`: the prompt was typed (the page), never `@file`."""
        self._known(opts, BOT_KEYS)
        warnings: list[str] = []
        if "access" in opts:
            if opts["access"] not in ACCESS:
                raise UserError(f"`access` must be one of {', '.join(ACCESS)}.")
            bot.access = opts["access"]
        if "about" in opts:
            bot.about = opts["about"] or None
        if "role" in opts:
            bot.role = opts["role"] or None
        if "prompt" in opts:
            if prompt_is_text:
                if len(opts["prompt"]) > T.max_prompt:
                    raise UserError(f"The prompt is too long (over {T.max_prompt:,} characters).")
                bot.prompt = opts["prompt"].strip() or None
            else:
                bot.prompt = read_prompt(opts["prompt"])
        squad = self.registry.squad(bot.squad)
        if "workspace" in opts:
            bot.workspace = folder(opts["workspace"])
            warnings += self._folder_notes(squad, [bot.workspace] if bot.workspace else [])
        if "scope" in opts:
            bot.scope = [f for f in (folder(s) for s in opts["scope"].split(",")) if f]
            warnings += self._folder_notes(squad, bot.scope)
        if "agent" in opts or "model" in opts:
            agent = opts.get("agent", bot.agent)
            model = opts.get("model") or (bot.model if opts.get("agent", bot.agent) == bot.agent else None)
            catalog = await self.models_for(bot.squad)  # its squad's Tokenia's
            if not model:  # the agent's own model if it has one (claude), else its first (opencode-free)
                choices = (catalog or {}).get(agent) or [agent]
                model = agent if agent in choices else choices[0]
            if catalog is None:
                warnings.append("Tokenia didn't answer, so the agent and model weren't checked.")
            elif agent not in catalog:
                raise UserError(f"Unknown agent `{agent}`. Tokenia offers: {', '.join(sorted(catalog))}.")
            elif model not in catalog[agent]:
                raise UserError(f"`{model}` isn't a `{agent}` model. Choose one of: {', '.join(catalog[agent])}.")
            if not agents.agent(agent).tools and bot.captain:
                raise UserError(f"`{bot.name}` is the captain, and {agents.agent(agent).label} can't use "
                                "the crew tools a captain needs. Make another bot captain first.")
            bot.agent, bot.model = agent, model
        if "tools" in opts:
            warnings += await self._apply_tools(bot, opts["tools"])
        return warnings

    def holder(self, bot: Bot, server: str) -> Bot | None:
        """Another bot on the same Tokenia that has `server` in its tools: for an exclusive one (one
        identity, one bot at a time), the bot that has it."""
        squad = self.registry.squad(bot.squad)
        tokenia = tokenia_name(self.config, squad) if squad else None
        for other in self.registry.bots():
            if (other.squad, other.name) == (bot.squad, bot.name) or server not in (other.tools or []):
                continue
            there = self.registry.squad(other.squad)
            if there and tokenia_name(self.config, there) == tokenia:
                return other
        return None

    def held_by(self, bot: Bot, other: Bot) -> str:
        """Who has an exclusive server, as the bot's owner may be told: its name and squad, if it's theirs."""
        mine, theirs = self.registry.squad(bot.squad), self.registry.squad(other.squad)
        if mine and theirs and self.config.owner_of(mine) == self.config.owner_of(theirs):
            return f"@{other.shown} in {theirs.shown}"
        return "a bot of another account"

    async def _apply_tools(self, bot: Bot, value: str) -> list[str]:
        """`tools=default|none|a,b`: any of the servers its squad's Tokenia has, for any account's bots.
        An exclusive one (one identity: a Telegram account, a mailbox) only while no other bot on that
        Tokenia has it."""
        chosen = toolbox.parse(value)
        if chosen and not agents.agent(bot.agent).tools:
            raise UserError(f"{agents.agent(bot.agent).label} can't use tool servers.")
        if reserved := [n for n in chosen or [] if n in toolbox.RESERVED]:
            raise UserError(f"`{reserved[0]}` is one of Squads' own servers, which every bot has already.")
        box = self.toolbox_of(bot.squad)  # its squad's Tokenia's
        catalog = await box.catalog() if box else None
        warnings = []
        if chosen and catalog is None:
            warnings.append("Tokenia didn't answer, so the tools weren't checked.")
        elif chosen:
            if unknown := [n for n in chosen if n not in catalog.servers]:
                raise UserError(f"Tokenia has no tool server `{unknown[0]}`. It offers: "
                                f"{', '.join(catalog.offered()) or 'none'}.")
            for name in chosen:
                if catalog.exclusive(name) and name not in (bot.tools or []) and (other := self.holder(bot, name)):
                    raise UserError(f"`{name}` is one identity, for one bot at a time, and "
                                    f"{self.held_by(bot, other)} has it. It's free once that bot no longer "
                                    "has it (its tools changed, or the bot removed).")
        bot.tools = chosen
        return warnings

    @lowered("squad_name", "name")
    def _bot(self, squad_name: str, name: str) -> Bot:
        self._squad(squad_name)
        bot = self.registry.bot(squad_name, name)
        if not bot:
            raise UserError(f"**{squad_name}** has no bot called `{name}`. `bot list {squad_name}` shows them.")
        return bot

    @staticmethod
    def _known(opts: dict[str, str], keys: tuple[str, ...]) -> None:
        unknown = set(opts) - set(keys)
        if unknown:
            raise UserError(f"Unknown setting {', '.join(sorted(unknown))}. Settings: {', '.join(keys)}.")

    @staticmethod
    def _can_lead(bot: Bot) -> None:
        """A captain needs the crew MCP, which not every agent can get (Cursor's CLI takes no MCP servers
        per session)."""
        caps = agents.agent(bot.agent)
        if not caps.tools:
            raise UserError(f"`{bot.name}` is a {caps.label} bot, and {caps.label} can't use the crew tools a "
                            f"captain needs. Pick a {agents.leaders()} bot as captain.")

    # direct chats

    def direct_chats_on(self, squad: Squad) -> bool:
        return (squad.limits or {}).get("direct_chats") != "off"

    @lowered("name")
    async def open_direct_chats(self, name: str) -> list[str]:
        """In a squad with 2 or more bots (unless `direct_chats=off`), each bot gets a direct chat with the
        user, where whatever they write goes to that bot. Returns the bots that got one now."""
        squad = self.registry.squad(name)
        if not squad or not squad.room_id or not self.direct_chats_on(squad):
            return []
        bots = self.registry.bots(name)
        if len(bots) < 2:
            return []
        owner = self.config.owner_of(squad)
        account = self.registry.account(owner)
        if account and account.suspended_at:
            return []
        opened = []
        # One at a time per squad: bots added at once would each open the others' chats.
        async with self._dm_locks.setdefault(name, asyncio.Lock()):
            for bot in self.registry.bots(name):  # as they are now, once it's this call's turn
                bot = self.registry.bot(name, bot.name)  # and each as it is now: opened meanwhile, or gone
                if not bot or bot.dm_room:
                    continue
                try:
                    room = await self.matrix.open_direct_chat(
                        bot.mxid, owner, dm_name(bot, squad, self.mark(squad)),
                        f"Your chat with {bot.shown}, of squad {squad.shown}: what you write here goes to {bot.shown} "
                        "only, no @ needed.", squad.space_id)
                except Exception as e:  # the squad room works without it; the next start tries again
                    log.warning("couldn't open %s/%s's direct chat: %s", name, bot.name, e)
                    continue
                self.registry.set_dm_room(name, bot.name, room)
                opened.append(bot.name)
        return opened

    async def close_direct_chat(self, squad: Squad, bot: Bot, why: str) -> None:
        if bot.dm_room:
            await self.matrix.close_direct_chat(bot.mxid, bot.dm_room, self.config.owner_of(squad), why)
            self.registry.set_dm_room(squad.name, bot.name, None)

    async def announce_squad(self, squad: Squad) -> None:
        """Post the current roster in the squad's room, so the bots see who is in it."""
        await self.matrix.notice(squad.room_id, "**Squad:**\n\n" + self.roster(squad.name))

    @lowered("squad_name")
    def roster(self, squad_name: str) -> str:
        bots = self.registry.bots(squad_name)
        if not bots:
            return "_No bots yet._"
        lines = []
        for b in bots:
            what = f"{b.agent}/{b.model}" if b.agent else None
            parts = [f"**{b.shown}**", "captain" if b.captain else None, b.role, what]
            lines.append("- " + " · ".join(p for p in parts if p))
        return "\n".join(lines)


DELETING = "being deleted"  # a squad's pause reason while it's deleted (left if a delete stops half way)


def tokenia_name(config: Config, squad: Squad) -> str:
    """The name of the Tokenia a squad's bots run on: its own, or the primary."""
    return squad.tokenia or config.primary_tokenia


def tokenia_refusal(config: Config, registry: Registry, gateways: Gateways, squad: Squad) -> str | None:
    """Why a squad can't go on: its owner may not use its Tokenia, or it's gone from the config.
    None: it can."""
    name = tokenia_name(config, squad)
    if name not in config.tokenia_specs():
        return f"Its Tokenia ({name}) isn't in Squads' config any more: ask the admin."
    if name not in gateways.allowed(registry, config.owner_of(squad)):
        return f"Its Tokenia ({name}) isn't allowed for this account: ask the admin."
    return None


FLAG_WORDS = ("captain", "confirm", "keep")  # words commands take as options, so never names


def dm_name(bot: Bot, squad: Squad, mark: str = "") -> str:
    """A bot's direct chat, as Element lists it, with its squad's mark."""
    return f"{bot.shown} · {squad.shown}{mark}"


def new_case(name: str, given: str, what: str, now: str | None = None) -> str | None:
    """`name=` on a squad or bot changes only how its name is written: its accounts, rooms and
    folders keep the lowercase one. The new spelling, or None if it's the same."""
    given = given.strip()
    if given.lower() != name:
        raise UserError(f"Only the case of a {what}'s name can change (`{name}` → `{name.capitalize()}`): "
                        "its accounts, rooms, sessions and folders go by it.")
    return given if given != (now or name) else None


def check_name(name: str, what: str) -> str:
    """A valid squad or bot name, in any case; returns the lowercase one everything goes by."""
    if not NAME_RE.match(name):
        raise UserError(f"A {what} name uses letters, digits and dashes (up to 32), "
                        f"starting with a letter or digit: `{name}` doesn't.")
    name = name.lower()
    if name in FLAG_WORDS:  # commands read these words as options
        raise UserError(f"`{name}` is a word commands use ({', '.join(FLAG_WORDS)}): pick another {what} name.")
    return name


def marked(top: Path, names: list[str]) -> bool:
    """Whether the folder `top/names…` has Squads' mark (it made the folder), reached without links."""
    try:
        with safefs.existing(top, names) as fd:
            return stat.S_ISREG(os.lstat(FILES_MARK, dir_fd=fd).st_mode)
    except OSError:
        return False


async def remove_folder(top: Path, names: list[str], path: Path, what: str) -> list[str]:
    """Delete a folder Squads made (`path`, as `top/names…` for safefs), off the event loop (it may be
    big), never through a link. Returns a note if some of it stayed."""
    try:
        failed = await asyncio.to_thread(safefs.remove_tree, top, names)
    except OSError as e:  # a link on the way, say: nothing deleted
        failed = [str(e)]
    if failed:
        log.warning("couldn't delete all of %s: %s", path, failed[:5])
        return [f"Part of {what} (`{path}`) couldn't be deleted: delete it by hand."]
    return []


def read_prompt(value: str) -> str | None:
    """`prompt=@path` reads the prompt from a file (a regular text file, at most T.max_prompt
    characters); any other value is the prompt itself."""
    if not value.startswith("@"):
        return value or None
    path = Path(value[1:]).expanduser()
    try:
        if not path.is_file():
            raise UserError(f"`{path}` isn't a regular file.")
        if path.stat().st_size > T.max_prompt * 4:
            raise UserError(f"`{path}` is too big for a prompt (over {T.max_prompt:,} characters).")
        text = path.read_text().strip()
    except OSError as e:
        raise UserError(f"Could not read the prompt file `{path}`: {e.strerror}.") from None
    except UnicodeDecodeError:
        raise UserError(f"`{path}` isn't a text file.") from None
    if len(text) > T.max_prompt:
        raise UserError(f"`{path}` is too big for a prompt (over {T.max_prompt:,} characters).")
    return text or None


def folder(path: str | None) -> str | None:
    """A folder as typed: a full path on this machine (or ~/…), kept expanded. Empty means none."""
    path = (path or "").strip()
    if not path:
        return None
    try:
        full = Path(path).expanduser()
    except RuntimeError:  # ~someone who doesn't exist
        raise UserError(f"`{path}`: there's no such home folder.") from None
    if not full.is_absolute():
        raise UserError(f"`{path}` isn't a full path. Start it with / (or ~/ for your home folder).")
    return str(full)


def kept_note(bot: Bot, session: str) -> str:
    """Where a removed bot's kept conversation is, and how to carry on with it."""
    agent, _, native = session.partition(":")
    resume = agents.agent(agent).resume
    cli = f"`{resume.format(id=native)}`" if resume else None
    return (f"{bot.name}'s conversation is kept: `{session}`. To bring it back, "
            f"`bot add <squad> <name> session={session}`; in a terminal, `tokenia open {session}`"
            + (f" or {cli}" if cli else "") + ".")


def kept(bot: Bot) -> str:
    """What happens to an imported bot's conversation when Squads lets go of it."""
    return (f"Its conversation `{bot.imported}` was imported from {bot.agent}, so it stays there: "
            f"`{bot.agent} --resume` (or `tokenia sessions`) still finds it.")


def left_off(bot: Bot, user: str, session: str, exchange: dict | None) -> tuple[str, str | None]:
    """The notice for an imported bot, and where its conversation left off (for the thread under it)."""
    root = f"📥 **{bot.name}** joined, carrying on `{session}` from {bot.agent}."
    if not exchange or not (exchange.get("user") or exchange.get("assistant")):
        return root, None
    try:
        when = datetime.fromtimestamp(float(exchange["at"])).strftime("%Y-%m-%d %H:%M") if exchange.get("at") else None
    except (TypeError, ValueError, OverflowError, OSError):  # not seconds since 1970 after all
        when = None
    parts = ["Where it left off" + (f" ({when})" if when else "") + ":"]
    if exchange.get("user"):
        parts += [f"**{user}:**", quote(trim(exchange["user"]))]
    parts += [f"**{bot.name}:**", quote(trim(exchange["assistant"])) if exchange.get("assistant")
              else "_(cut off before it answered)_"]
    return root + " Where it left off is in this thread.", "\n\n".join(parts)


def trim(text: str) -> str:
    text = text.strip()
    if len(text) <= T.left_off_chars:
        return text
    return text[:T.left_off_chars].rstrip() + f"… _(cut: {len(text):,} characters in all)_"


def quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.splitlines())
