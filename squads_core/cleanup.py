"""Deleting for good in Tuwunel's database: a deleted squad's rooms and files, and a squad
room's old messages. Both need Tuwunel admin commands, so they run with the admin's password for
that one action (an accounts.AdminSession), like account actions; Squads is no server admin.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets

from .keys import PURGE
from .tuning import T

log = logging.getLogger("squads.cleanup")

MESSAGE_TYPES = ("m.room.message", "m.reaction", "m.sticker")  # what "messages" covers when clearing
DELETED = "Successfully deleted"


def to_purge(registry, key: str | None, room: str | None, media: list[str], owner: str | None = None,
             squad: str | None = None) -> None:
    """Record what the next server clean-up deletes: a room, and of the files its messages pointed to,
    the ones `owner`, `squad`'s bots or Squads uploaded (uploaded_by). No key: files on their own."""
    if room or media:
        registry.set(PURGE + (key or f"media-{secrets.token_hex(6)}"),
                     json.dumps({"room": room, "media": media, "owner": owner, "squad": squad}))


def media_of(event: dict) -> set[str]:
    """The files an event points to (as Tuwunel's own delete-by-event reads them)."""
    content = event.get("content") or {}
    urls = {content.get("url"), (content.get("info") or {}).get("thumbnail_url"),
            (content.get("file") or {}).get("url")}
    return {u for u in urls if isinstance(u, str) and u.startswith("mxc://")}


def uploaded_by(config, owner: str | None, squad: str | None):
    """Whose uploads a clean-up deletes: the account whose squad or messages went, that squad's bots
    (present and past: their Matrix IDs start @<prefix><squad>_), and Squads itself. A file anyone
    else uploaded is only pointed to from there, and stays."""
    bots = f"@{config.user_prefix}{squad}_" if squad else None
    ours = f":{config.server_name}"

    def mine(user: str) -> bool:
        if user == config.bot_mxid or (owner and user == owner):
            return True
        return bool(bots and user.startswith(bots) and user.endswith(ours))
    return mine


async def owned_media(admin, mxcs: set[str], mine, elsewhere) -> tuple[set[str], set[str], list[str]]:
    """Of the files a clean-up found, the ones to delete: on this server, uploaded by `mine`, and not
    pointed to from a room Squads still has (`await elsewhere()`: those files, or None if a room
    couldn't be read; asked only when a file would go). Returns (delete, retry, warnings): `retry` are
    the ones to ask about again; every other one is settled (deleted next, kept, or gone already)."""
    delete, retry, warnings = set(), set(), []
    server = f"mxc://{admin.config.server_name}/"
    for mxc in sorted(mxcs):
        if not mxc.startswith(server):
            continue  # another server's file: not Squads' to delete
        try:
            user = await admin.uploader(mxc)
        except Exception as e:
            retry.add(mxc)
            warnings.append(str(e))
            continue
        if user and mine(user):
            delete.add(mxc)
        elif user is not None:
            log.info("keeping %s: uploaded by %s, only pointed to here", mxc, user or "nobody recorded")
    if len(warnings) > 3:
        warnings = warnings[:3] + [f"…and {len(warnings) - 3} more files Tuwunel didn't say about."]
    if delete:
        shown = await elsewhere()
        if shown is None:  # unknown, so none goes: asked again next time
            retry |= delete
            delete = set()
            warnings.append("Squads couldn't read one of its rooms, so no file was deleted (one may still be "
                            "shown there).")
        else:
            delete -= shown  # still shown in a room Squads has: kept, settled
    return delete, retry, warnings


async def delete_media(admin, mxcs: set[str]) -> tuple[list[str], set[str]]:
    """Delete files from Tuwunel's media store, in batches (one admin command is one event, and an
    event is at most 64 KB). Returns warnings, and the files not confirmed deleted."""
    left = set(mxcs)
    warnings: list[str] = []
    batch = sorted(mxcs)
    for i in range(0, len(batch), T.media_batch):  # 300 files make about 20 KB, well under an event's 64 KB
        part = batch[i:i + T.media_batch]
        try:
            reply = await admin.command("!admin media delete-list\n```\n" + "\n".join(part) + "\n```")
        except Exception as e:
            warnings.append(f"Tuwunel didn't take a list of {len(part)} file(s) to delete: {e}")
            continue
        match = re.search(r"deleted (\d+) total", reply)
        if not match:
            log.warning("deleting %d files: %s", len(part), reply)
            warnings.append(f"Tuwunel didn't confirm deleting {len(part)} file(s): {reply[:200]}")
            continue
        left -= set(part)
        if int(match[1]) < len(part):  # already gone, most likely (e.g. a file posted twice)
            log.info("deleted %s of %d files", match[1], len(part))
    return warnings, left


async def delete_room(admin, room_id: str) -> list[str]:
    """Delete a room from Tuwunel's database (everyone has left it). Returns warnings."""
    reply = ""
    for command in (f"!admin rooms delete {room_id}", f"!admin rooms delete {room_id} --force"):
        try:
            reply = await admin.command(command)
        except Exception as e:
            reply = str(e)
        if DELETED in reply:
            return []
    log.warning("deleting room %s: %s", room_id, reply)
    return [f"Tuwunel didn't delete room `{room_id}`: {reply[:200]}"]


async def rooms_media(matrix, room_ids: list[str]) -> tuple[set[str], list[str]]:
    """Every file posted in these rooms (read before Squads leaves them), and warnings."""
    found: set[str] = set()
    warnings: list[str] = []
    for room_id in room_ids:
        try:
            for event in await matrix.all_events(room_id):
                found |= media_of(event)
        except Exception as e:  # the room's files then stay; the rest still goes
            log.warning("reading %s for its files: %s", room_id, e)
            warnings.append(f"Squads couldn't read `{room_id}` for its files, so they may remain: {e}")
    return found, warnings


def old_messages(events: list[dict], keep: int, keep_threads: set[str]) -> list[dict]:
    """Which messages "keep the latest `keep`" removes. `events` are the room's, newest first.
    Kept: the latest `keep` messages of the main timeline, with their threads; the threads in
    `keep_threads` (open tasks, and the board), with their roots; edits and reactions of anything
    kept, except old versions of the board (only its latest edit stays). Already-deleted messages
    are left alone and don't count."""
    def rel(e: dict) -> dict:
        return (e.get("content") or {}).get("m.relates_to") or {}
    live = [e for e in events if e.get("type") in MESSAGE_TYPES and e.get("state_key") is None
            and e.get("content") and not (e.get("unsigned") or {}).get("redacted_because")]
    by_id = {e.get("event_id"): e for e in live}
    main = [e["event_id"] for e in live if e.get("type") != "m.reaction"
            and rel(e).get("rel_type") not in ("m.thread", "m.replace", "m.annotation")]
    kept_roots = set(main[:keep]) | keep_threads
    edits_of: dict[str, str] = {}  # target -> its newest edit (events are newest first)
    for e in live:
        if rel(e).get("rel_type") == "m.replace":
            edits_of.setdefault(rel(e).get("event_id"), e["event_id"])

    memo: dict[str, bool] = {}

    def kept(event_id: str, depth: int = 0) -> bool:
        if event_id in memo:
            return memo[event_id]
        e = by_id.get(event_id)
        if e is None or depth > T.cleanup_depth:  # deleted already, older than the history read, or a loop
            return True
        r = rel(e)
        if event_id in kept_roots:
            result = True
        elif r.get("rel_type") == "m.thread":
            result = r.get("event_id") in kept_roots
        elif r.get("rel_type") == "m.replace":  # a kept message keeps only its newest edit
            result = kept(r.get("event_id"), depth + 1) and edits_of.get(r.get("event_id")) == event_id
        elif r.get("rel_type") == "m.annotation":
            result = kept(r.get("event_id"), depth + 1)
        else:
            result = False
        memo[event_id] = result
        return result

    return [e for e in live if not kept(e["event_id"])]


async def redact_all(matrix, room_id: str, events: list[dict]) -> int:
    """Redact these events as Squads (it outranks everyone in its rooms). Returns how many went."""
    gate = asyncio.Semaphore(T.redact_at_once)
    done = 0

    async def one(event_id: str) -> None:
        nonlocal done
        async with gate:
            try:
                await matrix.redact(room_id, event_id, "Squads: old messages cleared")
                done += 1
            except Exception as e:
                log.warning("redacting %s in %s: %s", event_id, room_id, e)
    await asyncio.gather(*(one(e["event_id"]) for e in events))
    return done
