"""A bot's session in its squad's Tokenia: made on its first turn, kept up to date with its folders,
tools, skills and instructions, or taken over from a CLI conversation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from pathlib import Path

from .. import toolbox
from ..agents import agent
from ..errors import TokeniaError, TokeniaGone
from ..gateways import Gateway
from ..keys import ERASE, SCOPE, TOOLS
from ..messages import abilities, tools_line
from ..mxids import localpart
from ..registry import Bot, Squad
from ..tuning import T
from ..wakes import span
from .state import KEEP, MCP_SETUP, session_name

log = logging.getLogger("squads.router")


class SessionSetup:
    """The Router's bots' sessions in Tokenia (a part of the Router: router/core.py)."""

    async def _ensure_session(self, squad: Squad, bot: Bot) -> str:
        gateway = self.gateway_of(squad)  # its squad's Tokenia: sessions, tools, skill files
        if gateway is None:
            raise TokeniaGone(f"squad {squad.name}'s Tokenia isn't in Squads' config any more")
        client = gateway.client
        catalog = await gateway.toolbox.catalog()  # for the squad list in the instructions, and `tools`
        workspace = self._workspace(squad, bot)
        # the squad's files folder too: files the user sends are kept there
        scope = [str(Path(p).expanduser()) for p in bot.scope] + [str(self.files_of(squad))]
        skill = gateway.skill("squads")  # under its root if it has one, kept up to date
        instructions = self.instructions(squad, bot, workspace)
        tools = agent(bot.agent).tools  # not every CLI takes MCP servers per session (Cursor's doesn't)
        own = bot.tools  # its own list (None: its model's defaults)
        # The hash starts with the agent: a session can't change vendor, so a new agent means a new session.
        digest = f"{bot.agent}/" + hashlib.sha256(json.dumps(
            [MCP_SETUP, bot.agent, workspace, scope, instructions, tools, bot.captain, str(skill),
             self.config.mcp_url, T.tool_wait, T.gate_wait] + ([bot.tools] if bot.tools is not None else [])
            ).encode()).hexdigest()[:16]
        if bot.session and bot.session_hash != digest:
            had = bot.session_hash or ""
            if "/" in had and had.split("/", 1)[0] != bot.agent:
                await client.delete_session(bot.session)
                bot.session = None
            else:
                extras, token = self._extras(bot, tools, gateway)
                try:
                    now = await client.get_session(bot.session)
                    given = self._scope_with_others(bot.session, scope, now.get("scope"))
                    servers = self._tools_with_others(bot, now.get("tools"), catalog, own)
                    if servers is not KEEP:
                        extras["tools"] = servers
                    await client.update_session(bot.session, workspace, given, instructions, **extras)
                except TokeniaError as e:
                    if e.status != 404:
                        raise
                    bot.session = None  # gone from Tokenia: start a new one
                else:
                    self.registry.set(SCOPE + bot.session, json.dumps(scope))
                    self._given_tools(bot.session, KEEP if servers is KEEP else own, catalog)
                    self._accept(bot, digest, bot.session, token)
        if bot.session:
            return bot.session
        name = session_name(squad.name, bot.name)
        extras, token = self._extras(bot, tools, gateway)
        if own is not None and own is not KEEP:
            extras["tools"] = self._known_tools(own, catalog)
        try:
            session = await client.create_session(bot.agent, name, workspace, scope, instructions, **extras)
        except TokeniaError as e:
            if e.status != 409:
                raise
            await client.delete_session(name)  # an old session left under this name
            session = await client.create_session(bot.agent, name, workspace, scope, instructions, **extras)
        self.registry.set(SCOPE + session, json.dumps(scope))
        self._given_tools(session, own if own is not None else KEEP, catalog)
        self._accept(bot, digest, session, token)
        return session

    def _scope_with_others(self, session: str, ours: list[str], now: list | None) -> list[str]:
        """The scope to give a session: Squads' folders, and any others something else added since
        (a channels tool bound to the session may add its downloads folder). Without a record of what Squads gave it
        last (sessions from before), everything else there now is kept."""
        def same(path: str) -> str:
            return os.path.realpath(os.path.expanduser(path))
        try:
            sent = [same(p) for p in json.loads(self.registry.get(SCOPE + session) or "null") or ours]
        except (ValueError, TypeError):
            sent = [same(p) for p in ours]
        mine = {same(p) for p in ours}
        return ours + [p for p in now or [] if isinstance(p, str) and same(p) not in mine and same(p) not in sent]

    def _tools_with_others(self, bot: Bot, now: list | None, catalog, own) -> list[str] | None | object:
        """The `tools` to give a session, or KEEP to leave them as they are: the bot's own list
        (`own`), plus names something else added (a channel bound
        to it). Back to its model's defaults after a list: null, or the defaults and those others if
        there are any."""
        if own is KEEP:
            return KEEP
        raw = self.registry.get(TOOLS + bot.session)
        given = json.loads(raw) if raw else None
        if own is None and given is None:
            return KEEP  # Squads never set them: whatever Tokenia and the channels say
        defaults = catalog.default_for(bot.model) if catalog else []
        kept = toolbox.others([n for n in now or [] if isinstance(n, str)], given, defaults)
        if own is None:
            return self._known_tools(list(dict.fromkeys(defaults + kept)), catalog) if kept else None
        return self._known_tools(list(dict.fromkeys(own + kept)), catalog)

    def _known_tools(self, names: list[str], catalog) -> list[str]:
        """Only names the gateway still has: Tokenia refuses a list with one it doesn't know."""
        if catalog is None:
            return names
        gone = [n for n in names if n not in catalog.servers]
        if gone:
            log.warning("tool servers no longer in Tokenia, left out: %s", ", ".join(gone))
        return [n for n in names if n in catalog.servers]

    def _given_tools(self, session: str, ours, catalog) -> None:
        """Record the names Squads itself gave the session (not others' it kept), to replace next time."""
        if ours is KEEP:
            return
        if ours is None:
            self.registry.unset(TOOLS + session)
        else:
            self.registry.set(TOOLS + session, json.dumps([n for n in ours if catalog is None or n in catalog.servers]))

    def _accept(self, bot: Bot, digest: str, session: str, token: str | None) -> None:
        """Record a session Tokenia has accepted, with its MCP token (only once Tokenia has it)."""
        self.registry.set_session(bot.squad, bot.name, session, digest)
        bot.session, bot.session_hash = session, digest
        if token:
            self.registry.set_mcp_token(bot.squad, bot.name, token)

    def _extras(self, bot: Bot, tools: bool, gateway: Gateway | None = None) -> tuple[dict, str | None]:
        """The skill files (where its Tokenia reads them), and the Squads MCP (and crew MCP for
        captains) with a fresh token for this bot. The caller stores the token's hash once Tokenia has
        accepted it."""
        gateway = gateway or self.gateways.primary
        extras: dict = {"instruction_files": [str(gateway.skill("squads"))]
                        + ([str(gateway.skill("crew"))] if bot.captain else [])}
        token = None
        if tools:
            token = secrets.token_urlsafe(32)
            auth = {"Authorization": f"Bearer {token}"}
            # How long a tool call may take: `choose` and `ask` their waits, an approval
            # its own, and some more (Claude takes the longest of a turn's servers; Codex each server's own).
            # Both are in the session's digest, so a changed wait reaches the sessions.
            extras["mcp_servers"] = {"squads": {"url": self.config.mcp_url, "headers": auth, "timeout": T.tool_wait}}
            if bot.captain:
                extras["mcp_servers"]["crew"] = {"url": self.config.crew_url, "headers": auth, "timeout": T.tool_wait}
            if agent(bot.agent).gate:  # its permission prompts and questions come to Squads as polls
                extras["mcp_servers"]["gate"] = {"url": self.config.gate_url, "headers": auth, "timeout": T.gate_wait}
                extras["permission_tool"] = {"server": "gate", "tool": "approve"}
        return extras, token

    def _workspace(self, squad: Squad, bot: Bot) -> str:
        chosen = bot.workspace or squad.workspace
        # the default: under its Tokenia's root if it has one
        path = Path(chosen).expanduser() if chosen else self.config.workspaces_for(squad.tokenia) / squad.name
        if not chosen:  # the squad's shared default folder, open to its Tokenia's user on one with a root
            self.config.make_dir(path, squad.tokenia)
        return str(path)

    def instructions(self, squad: Squad, bot: Bot, workspace: str) -> str:
        user = localpart(self.owner(squad))
        lines = [
            f'You are "{bot.shown}", a bot in Squads: a Matrix chat where AI bots and one human, '
            f'the user "{user}", work together. You belong to the squad "{squad.shown}"'
            + (f" ({squad.about})" if squad.about else "") + ".",
        ]
        if bot.captain:
            lines.append("You are the squad's **captain**. The user talks mainly to you. Give each piece "
                         "of work to the member it fits best, handle the rest yourself, and keep the user "
                         "informed. How to lead the squad is in the crew skill, given with these instructions.")
        elif bot.role:
            lines.append(f"Your role in this squad: {bot.role}.")
        lines.append("\nThe squad:")
        for b in self.registry.bots(squad.name):
            bits = [f"@{b.shown}", "captain" if b.captain else None, b.role,
                    f"{b.agent}/{b.model}" if b.agent else None, b.about, abilities(b),
                    tools_line(b, self.toolbox_of(squad).cached())]
            lines.append("- " + " · ".join(x for x in bits if x) + (" (you)" if b.name == bot.name else ""))
        lines += [
            "",
            f"The user is @{user}. Your workspace is {workspace}.",
            "How to work in Squads is in the Squads skill (SKILL.md), given with these instructions.",
            f"Squads' numbers: a conversation with other bots takes {T.talk_default} messages by default "
            f"after its opening; above that needs a reason, up to {T.talk_captain_cap if bot.captain else T.talk_cap}; "
            f"an extension adds {T.talk_extend}. A question to the user (`choose`) waits "
            f"{span(int(T.choose_wait))} in your turn; an approval waits {span(int(T.approve_wait))}.",
        ]
        if not agent(bot.agent).tools:
            lines.append("You have no Squads tools: your final answer is your only message, so put "
                         "everything in it, and start it with @names to ask members for something. "
                         "To share a document for the user to read and comment on (a plan, a design, a "
                         "report), make the first line of your final answer `📄 <its title>`: the rest is "
                         "the document. The same title again shares a new version. In a conversation with "
                         "other bots, your answer's markers after the @names (`[n]`, `✅`, `➕3`, `🙋`) "
                         "set its budget, close it, extend it or ask the user, as the Squads skill says.")
        if bot.prompt:
            lines += ["", bot.prompt]
        return "\n".join(lines)

    async def adopt(self, squad: Squad, bot: Bot, session: str, workspace: str | None) -> dict:
        """Take over a conversation had in an agent's CLI as the bot's session: import it into
        Tokenia, or take Tokenia's session of it if there is one. Squads' setup (instructions, tools,
        workspace) is applied on its first turn, as after any change. Returns Tokenia's session."""
        name = session_name(squad.name, bot.name)
        self.registry.unset(ERASE + session)  # taken over again: a delete still queued for it is off
        client = self._client(squad)  # the squad's Tokenia
        try:
            found = await client.get_session(session)
        except TokeniaError as e:
            if e.status != 404:
                raise
            found = None
        for attempt in range(2):
            try:
                if found is None:
                    found = await client.import_session(session, name, workspace)
                elif found.get("name") != name:
                    found = await client.rename_session(session, name)
                break
            except TokeniaError as e:
                if e.code != "name_taken" or attempt:
                    raise
                await client.delete_session(name)  # an old session left under this name
        if found.get("open_in_terminal"):
            self._set_in_terminal((squad.name, bot.name), True)
        if "last_exchange" not in found:  # taken over rather than imported now: ask for it
            try:
                found["last_exchange"] = (await client.history(session, 1) or [None])[-1]
            except Exception as e:  # only a courtesy: the import stands without it
                log.info("no history for %s: %s", session, e)
                found["last_exchange"] = None
        return found
