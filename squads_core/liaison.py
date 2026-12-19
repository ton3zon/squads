"""Liaison between squads: two squads' captains talk in a room of their own, the user with them,
once the user links the squads. Only the user links them; a captain can ask. For now both squads belong
to the same account (cross-account links would need both owners' consent).

In a liaison room each captain speaks for its squad and is addressed by the squad's name (`@api`), so two
captains with the same bot name can't be confused. Messages there follow the router's conversation rules,
with the squads' names as the speakers (router._on_link_message)."""

from __future__ import annotations

import logging

from .errors import UserError
from .mxids import localpart
from .registry import Link, Registry, Squad
from .service import check_name

log = logging.getLogger("squads.liaison")

LINK = "🔗"


def room_name(a: Squad, b: Squad) -> str:
    return f"{a.shown} ↔ {b.shown}"


class Liaison:
    def __init__(self, config, registry: Registry, matrix):
        self.config = config
        self.registry = registry
        self.matrix = matrix

    def owner(self, squad: Squad) -> str:
        return self.config.owner_of(squad)

    def _squad(self, name: str, account: str) -> Squad:
        """A squad of the account's own; any other is as good as missing."""
        squad = self.registry.squad(check_name(name, "squad"))
        if not squad or self.owner(squad) != account:
            raise UserError(f"No squad called `{name}`. `squad list` shows yours.")
        return squad

    def _pair(self, a: str, b: str, account: str) -> tuple[Squad, Squad]:
        first, second = self._squad(a, account), self._squad(b, account)
        if first.name == second.name:
            raise UserError("A squad can't be linked with itself.")
        return first, second

    # the user's commands

    async def open(self, a: str, b: str, account: str) -> tuple[Link, bool]:
        """Link two squads: a new liaison room, or the closed one again (its history kept). Returns the link,
        and whether it was open already."""
        first, second = self._pair(a, b, account)
        link = self.registry.link(first.name, second.name)
        if link and link.state == "open":
            return link, True
        captains = [c.mxid for c in (self.registry.captain(first.name), self.registry.captain(second.name)) if c]
        if link:
            await self.matrix.set_read_only(link.room_id, False)
            for squad in (first, second):  # today's captains in, and ex-captains out
                await self._seat(squad.name, link.room_id)
            self.registry.set_link_state(link, "open")
            await self.matrix.notice(link.room_id, f"{LINK} Linked again: the captains can talk here once more.")
        else:
            x, y = sorted((first, second), key=lambda p: p.name)
            room = await self.matrix.create_link_room(
                room_name(x, y), f"Liaison between squads {x.shown} and {y.shown}: their captains, and you. "
                "Made by Squads; `liaison close` makes it read-only.", account, captains,
                [p.space_id for p in (x, y) if p.space_id])
            link = self.registry.add_link(x.name, y.name, room)
            await self.matrix.notice(room, self.welcome(x, y))
        for squad, other in ((first, second), (second, first)):
            if squad.room_id:
                await self.matrix.notice(squad.room_id, f"{LINK} Linked with squad **{other.shown}**: the captains "
                                         f"talk in the room “{room_name(*sorted((first, second), key=lambda p: p.name))}”.")
        return link, False

    async def close(self, a: str, b: str, account: str) -> Link:
        first, second = self._pair(a, b, account)
        link = self.registry.link(first.name, second.name)
        if not link or link.state != "open":
            raise UserError(f"**{first.shown}** and **{second.shown}** aren't linked.")
        user = localpart(account)
        await self.matrix.notice(link.room_id, f"{LINK} {user} closed this link: the room is read-only now, "
                                 f"its history kept. `liaison open {first.name} {second.name}` opens it again.")
        await self.matrix.set_read_only(link.room_id, True)
        self.registry.set_link_state(link, "closed")
        self._close_conversations(link, user, f"the link closed: {user} closed it")
        return link

    def _close_conversations(self, link: Link, by: str, why: str) -> None:
        """A link closes: its room's conversations still going, or waiting for the user on Needs you,
        close with it, since no one can post there any more."""
        for c in self.registry.conversations(states=("open", "held"), room=link.room_id):
            c.state, c.by, c.summary = "closed", by, why
            self.registry.update_conversation(c)

    def listing(self, account: str) -> str:
        mine = {p.name: p for p in self.registry.squads() if self.owner(p) == account}
        links = [k for k in self.registry.links() if k.a in mine and k.b in mine]
        if not links:
            return (f"{LINK} No links yet. `liaison open <squad> <squad>` lets their captains talk, in a room of "
                    "their own with you.")
        return f"{LINK} **Links**\n\n" + "\n".join(
            f"- **{mine[k.a].shown} ↔ {mine[k.b].shown}** · {k.state}" for k in links)

    def welcome(self, a: Squad, b: Squad) -> str:
        return (f"{LINK} **Liaison between {a.shown} and {b.shown}.** Each squad's captain speaks for it here, "
                f"and is addressed by its squad's name: `@{a.name}`, `@{b.name}`. What you write with no @ goes to "
                "both. Between the captains, each thread is a conversation with a budget, as in a squad room. "
                "What crosses: conclusions, interfaces, and paths to files both squads can read; never secrets. "
                "A request for work becomes a task in the squad that does it, given by its own captain.")

    # captains and squads changing

    async def follow_captain(self, squad_name: str) -> None:
        """The squad's captain changed (or it got its first): the captain is in its open links' rooms,
        and its other bots aren't."""
        captain = self.registry.captain(squad_name)
        for link in self.registry.links(squad_name):
            if link.state != "open":
                continue
            await self._seat(squad_name, link.room_id)
            if captain:
                other = link.other(squad_name)
                await self.matrix.notice(link.room_id, f"{LINK} **{captain.shown}** speaks for {squad_name} "
                                         f"here now (`@{squad_name}`); {other} goes on with them.")

    async def _seat(self, squad_name: str, room: str) -> None:
        """In a link's room, of the squad's bots only its captain."""
        for bot in self.registry.bots(squad_name):
            if bot.captain:
                await self._join(bot.mxid, room)
            else:
                await self.matrix.leave(bot.mxid, room)

    async def bot_leaving(self, squad_name: str, mxid: str) -> None:
        """A bot leaves its squad: out of its squad's liaison rooms too (only a captain is in them)."""
        for link in self.registry.links(squad_name):
            await self.matrix.leave(mxid, link.room_id)

    async def squad_deleted(self, squad: Squad) -> None:
        """A squad is deleted: its links close, their rooms read-only for the other squad and the user,
        and are forgotten (a later squad of the same name starts with none). Its bots left them already,
        each as it went (`bot_leaving`)."""
        for link in self.registry.links(squad.name):
            if link.state == "open":
                await self.matrix.notice(link.room_id, f"{LINK} Squad **{squad.shown}** was deleted, so this link is "
                                         "closed: the room is read-only, its history kept.")
                await self.matrix.set_read_only(link.room_id, True)
            self._close_conversations(link, "link", f"the link closed: squad {squad.shown} was deleted")
            for bot in self.registry.bots(squad.name):  # any still listed (none, once all were dropped)
                await self.matrix.leave(bot.mxid, link.room_id)
            self.registry.delete_link(link)

    async def renamed(self, squad_name: str) -> None:
        """A squad's name is written another way: its links' rooms follow."""
        for link in self.registry.links(squad_name):
            a, b = self.registry.squad(link.a), self.registry.squad(link.b)
            if a and b:
                try:
                    await self.matrix.set_room_name(link.room_id, room_name(a, b))
                except Exception as e:  # only how it's shown
                    log.warning("couldn't rename the liaison room %s: %s", link.room_id, e)

    async def _join(self, mxid: str, room: str) -> None:
        try:
            await self.matrix.join(mxid, room)
        except Exception as e:  # it joins when it next posts there
            log.warning("%s couldn't join the liaison room %s: %s", mxid, room, e)

    # for the captains' tools

    def directory(self, squad_name: str) -> list[tuple[Squad, Link | None]]:
        """The other squads of the same account, each with its link to this one, if any."""
        squad = self.registry.squad(squad_name)
        if not squad:
            return []
        account = self.owner(squad)
        return [(p, self.registry.link(squad_name, p.name)) for p in self.registry.squads()
                if p.name != squad_name and self.owner(p) == account]

    def open_link(self, squad_name: str, other: str) -> Link:
        """The open link between a squad and another, for a captain's tool; refused otherwise."""
        other = other.strip().lstrip("@").lower()
        mine = {p.name: (p, link) for p, link in self.directory(squad_name)}
        if other not in mine:
            raise UserError(f"No squad called `{other}`: `squads` lists the others.")
        link = mine[other][1]
        if not link or link.state != "open":
            raise UserError(f"{squad_name} and {other} aren't linked. Ask the user with `request_liaison`.")
        return link
