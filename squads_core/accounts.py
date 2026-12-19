"""Accounts: the admin creates the other accounts, resets their passwords, suspends and deletes
them, from the page. Each account sees and runs only its own squads.

Squads is not a Tuwunel admin. Each account action takes the admin's password: Squads signs in as
the admin for that one action and signs out again (AdminSession), so the admin's own rights do it.
Accounts are created, given passwords and deactivated with Tuwunel's admin-room commands, and locked
with its admin API (MSC4323). Squads checks each result itself (a sign-in with the new password, the
lock's state) rather than trusting the wording of Tuwunel's reply, and redacts the command and the
reply from the admin room, since they hold passwords.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from urllib.parse import quote

import aiohttp

from . import cleanup
from .config import Config
from .errors import UserError
from .gateways import GONE, NOT_ALLOWED, SUSPENDED
from .keys import BOARD, PAGE, PURGE
from .mxids import localpart
from .registry import OPEN_STATES, Account, Registry, now
from .service import Squads, tokenia_name
from .tuning import T

log = logging.getLogger("squads.accounts")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
# One command in the admin room at a time: each takes the messages after its own as its answer.
_ADMIN_ROOM = asyncio.Lock()
# Wrong admin passwords (the Accounts tab, the admin's only) are slowed down and capped.
_ADMIN_LOGIN = asyncio.Lock()
_admin_fails: list[float] = []  # when the admin password was wrong, within the window


class AdminSession:
    """The admin's own Matrix session, for one account action."""

    def __init__(self, config: Config, password: str, http: aiohttp.ClientSession):
        self.config, self.password, self.http = config, password, http
        self.base = config.homeserver.rstrip("/") + "/_matrix/client/v3"
        self.token: str | None = None

    async def __aenter__(self) -> AdminSession:
        async with _ADMIN_LOGIN:  # one try at a time, slowed down when wrong
            recent = time.monotonic() - T.admin_fail_window
            _admin_fails[:] = [t for t in _admin_fails if t > recent]
            if len(_admin_fails) >= T.admin_fails:
                raise UserError("Too many wrong admin passwords: try again in a few minutes.")
            self.token = await login(self.config, self.http, self.config.admin, self.password)
            if not self.token:
                _admin_fails.append(time.monotonic())
                await asyncio.sleep(T.admin_fail_delay)
                raise UserError("That isn't your password.")
        return self

    async def __aexit__(self, *exc) -> None:
        if self.token:
            await logout(self.config, self.http, self.token)

    async def _call(self, method: str, path: str, body: dict | None = None, base: str | None = None) -> dict:
        async with self.http.request(method, (base or self.base) + path, json=body,
                                     headers={"Authorization": f"Bearer {self.token}"}) as resp:
            data = await resp.json(content_type=None) if resp.content_length != 0 else {}
            if resp.status >= 400:
                raise UserError(f"Tuwunel refused: {(data or {}).get('error') or resp.status}.")
            return data or {}

    async def uploader(self, mxc: str) -> str | None:
        """Who uploaded a file of this server's, as Tuwunel recorded it (its Synapse-style admin API):
        a Matrix ID, "" if it recorded nobody, None if the file is gone. Raises if Tuwunel won't say."""
        server, _, media = mxc.removeprefix("mxc://").partition("/")
        url = (self.config.homeserver.rstrip("/") + "/_synapse/admin/v1/media/"
               + quote(server, safe="") + "/" + quote(media, safe=""))
        async with self.http.get(url, headers={"Authorization": f"Bearer {self.token}"}) as resp:
            if resp.status == 404:
                return None
            data = await resp.json(content_type=None)
            if resp.status >= 400 or not isinstance(data, dict) or not isinstance(data.get("media_info"), dict):
                raise UserError(f"Tuwunel didn't say who uploaded {mxc}: {(data or {}).get('error') or resp.status}")
            return data["media_info"].get("user_id") or ""

    async def command(self, text: str) -> str:
        """Run a Tuwunel admin command in the admin room and return its answer. The command and its
        answer are redacted afterwards, whatever happens (they may hold a password)."""
        async with _ADMIN_ROOM:
            alias = quote(f"#admins:{self.config.server_name}")
            room = (await self._call("GET", f"/directory/room/{alias}"))["room_id"]
            txn = secrets.token_hex(8)
            sent = (await self._call("PUT", f"/rooms/{quote(room)}/send/m.room.message/{txn}",
                                     {"msgtype": "m.text", "body": text}))["event_id"]
            replies, deadline, settled = [], time.monotonic() + T.reply_wait, None

            async def answers() -> list[dict]:
                chunk = (await self._call("GET", f"/rooms/{quote(room)}/messages?dir=b&limit={T.admin_lookback}")).get("chunk", [])
                found = []
                for event in chunk:  # newest first, down to our command
                    if event.get("event_id") == sent:
                        break
                    if event.get("type") == "m.room.message" and event.get("sender") != self.config.admin:
                        found.append(event)
                return found
            try:
                while time.monotonic() < deadline and (settled is None or time.monotonic() < settled):
                    await asyncio.sleep(T.admin_poll)
                    replies = await answers()
                    if replies and settled is None:
                        settled = time.monotonic() + 1.5  # it may answer in more than one message
                if not replies:  # a slow answer may still come (and may hold a password): redact it too
                    await asyncio.sleep(T.late_reply)
                    replies = await answers()
            finally:
                for event_id in [sent, *(e.get("event_id") for e in replies)]:
                    if event_id:
                        try:
                            await self._call("PUT", f"/rooms/{quote(room)}/redact/{quote(event_id)}/"
                                             f"{secrets.token_hex(8)}", {"reason": "Squads: an account change"})
                        except Exception as e:
                            log.warning("couldn't redact %s in the admin room: %s", event_id, e)
        if not replies:
            raise UserError("Tuwunel's admin room didn't answer.")
        return "\n".join((e.get("content") or {}).get("body", "") for e in reversed(replies))

    async def lock(self, mxid: str, locked: bool) -> bool:
        base = self.config.homeserver.rstrip("/") + "/_matrix/client/v1"
        await self._call("PUT", f"/admin/lock/{quote(mxid)}", {"locked": locked}, base=base)
        return bool((await self._call("GET", f"/admin/lock/{quote(mxid)}", base=base)).get("locked"))


async def login(config: Config, http: aiohttp.ClientSession, mxid: str, password: str) -> str | None:
    """A Matrix password sign-in: an access token, or None if refused."""
    body = {"type": "m.login.password", "password": password,
            "identifier": {"type": "m.id.user", "user": localpart(mxid)},
            "initial_device_display_name": "Squads (account check)"}
    async with http.post(config.homeserver.rstrip("/") + "/_matrix/client/v3/login", json=body) as resp:
        if resp.status != 200:
            return None
        return (await resp.json()).get("access_token")


async def logout(config: Config, http: aiohttp.ClientSession, token: str) -> None:
    try:
        async with http.post(config.homeserver.rstrip("/") + "/_matrix/client/v3/logout",
                             headers={"Authorization": f"Bearer {token}"}, json={}):
            pass
    except aiohttp.ClientError as e:
        log.warning("signing out of a check session: %s", e)


class Accounts:
    def __init__(self, config: Config, registry: Registry, matrix, squads: Squads, governor,
                 on_new_control_room=None):
        self.config, self.registry, self.matrix, self.squads, self.governor = (
            config, registry, matrix, squads, governor)
        self.on_new_control_room = on_new_control_room  # e.g. pin the page there
        self._http: aiohttp.ClientSession | None = None

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=T.admin_timeout))
        return self._http

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()

    @contextlib.asynccontextmanager
    async def session(self, admin_password: str) -> AsyncIterator[AdminSession]:
        """The admin's Matrix session for one account action. Signed in, it first does the server
        clean-up that waits (deleted squads' rooms and messages' files): what fails is logged, stays
        recorded, and shows on the Accounts tab."""
        async with AdminSession(self.config, admin_password, self.http) as admin:
            for warning in await self._purge(admin):
                log.warning("server clean-up: %s", warning)
            yield admin

    def mxid(self, name: str) -> str:
        return f"@{name}:{self.config.server_name}"

    def _other(self, name: str) -> Account:
        """An account other than the admin's."""
        account = self.registry.account(self.mxid(name))
        if account is None:
            raise UserError(f"No account called `{name}`.")
        if account.mxid == self.config.admin:
            raise UserError("That's your own account, the admin's.")
        return account

    @staticmethod
    def _password(password: str) -> str:
        if len(password) < T.min_password or any(c.isspace() for c in password):
            raise UserError(f"A password needs at least {T.min_password} characters, and no spaces.")
        return password

    async def _works(self, mxid: str, password: str) -> bool:
        token = await login(self.config, self.http, mxid, password)
        if token:
            await logout(self.config, self.http, token)
        return bool(token)

    async def create(self, name: str, password: str, admin_password: str,
                     tokenias: list[str] | None = None) -> Account:
        """`tokenias`: the Tokenias it may use; None: the primary only."""
        name = name.strip().lower()
        if not NAME_RE.match(name):
            raise UserError("An account name is 2–32 lowercase letters, digits, dots, dashes or underscores.")
        if name.startswith(self.config.user_prefix) or name in (self.config.bot_localpart, "admins"):
            raise UserError(f"`{name}` is taken by Squads itself.")
        mxid = self.mxid(name)
        if self.registry.account(mxid):
            raise UserError(f"There is already an account called `{name}`.")
        self._password(password)
        chosen = self._tokenias(tokenias)
        async with self.session(admin_password) as admin:
            reply = await admin.command(f"!admin users create-user {name} {password}")
        if not await self._works(mxid, password):
            raise UserError(f"Tuwunel didn't create it: {_short(reply)}")
        account = Account(mxid=mxid, created_at=now(), tokenias=chosen)
        self.registry.save_account(account)
        room = await self.matrix.ensure_control_room(mxid)
        if self.on_new_control_room:
            await self.on_new_control_room(room)
        return self.registry.account(mxid)

    async def delete_squad(self, name: str, keep: bool = False) -> tuple[list[str], list[str]]:
        """A squad for good, by its owner: its bots (their conversations erased unless `keep`), tasks,
        files folder, and its rooms. Their messages are redacted at once, so their text is gone; the
        rooms and their files leave Tuwunel's database at the admin's next action that takes the admin
        password (Squads is no server admin), or the Accounts tab's clean-up. Returns the bots' names
        and notes."""
        return await self._delete_squad(name, None, keep)

    async def _delete_squad(self, name: str, admin: AdminSession | None, keep: bool) -> tuple[list[str], list[str]]:
        squad = self.registry.squad(name)
        if not squad:
            raise UserError(f"No squad called `{name}`.")
        rooms = [r for r in (squad.room_id, squad.space_id) if r]
        rooms += [b.dm_room for b in self.registry.bots(name) if b.dm_room]  # the bots' direct chats
        media, texts, warnings = {}, {}, []
        for room in rooms:  # before Squads leaves them: their files, and their messages' text gone now
            try:
                events = await self.matrix.all_events(room)
            except Exception as e:  # the room's files then stay; the rest still goes
                log.warning("reading %s before deleting it: %s", room, e)
                warnings.append(f"Squads couldn't read a room of {name}, so its messages may remain until "
                                "the server clean-up.")
                media[room] = set()
                continue
            media[room] = set().union(*(cleanup.media_of(e) for e in events)) if events else set()
            texts[room] = cleanup.old_messages(events, 0, set())

        async def erase() -> None:  # once the delete can't stop half way: a squad that stays keeps its history
            for room, events in texts.items():
                await cleanup.redact_all(self.matrix, room, events)
        try:
            bots, notes = await self.squads.delete_squad(name, confirmed=True, keep=keep, before_rooms=erase)
        finally:
            # Recorded once the delete let go of them: a squad still there keeps its rooms, while a direct
            # chat closed before a delete stopped half way still goes. If Tuwunel fails
            # below, it's done next time.
            for room in rooms:
                if not self._in_use(room):
                    self._to_purge(room, room, sorted(media[room]), self.config.owner_of(squad), name)
        return bots, notes + warnings + (await self._purge(admin) if admin else [])

    def waiting_purge(self) -> tuple[int, int]:
        """What waits for the server clean-up: (rooms, files)."""
        rooms = files = 0
        for _, value in self.registry.keys(PURGE):
            try:
                todo = json.loads(value)
            except ValueError:
                continue
            rooms += bool(todo.get("room"))
            files += len(todo.get("media") or [])
        return rooms, files

    async def purge_now(self, admin_password: str) -> list[str]:
        """The server clean-up: deleted squads' rooms and deleted messages' files out of Tuwunel's
        database, with the admin's password (Squads is no server admin). Returns what failed."""
        async with AdminSession(self.config, admin_password, self.http) as admin:
            return await self._purge(admin)

    def _in_use(self, room: str) -> bool:
        """A room Squads still has a use for: a squad's room or space, a direct chat, a liaison room or a
        control room. Never purged."""
        return room in {r for p in self.registry.squads() for r in (p.room_id, p.space_id)} \
            or room in {b.dm_room for b in self.registry.bots()} \
            or room in {k.room_id for k in self.registry.links()} \
            or room in {a.control_room for a in self.registry.accounts()}

    async def _linked_elsewhere(self) -> set[str] | None:
        """Every file the rooms Squads still uses point to (squads', direct chats, liaison and control
        rooms): a clean-up never deletes those. None if a room couldn't be read: no file is deleted then."""
        rooms = {r for p in self.registry.squads() for r in (p.room_id, p.space_id) if r}
        rooms |= {b.dm_room for b in self.registry.bots() if b.dm_room}
        rooms |= {k.room_id for k in self.registry.links() if k.room_id}
        rooms |= {a.control_room for a in self.registry.accounts() if a.control_room}
        media, unread = await cleanup.rooms_media(self.matrix, sorted(rooms))
        return None if unread else media

    def _to_purge(self, key: str, room: str | None, media: list[str], owner: str | None = None,
                  squad: str | None = None) -> None:
        """Record what the next server clean-up deletes: a room, and of the files its messages pointed
        to, the ones `owner`, `squad`'s bots or Squads uploaded (cleanup.uploaded_by)."""
        if room or media:
            self.registry.set(PURGE + key, json.dumps({"room": room, "media": media, "owner": owner,
                                                       "squad": squad}))

    async def _purge(self, admin: AdminSession) -> list[str]:
        """Delete what's recorded as still to go from Tuwunel's database: files, rooms. What fails
        stays recorded, and is tried again on the next admin action."""
        warnings: list[str] = []
        shown: list = []  # what the rooms Squads still has point to, read once, when a file would go

        async def elsewhere() -> set[str] | None:
            if not shown:
                shown.append(await self._linked_elsewhere())
            return shown[0]
        for key, value in self.registry.keys(PURGE):
            try:
                todo = json.loads(value)
            except ValueError:
                self.registry.unset(key)
                continue
            room = todo.get("room")
            if room and self._in_use(room):  # recorded by mistake: a live room keeps its files too
                log.warning("not purging %s: Squads still uses it", room)
                self.registry.unset(key)
                continue
            media = set(todo.get("media") or [])
            mine = cleanup.uploaded_by(self.config, todo.get("owner"), todo.get("squad"))
            delete, left, failed = await cleanup.owned_media(admin, media, mine, elsewhere)
            not_deleted_failed, not_deleted = await cleanup.delete_media(admin, delete)
            failed, left = failed + not_deleted_failed, left | not_deleted
            if room and not left:  # the room's files first: once it's gone, nothing lists them
                failed += await cleanup.delete_room(admin, room)
                room = room if failed else None
            warnings += failed
            if room or left:
                self.registry.set(key, json.dumps({**todo, "room": room, "media": sorted(left)}))
            else:
                self.registry.unset(key)
        if warnings:
            warnings.append("Squads tries these again with the next clean-up.")
        return warnings

    async def clear_messages(self, name: str, keep: int) -> tuple[int, int, list[str]]:
        """Delete a squad room's old messages, by its owner, keeping the latest `keep` with their
        threads, open tasks' threads and the task board. Their text goes at once (redacted, and Tuwunel
        keeps no copy: save_unredacted_events is off); their files leave the media store with the
        server clean-up (`purge_now`, or the admin's next password action). Returns how many messages
        and files went, and warnings."""
        squad = self.registry.squad(name)
        if not squad or not squad.room_id:
            raise UserError(f"No squad called `{name}`.")
        if keep < 0:
            raise UserError("Keep 0 or more messages.")
        keep_threads = {t.thread for t in self.registry.tasks(name, OPEN_STATES) if t.thread}
        # Conversations between bots still going, or waiting for the user, keep their threads too.
        keep_threads |= {c.thread for c in self.registry.conversations(name, ("open", "held"))}
        board = self.registry.get(BOARD + name)
        if board:
            keep_threads.add(board)
        # the bots' direct chats too, each keeping its own latest messages
        rooms = [squad.room_id] + [b.dm_room for b in self.registry.bots(name) if b.dm_room]
        removed = wanted = files = 0
        warnings: list[str] = []
        for room in rooms:
            events = await self.matrix.all_events(room)
            old = cleanup.old_messages(events, keep, keep_threads)
            gone = {e["event_id"] for e in old}
            still = set().union(*(cleanup.media_of(e) for e in events if e.get("event_id") not in gone))
            media = set().union(*(cleanup.media_of(e) for e in old)) - still if old else set()
            # The files are recorded first: once a message is redacted, nothing lists them.
            self._to_purge(f"media-{secrets.token_hex(6)}", None, sorted(media), self.config.owner_of(squad), name)
            removed += await cleanup.redact_all(self.matrix, room, old)
            wanted, files = wanted + len(old), files + len(media)
        if removed < wanted:
            warnings.append(f"{wanted - removed} message(s) couldn't be deleted; try again.")
        return removed, files, warnings

    def _sign_out(self, mxid: str) -> None:
        """End the account's page sign-ins (a changed password, a suspension, a delete)."""
        for key, value in self.registry.keys(PAGE):
            if value.endswith("|" + mxid):
                self.registry.unset(key)

    async def reset_password(self, name: str, password: str, admin_password: str) -> None:
        account = self._other(name)
        self._password(password)
        async with self.session(admin_password) as admin:
            reply = await admin.command(f"!admin users reset-password {name} {password}")
        self._sign_out(account.mxid)  # whoever had the old one is out of the page too
        # A suspended account can't sign in, so the new password can only be tried once it's back:
        # Tuwunel's answer has to do.
        if account.suspended_at:
            if "success" not in reply.lower():
                raise UserError(f"Tuwunel didn't change it: {_short(reply)}")
        elif not await self._works(account.mxid, password):
            raise UserError(f"Tuwunel didn't change it: {_short(reply)}")

    async def suspend(self, name: str, admin_password: str) -> list[str]:
        """It can't sign in until unsuspended; its squads pause. Returns their names."""
        account = self._other(name)
        if account.suspended_at:
            raise UserError(f"`{name}` is suspended already.")
        async with self.session(admin_password) as admin:
            if not await admin.lock(account.mxid, True):
                raise UserError("Tuwunel didn't lock the account.")
        account.suspended_at = now()
        self.registry.save_account(account)
        self._sign_out(account.mxid)  # its page sign-ins end (they don't come back with an unsuspend)
        paused = []
        for squad in self.registry.squads(account.mxid):
            if not squad.paused:
                await self.governor.pause(squad, SUSPENDED, by_user=True)
                paused.append(squad.name)
        return paused

    async def unsuspend(self, name: str, admin_password: str) -> list[str]:
        """It can sign in again; the squads its suspension paused go on. Returns their names."""
        account = self._other(name)
        if not account.suspended_at:
            raise UserError(f"`{name}` isn't suspended.")
        async with self.session(admin_password) as admin:
            if await admin.lock(account.mxid, False):
                raise UserError("Tuwunel didn't unlock the account.")
        account.suspended_at = None
        self.registry.save_account(account)
        resumed = []
        for squad in self.registry.squads(account.mxid):
            if squad.paused == SUSPENDED:
                if self.squads.tokenia_refusal(squad):  # its Tokenia was taken away meanwhile
                    gone = tokenia_name(self.config, squad) not in self.config.tokenia_specs()
                    self._repause(squad, GONE if gone else NOT_ALLOWED)
                    continue
                await self.governor.resume(squad)
                resumed.append(squad.name)
        await self.matrix.ensure_control_room(account.mxid)
        return resumed

    def _tokenias(self, names: list[str] | None) -> list[str] | None:
        """An account's Tokenias as stored: in the config's order; None for the primary only."""
        if names is None:
            return None
        known = list(self.config.tokenia_specs())
        chosen = {n.strip().lower() for n in names if n.strip()}
        if unknown := sorted(chosen - set(known)):
            raise UserError(f"Squads has no Tokenia `{unknown[0]}`. It has: {', '.join(known)}.")
        if not chosen:
            raise UserError("Tick at least one Tokenia: an account needs one for its squads.")
        ordered = [n for n in known if n in chosen]
        return None if ordered == known[:1] else ordered

    async def set_tokenias(self, name: str, names: list[str], admin_password: str) -> tuple[list[str], list[str]]:
        """The Tokenias the account may use. Its squads on one taken away pause; those paused that
        way whose Tokenia it may use again resume (or wait for an unsuspend). Returns the paused and
        the resumed squads' names."""
        account = self._other(name)
        chosen = self._tokenias(names)
        async with self.session(admin_password):  # as every change here: the admin's password first
            pass
        account.tokenias = chosen
        self.registry.save_account(account)
        paused, resumed = [], []
        for squad in self.registry.squads(account.mxid):
            allowed = not self.squads.tokenia_refusal(squad)
            if not allowed and not squad.paused:
                await self.governor.pause(squad, NOT_ALLOWED, by_user=True)
                paused.append(squad.name)
            elif allowed and squad.paused == NOT_ALLOWED:
                if account.suspended_at:  # it goes on once the account does
                    self._repause(squad, SUSPENDED)
                else:
                    await self.governor.resume(squad)
                    resumed.append(squad.name)
        return paused, resumed

    def _repause(self, squad, reason: str) -> None:
        """A paused squad stays paused, for another reason: the one that lets it go on later."""
        squad.paused = reason
        self.registry.save_squad(squad)
        self.governor.on_change()

    async def delete(self, name: str, admin_password: str) -> list[str]:
        """The account and everything it has, for good: its squads with their bots, context, tasks and
        rooms, its control room, and its Matrix account. Returns the squads' names."""
        account = self._other(name)
        async with self.session(admin_password) as admin:  # the password first: nothing goes before it checks
            # Shut out first, so it can't open a squad while its squads are being deleted.
            account.suspended_at = account.suspended_at or now()
            self.registry.save_account(account)
            self._sign_out(account.mxid)
            squads = [p.name for p in self.registry.squads(account.mxid)]
            for squad in squads:  # imported conversations stay theirs
                await self._delete_squad(squad, admin, keep=False)
            if account.control_room:
                media, _ = await cleanup.rooms_media(self.matrix, [account.control_room])
                await self.matrix.remove_rooms([account.control_room], "Squads control", account.mxid)
                room, account.control_room = account.control_room, None  # gone: not in use any more
                self.registry.save_account(account)
                self._to_purge(room, room, sorted(media), account.mxid)
                await self._purge(admin)
            reply = await admin.command(f"!admin users deactivate {account.mxid}")
        if "deactivated" not in reply.lower():
            log.warning("deactivating %s: %s", account.mxid, reply)
            raise UserError(f"Its squads are gone, but Tuwunel didn't deactivate the account: {_short(reply)}")
        self.registry.delete_account(account.mxid)
        return squads


def _short(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "no answer").strip()
    return text[:200] + ("…" if len(text) > 200 else "")
