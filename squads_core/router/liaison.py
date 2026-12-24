"""Liaison rooms: two squads' captains and the user; the captains go by their squads' names."""

from __future__ import annotations

import logging

from mautrix.types import MessageEvent, MessageType, RelationType

from ..files import FILE_TYPES
from ..messages import COMMAND_RE, Incoming
from ..mxids import localpart
from ..registry import Bot, Link, Squad

log = logging.getLogger("squads.router")


class LiaisonRooms:
    """Liaison rooms (a part of the Router: router/core.py)."""

    def link_voices(self, link: Link) -> dict[str, Bot]:
        """Who speaks in a liaison room: each squad's captain, by the squad's name."""
        return {name: captain for name in (link.a, link.b) if (captain := self.registry.captain(name))}

    async def _on_link_message(self, evt: MessageEvent, link: Link) -> None:
        """A message in a liaison room: the user's goes to the captains it names (both, naming none); a
        captain's follows the conversation rules, with the squads' names as the speakers, and
        wakes the other captain. Each captain answers in the room, for its squad."""
        if link.state != "open" or evt.sender == self.config.bot_mxid:
            return
        relates = evt.content.relates_to
        if relates and relates.rel_type == RelationType.REPLACE:
            return
        squads = {name: self.registry.squad(name) for name in (link.a, link.b)}
        if None in squads.values():
            return
        owner = self.owner(squads[link.a])
        voices = self.link_voices(link)
        by_mxid = {bot.mxid: name for name, bot in voices.items()}
        speaker = by_mxid.get(evt.sender)  # the squad a captain speaks for; None: the user
        if speaker is None and evt.sender != owner:
            return
        account = self.registry.account(owner)
        if speaker is None and account and account.suspended_at:
            return
        body = evt.content.body or ""
        label = None
        if evt.content.msgtype not in (MessageType.TEXT, MessageType.EMOTE):
            if speaker is None and evt.content.msgtype in FILE_TYPES:
                await self.matrix.notice(evt.room_id, "Files sent here don't reach the captains. Send it in a "
                                         "squad's room, or give a path both squads can read.")
            return
        if speaker is None and self.on_command and COMMAND_RE.match(body):
            reply = await self.on_command(body, None, owner)
            self._user_in_link(link)
            await self.matrix.notice(evt.room_id, reply)
            return
        thread = relates.event_id if relates and relates.rel_type == RelationType.THREAD else None
        if speaker is None:
            self._user_in_link(link)
            # Either squad's name counts, captain or not: one without isn't asked, and the other captain
            # isn't asked in its place.
            named = self._mentioned(evt, by_mxid, set(squads))
            targets = (named & set(voices)) if named else set(voices)
            for name in sorted(named - set(voices)):
                await self.matrix.notice(evt.room_id, f"Squad {squads[name].shown} has no captain, so it wasn't "
                                         f"asked. Make one of its bots captain: `!bot set <name> captain`.")
            if thread:
                await self._user_in_conversation(evt, thread)
        else:
            targets = self._mentioned(evt, by_mxid, set(voices), lead_only=True) - {speaker}
            targets = await self._converse(squads[speaker], evt, voices, speaker, thread, targets, body)
            label = self._labels.pop(evt.event_id, None)
            if not targets:
                return
            passed = await self.governor.allow_message(squads[speaker], evt.room_id, speaker, body)
            if not passed and self._paused(speaker):
                return
            thread = thread or evt.event_id  # between captains, a thread from the first message
        user = localpart(owner)
        to_both = None
        if speaker is None and not named and len(targets) > 1:  # not two conversations about one question
            to_both = (f"{user} wrote to both captains here, naming neither squad: you both read it. If it's for "
                       f"you, answer {user} yourself, here. Ask the other captain only for what you need from it, "
                       "not to pass on what it has read already.")
        incoming = Incoming(speaker or user, body, evt.event_id, thread, from_user=speaker is None,
                            room=evt.room_id, from_bot=speaker is not None, label=label, note=to_both)
        if speaker is not None and not passed and self._keep_for_user(
                evt.room_id, {name: (name, voices[name].name) for name in targets}, incoming):
            return
        for name in sorted(targets):
            squad, captain = squads[name], voices[name]
            if squad.paused:
                if speaker is None:
                    await self.matrix.notice(evt.room_id, f"⏸️ Squad **{squad.shown}** is paused ({squad.paused}), so "
                                             f"@{name} wasn't asked.")
                continue
            if speaker is None and await self._steer(squad, captain.name, incoming):
                continue
            self._enqueue(squad.name, captain.name, incoming)
            if speaker is None:
                await self._tell_waiting(squad, captain.name, incoming)

    def _user_in_link(self, link: Link) -> None:
        for name in (link.a, link.b):
            self.governor.user_active(name)

    def _liaison_where(self, squad: Squad, link: Link, user: str) -> str:
        other = link.other(squad.name)
        return (f"liaison room {link.a} ↔ {link.b}: you speak for squad {squad.name} here, to squad {other}'s "
                f"captain (@{other}), with {user} reading along")
