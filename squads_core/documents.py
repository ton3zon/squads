"""Shared documents: a plan, a design or a report a bot shares for the user to read and comment on.

A bot shares one with the `share` tool, with `post_file` on a Markdown file, or (any agent, Cursor
included) with a final answer whose first line is `📄 <title>`. Each version is a file in the squad's
files folder (`docs/<id>/v<n>.md`); a card in the chat links to it on the Squads page, where the user
reads it, comments on a part of it, approves it, or sees what changed since the version before.

Comments and approvals go into the document's thread as Squads' notices, and to the bot that shared it
as a message from the user, so they reach every agent. Sharing again under the same title (or naming
the document) adds a version: its card goes in the same thread.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
from pathlib import Path

from . import safefs
from .agents import agent
from .errors import ToolError
from .messages import Incoming
from .progress import one_line
from .registry import Doc
from .tuning import T

log = logging.getLogger("squads.documents")

SIGN = "📄"
ANSWER_RE = re.compile(rf"^\s*{SIGN}\s*(.+?)\s*$")  # a final answer shared as a document: its first line
HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*#*\s*$")


def clean_title(title: str) -> str:
    return " ".join((title or "").split()).strip("#*_` ")[:T.doc_max_title].strip()


def as_document(text: str) -> tuple[str, str] | None:
    """A final answer that is a document: its title and its text. None for an ordinary answer."""
    first, _, rest = text.strip().partition("\n")
    match = ANSWER_RE.match(first)
    if not match or not rest.strip():
        return None
    title = clean_title(match.group(1))
    return (title, rest.strip()) if title else None


def outline(text: str) -> list[str]:
    """The document's headings, outside code blocks."""
    found, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and (m := HEADING_RE.match(line)):
            found.append(one_line(m.group(1), T.doc_heading))
    return found


class Documents:
    def __init__(self, config, registry, matrix, router):
        self.config, self.registry, self.matrix, self.router = config, registry, matrix, router
        self.on_change = lambda: None
        self._locks: dict[str, asyncio.Lock] = {}
        self._widgets: set[str] = set()  # squad rooms given the Documents widget since Squads started

    # files

    def _names(self, doc: Doc, version: int) -> list[str]:
        return [doc.squad, str(doc.id), f"v{version}.md"]

    def copy_place(self, doc: Doc) -> tuple[Path, list[str], str | None]:
        """Where the bots' copy of a document goes: its squad's files folder (on its Tokenia), as a
        folder only Squads' user controls and the names below it; and the squad's Tokenia."""
        squad = self.registry.squad(doc.squad)
        tokenia = squad.tokenia if squad else None
        files = self.config.squad_files(doc.squad, tokenia)
        top, names = self.config.safe_place(files, tokenia)
        return top, names + ["docs", str(doc.id)], tokenia

    def text(self, doc: Doc, version: int | None = None) -> str | None:
        """A version's text, from Squads' own copy (never the bots')."""
        try:
            return safefs.read(self.config.docs_root, self._names(doc, version or doc.version)).decode()
        except (OSError, UnicodeDecodeError):
            return None

    def adopt(self) -> int:
        """At start, before any bot runs: documents shared before Squads kept its own copies get them,
        from the files folder, read without following a link. Returns how many versions."""
        adopted = 0
        for squad in self.registry.squads():
            for doc in self.registry.docs(squad.name):
                for version in range(1, doc.version + 1):
                    names = self._names(doc, version)
                    if (self.config.docs_root.joinpath(*names)).exists():
                        continue
                    try:
                        top, folder, _ = self.copy_place(doc)
                        safefs.write(self.config.docs_root, names, safefs.read(top, folder + [names[-1]], T.max_doc))
                        adopted += 1
                    except OSError as e:
                        log.warning("document #%s v%s of %s: no copy to keep (%s)", doc.id, version, squad.name, e)
        return adopted

    def changes(self, doc: Doc, version: int) -> list[tuple[str, str]]:
        """What changed from the version before: (kind, line), kind being add, del, same or gap."""
        before, after = self.text(doc, version - 1), self.text(doc, version)
        if before is None or after is None:
            return []
        lines = []
        for line in list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=T.doc_diff_context))[2:]:
            kind = {"+": "add", "-": "del", "@": "gap"}.get(line[:1], "same")
            lines.append((kind, "⋯" if kind == "gap" else line[1:]))
        return lines

    def link(self, doc: Doc, version: int | None = None) -> str | None:
        if not self.config.page_address:
            return None
        url = f"{self.config.page_address.rstrip('/')}/#/squad/{doc.squad}/doc/{doc.id}"
        return url + (f"/v/{version}" if version else "")

    # sharing

    async def share(self, squad_name: str, bot: str, title: str, text: str, thread: str | None = None,
                    doc_id: int | None = None, note: str | None = None, room: str | None = None) -> Doc:
        """Share a document, or a new version of one: the same title from the same bot, or `doc_id`."""
        title, text, note = clean_title(title), (text or "").strip(), one_line(note or "", T.doc_note) or None
        squad = self.registry.squad(squad_name)
        if not squad or not squad.room_id:
            raise ToolError("Your squad has no room.")
        if not title:
            raise ToolError("Give the document a title.")
        if not text:
            raise ToolError("The document is empty.")
        if len(text.encode()) > T.max_doc:
            raise ToolError(f"The document is over {T.max_doc // 1024} KB: split it, or post it as a file.")
        async with self._locks.setdefault(squad_name, asyncio.Lock()):
            if doc_id is not None:
                doc = self.registry.doc(doc_id)
                if not doc or doc.squad != squad_name:
                    raise ToolError(f"Your squad has no document #{doc_id}.")
            else:
                doc = next((d for d in self.registry.docs(squad_name)
                            if d.bot == bot and d.title.casefold() == title.casefold()), None)
            new = doc is None
            if new:
                doc = self.registry.add_doc(squad_name, bot, title)
                version = 1
            else:
                version = doc.version + 1
            try:  # Squads' own copy, then the bots': neither through a link a bot put in their way
                await asyncio.to_thread(safefs.write, self.config.docs_root, self._names(doc, version), text + "\n")
                top, folder, tokenia = self.copy_place(doc)
                dirs, files = self.config.file_modes(tokenia)  # shared on a Tokenia with a root
                await asyncio.to_thread(safefs.write, top, folder + [f"v{version}.md"], text + "\n", files, dirs)
            except OSError as e:  # a full disk, a folder it can't write in: nothing is recorded
                log.warning("couldn't write document #%s v%s of %s: %s", doc.id, version, squad_name, e)
                if new:
                    self.registry.drop_doc(doc.id)
                raise ToolError(f"Squads couldn't save the document ({e.strerror or e}). Nothing was shared: "
                                "try again later, or tell the user.") from None
            doc.title, doc.version, doc.note, doc.state = title, version, None if new else note, "review"
            if new:  # a document shared in a direct chat lives there
                doc.room = room if room and room != squad.room_id else None
            where = doc.thread or thread
            card = await self.router._post(squad_name, bot, doc.room or squad.room_id, where, None,
                                           self.card(doc, text))
            doc.card = card or doc.card
            doc.thread = where or card
            self.registry.update_doc(doc)
        if doc.thread:
            self.router.thread_bots.setdefault(doc.thread, set()).add(bot)  # comments there reach it
        await self._widget(squad)
        self.on_change()
        if not card:
            raise ToolError(f"Saved as {SIGN} #{doc.id} v{version}, but Matrix refused its card.")
        return doc

    def card(self, doc: Doc, text: str) -> str:
        head = f"{SIGN} **{doc.title}** · v{doc.version}" + (f" · {doc.note}" if doc.note else "")
        lines = [head]
        sections = outline(text)
        if sections:
            more = len(sections) - T.doc_outline
            lines.append("_" + " · ".join(sections[:T.doc_outline]) + (f" · and {more} more" if more > 0 else "") + "_")
        link = self.link(doc)
        lines.append(f"[Read it and comment]({link})" if link else
                     f"_On the Squads page: {doc.squad} › Documents._")
        return "\n\n".join(lines)

    async def _widget(self, squad) -> None:
        """The squad room's Documents widget (Room info › Extensions), once a document is shared there."""
        if not self.config.page_address or squad.name in self._widgets:
            return
        self._widgets.add(squad.name)
        try:
            await self.matrix.pin_widget(squad.room_id, f"{self.config.page_address.rstrip('/')}/#/squad/"
                                         f"{squad.name}/docs", widget_id="squads-docs", name="Documents",
                                         container=None)
        except Exception as e:  # a convenience: the card's link works without it
            log.warning("couldn't add the Documents widget to %s: %s", squad.name, e)

    # the user's side

    def _ready(self, doc: Doc):
        squad = self.registry.squad(doc.squad)
        bot = self.registry.bot(doc.squad, doc.bot)
        if not squad or not squad.room_id:
            raise ToolError("Its squad has no room.")
        if not bot:
            raise ToolError(f"{doc.bot}, who shared it, isn't in {doc.squad} any more.")
        return doc.room or squad.room_id, bot  # a document shared in a direct chat lives there

    async def comment(self, doc: Doc, user: str, text: str, version: int | None = None,
                      quote: str | None = None) -> str:
        """The user's comment, on the whole document or one part of it (`quote`), for the bot that shared it."""
        text = (text or "").strip()
        if not text:
            raise ToolError("Write a comment.")
        room, bot = self._ready(doc)
        version = version if version and 1 <= version <= doc.version else doc.version
        quote = " ".join((quote or "").split())[:T.doc_max_quote]
        quoted = f"\n\n> {quote}" if quote else ""
        about = f"{SIGN} #{doc.id} \"{doc.title}\", v{version}" + (f" (it's at v{doc.version} now)"
                                                                  if version != doc.version else "")
        event = await self.matrix.notice(room, f"💬 **{user}** on v{version}:{quoted}\n\n{text}",
                                         thread=doc.thread)
        how = (f"`share` with doc={doc.id}" if agent(bot.agent).tools else
               f"a final answer that starts with the line `{SIGN} {doc.title}`")
        self.router.deliver(doc.squad, doc.bot, Incoming(
            user, f"@{doc.bot} a comment on your document {about}" + (", on this part:" if quote else ":")
            + quoted + f"\n\n{text}\n\nAnswer here, or revise the document: {how} adds a version.",
            event or "", doc.thread, from_user=True, room=doc.room))
        async with self._locks.setdefault(doc.squad, asyncio.Lock()):  # a version shared meanwhile stays
            doc = self.registry.doc(doc.id) or doc
            doc.state = "seen"
            self.registry.update_doc(doc)
        self.router.governor.user_active(doc.squad)
        self.on_change()
        return f"Sent your comment to {doc.bot}."

    async def approve(self, doc: Doc, user: str, version: int | None = None) -> str:
        """Approve `version`, the one the user read: refused if a newer one arrived meanwhile.
        Under the squad's lock, so no new version lands between the check and the approval."""
        async with self._locks.setdefault(doc.squad, asyncio.Lock()):
            doc = self.registry.doc(doc.id) or doc
            if version is not None and version != doc.version:
                raise ToolError(f"v{doc.version} arrived meanwhile: read it first."
                                if version < doc.version else f"Document #{doc.id} has no v{version}.")
            room, _ = self._ready(doc)
            event = await self.matrix.notice(room, f"✅ **{user}** approved v{doc.version} of "
                                             f"{SIGN} {doc.title}.", thread=doc.thread)
            self.router.deliver(doc.squad, doc.bot, Incoming(
                user, f"@{doc.bot} I approved v{doc.version} of your document {SIGN} #{doc.id} \"{doc.title}\": "
                      "go ahead with it.", event or "", doc.thread, from_user=True, room=doc.room))
            doc.state = "approved"
            self.registry.update_doc(doc)
        self.router.governor.user_active(doc.squad)
        self.on_change()
        return f"Approved v{doc.version}; {doc.bot} goes ahead."

    def dismiss(self, doc: Doc) -> None:
        """Read, nothing to say: off the Needs you list until a new version."""
        doc.state = "seen"
        self.registry.update_doc(doc)
        self.on_change()
