"""Squads core's Tokenia client: the model list, sessions, and turns (Tokenia's /help)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from . import agents
from .errors import TokeniaError
from .tuning import T

log = logging.getLogger("squads.tokenia")

DONE = ("completed", "failed", "cancelled")
ORIGIN = "squads"  # the origin of every turn Squads starts (Tokenia's 745ac6e): squads:<a start's own id>
ORIGINS_KEPT = 500  # the latest of Squads' turns seen starting, kept by origin (start_turn)


class TokeniaClient:
    def __init__(self, url: str, key: str | None = None, name: str = "main"):
        self.url = url.rstrip("/")
        self.name = name  # which of Squads' Tokenias it is, for logs
        # Tokenia asks no key on its own machine; one elsewhere (or behind a proxy) is sent as a Bearer token
        self._headers = {"Authorization": f"Bearer {key}"} if key else {}
        self._http: aiohttp.ClientSession | None = None
        self._streams: aiohttp.ClientSession | None = None
        # Squads' own turns seen starting in the session events: origin -> response. A start whose answer
        # was lost finds its turn here even if it has ended already.
        self._origins: dict[str, str] = {}

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=T.tokenia_timeout),
                                               headers=self._headers)
        return self._http

    @property
    def streams(self) -> aiohttp.ClientSession:
        """Long-lived streams (a turn's events, the session events) get their own connections, as many
        as needed, so however many turns run, calls never queue behind them for one."""
        if self._streams is None or self._streams.closed:
            self._streams = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0), headers=self._headers)
        return self._streams

    async def close(self) -> None:
        for http in (self._http, self._streams):
            if http and not http.closed:
                await http.close()

    async def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        async with self.http.request(method, f"{self.url}{path}", json=body) as resp:
            try:
                data = await resp.json(content_type=None) if resp.content_length != 0 else None
            except ValueError:  # not JSON: a proxy's or a crashing server's error page
                data = None
                if resp.status < 400:
                    raise TokeniaError(502, f"Tokenia sent something that isn't JSON for {path}") from None
            if resp.status >= 400:
                err = (data or {}).get("error", {}) if isinstance(data, dict) else {}
                raise TokeniaError(resp.status, err.get("message") or resp.reason, err.get("code"))
            return data

    async def models(self) -> list[dict]:
        """Tokenia's models as it lists them (`GET /v1/models`)."""
        return (await self._call("GET", "/v1/models"))["data"]

    async def agent_models(self) -> dict[str, list[str]] | None:
        """{vendor: [model ids]} for Tokenia's agent models, e.g. {"claude": ["claude", "claude-flash"]}.
        What each agent can do is recorded on the way (agents.learn)."""
        try:
            data = (await self._call("GET", "/v1/models"))["data"]
        except Exception as e:  # Tokenia down or changed: the caller warns and goes on
            log.warning("Tokenia %s models: %s", self.name, e)
            return None
        agents.learn(data, self.name)
        catalog: dict[str, list[str]] = {}
        for model in data:
            if model.get("type") == "agent" and model.get("vendor"):
                catalog.setdefault(model["vendor"], []).append(model["id"])
        return catalog

    async def tool_servers(self) -> dict | None:
        """Tokenia's tool servers (`GET /v1/tools`): {"data": [{"name", "builtin", "description",
        "tools"}], "defaults": {<agent model>: [names]}}. None if it can't be reached."""
        try:
            return await self._call("GET", "/v1/tools")
        except Exception as e:
            log.warning("Tokenia %s tool servers: %s", self.name, e)
            return None

    async def quota(self) -> list[dict]:
        """How much of each plan's usage windows is left (Claude Code, Codex): Tokenia's GET /v1/quota."""
        return (await self._call("GET", "/v1/quota"))["data"]

    # sessions

    async def create_session(self, vendor: str, name: str, workspace: str, scope: list[str],
                             instructions: str | None, **extra: Any) -> str:
        """`extra`: more session fields, e.g. `mcp_servers` and `instruction_files`."""
        body = {"vendor": vendor, "name": name, "workspace": workspace, "scope": scope,
                "instructions": instructions, **extra}
        return (await self._call("POST", "/v1/sessions", body))["id"]

    async def update_session(self, session: str, workspace: str, scope: list[str],
                             instructions: str | None, **extra: Any) -> None:
        await self._call("PATCH", f"/v1/sessions/{session}",
                         {"workspace": workspace, "scope": scope, "instructions": instructions, **extra})

    async def delete_session(self, session: str) -> None:
        try:
            await self._call("DELETE", f"/v1/sessions/{session}")
        except TokeniaError as e:
            if e.status != 404:
                raise

    # turns

    async def import_session(self, session: str, name: str, workspace: str | None = None) -> dict:
        """Make a Tokenia session of a conversation had in an agent's CLI (`claude:<id>`, …): a shared
        session, which Tokenia never erases."""
        body = {"id": session, "name": name}
        if workspace:
            body["workspace"] = workspace
        return await self._call("POST", "/v1/sessions", body)

    async def history(self, session: str, limit: int = 1) -> list[dict]:
        """A session's last exchanges, oldest first: {"user", "assistant", "at"} as text (no tool calls),
        read from the CLI's own files, so turns had in a terminal are there too."""
        return (await self._call("GET", f"/v1/sessions/{session}/history?limit={limit}")).get("data") or []

    async def rename_session(self, session: str, name: str) -> dict:
        return await self._call("PATCH", f"/v1/sessions/{session}", {"name": name})

    async def get_session(self, session: str) -> dict:
        return await self._call("GET", f"/v1/sessions/{session}")

    async def compact(self, session: str, instructions: str | None = None) -> str:
        """Compact the session's conversation now, as the CLI's `/compact` does. It runs
        like a turn, in the background: returns the response id, to wait for. 409 while busy, 400 for
        instructions to a CLI other than Claude, 501 for one that can't (Cursor). It carries Squads'
        origin, as turns do (Tokenia 015e063), so the session events don't show it as someone else's."""
        body: dict = {"background": True, "priority": "high", "origin": f"{ORIGIN}:{secrets.token_hex(6)}"}
        if instructions:
            body["instructions"] = instructions
        return (await self._call("POST", f"/v1/sessions/{session}/compact", body))["id"]

    async def session_events(self) -> AsyncIterator[dict]:
        """Tokenia's stream of session events (server-sent): {"type": "session.opened", "session",
        "terminal"} or {"type": "session.released", "session"} for a terminal, and
        {"type": "session.turn.started" | "session.turn.ended", "session", "response", "origin"} for
        every turn on a session (`status` at the end). It starts with a session.opened for each
        session open now and a session.turn.started for each turn running now, and runs until the
        connection ends."""
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=T.tokenia_connect, sock_read=T.events_read_timeout)
        async with self.streams.get(f"{self.url}/v1/sessions/events", timeout=timeout) as resp:
            if resp.status != 200:
                raise TokeniaError(resp.status, "the session event stream was refused")
            data: list[str] = []
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data:
                        try:
                            event = json.loads("\n".join(data))
                        except ValueError:
                            log.warning("Tokenia sent an event that isn't JSON")
                        else:
                            self._seen(event)
                            yield event
                    data = []
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())

    def _seen(self, event: dict) -> None:
        """Note a turn of Squads' own starting (session events), by its origin: see start_turn."""
        if not isinstance(event, dict) or event.get("type") != "session.turn.started":
            return
        origin, response = event.get("origin"), event.get("response")
        if isinstance(origin, str) and origin.startswith(ORIGIN + ":") and isinstance(response, str):
            self._origins[origin] = response
            while len(self._origins) > ORIGINS_KEPT:
                del self._origins[next(iter(self._origins))]

    async def follow_turn(self, response: str, starting_after: int | None = None) -> AsyncIterator[dict]:
        """A running turn's live events (Responses streaming, server-sent): the reply's text deltas and
        `agent_activity` items. Ends with the turn. Each event has a
        `sequence_number`; pass the last one seen as `starting_after` to pick up after a break."""
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=T.tokenia_connect, sock_read=None)
        query = "?stream=true" + (f"&starting_after={starting_after}" if starting_after is not None else "")
        async with self.streams.get(f"{self.url}/v1/responses/{response}{query}", timeout=timeout) as resp:
            if resp.status != 200:
                raise TokeniaError(resp.status, f"the stream of {response} was refused")
            data: list[str] = []
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data:
                        try:
                            yield json.loads("\n".join(data))
                        except ValueError:
                            log.warning("Tokenia sent an event that isn't JSON")
                    data = []
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())

    async def in_terminal(self, session: str) -> bool | None:
        """Whether the session is open in a terminal (`tokenia open`). None: Tokenia couldn't say (down,
        unreachable, 5xx), so the caller keeps waiting rather than fail."""
        try:
            return bool((await self.get_session(session)).get("open_in_terminal"))
        except TokeniaError as e:
            return False if e.status < 500 else None
        except (aiohttp.ClientError, TimeoutError) as e:
            log.info("asking whether %s is open in a terminal: %s", session, e)
            return None

    async def start_turn(self, session: str, model: str, text: str, access: str,
                         priority: str = "normal", terminal_note: str | None = None, on_terminal=None,
                         on_busy=None) -> str:
        """Start a background turn; returns the response id. Waits for as long as it takes while the
        session is busy: with another turn (one a channel started, say), or open in a terminal. After
        a terminal it starts with `terminal_note`; `on_terminal(True/False)` is told when that wait starts and
        ends. `on_busy()` is told once if another turn holds it for over T.busy_note seconds. Rides out
        dropped connections and 5xx for up to T.wait_give_up seconds in a row: a request that did
        start the turn is recognised by its origin (on the session's running turn, or in the session events
        if it has ended already), so the turn is never started twice. `priority`
        (high, normal, low) picks who gets Tokenia's next free run slot."""
        origin = f"{ORIGIN}:{secrets.token_hex(6)}"  # ours, and this start's: see _started
        body = {"model": model, "conversation": session, "input": text, "background": True,
                "extra_access": access, "priority": priority, "origin": origin}
        loop = asyncio.get_running_loop()
        was_in_terminal, lost = False, False
        busy_since: float | None = None
        failing_since: float | None = None
        while True:
            # A try whose answer was lost may have started the turn, and it may have ended since: then no
            # 409 says so. Look for it first, running or seen starting.
            if lost and (mine := self._origins.get(origin) or await self._started(session, origin)):
                if was_in_terminal and on_terminal:
                    on_terminal(False)
                return mine
            try:
                response = (await self._call("POST", "/v1/responses", body))["id"]
            except (aiohttp.ClientError, TimeoutError, TokeniaError) as e:
                if not isinstance(e, TokeniaError) or e.status >= 500:  # it may or may not have started
                    lost = True
                    failing_since = failing_since or loop.time()
                    if loop.time() - failing_since > T.wait_give_up:
                        raise TokeniaError(503, f"Tokenia didn't answer for {T.wait_give_up / 60:.0f} minutes: "
                                                f"{e}") from e
                    log.warning("starting a turn on %s: %s; trying again", session, e)
                    await asyncio.sleep(T.start_retry)
                    continue
                failing_since = None
                if e.code != "session_busy":
                    raise
                if lost and (mine := await self._started(session, origin)):
                    response = mine  # a try whose answer was lost did start it
                elif await self.in_terminal(session):
                    if not was_in_terminal:
                        was_in_terminal = True
                        if terminal_note:
                            body["input"] = terminal_note + "\n" + text
                        if on_terminal:
                            on_terminal(True)
                    await asyncio.sleep(T.hold_poll)
                    continue
                else:
                    busy_since = busy_since or loop.time()
                    if on_busy and loop.time() - busy_since >= T.busy_note:
                        on_busy()
                        on_busy = None
                    await asyncio.sleep(T.busy_poll)
                    continue
            # Started, with the note if it waited for a terminal. (Failed or cancelled while it waited,
            # it's still open there: the router finds out when it closes, and the note waits for the next turn.)
            if was_in_terminal and on_terminal:
                on_terminal(False)
            return response

    async def _started(self, session: str, origin: str) -> str | None:
        """The session's running turn, if this start's origin is on it."""
        try:
            running = (await self.get_session(session)).get("active_response")
            if running and (await self._call("GET", f"/v1/responses/{running}")).get("origin") == origin:
                return running
        except (aiohttp.ClientError, TimeoutError, TokeniaError):
            pass
        return None

    async def wait_turn(self, response: str, poll: float | None = None, give_up: float | None = None) -> dict:
        """Poll until the turn ends; returns the final response object. Rides out Tokenia restarts and
        network trouble (connection errors, timeouts, 5xx) for up to `give_up` seconds in a row."""
        give_up = T.wait_give_up if give_up is None else give_up
        poll = T.turn_poll if poll is None else poll
        loop = asyncio.get_running_loop()
        failing_since: float | None = None
        while True:
            try:
                data = await self._call("GET", f"/v1/responses/{response}")
            except (aiohttp.ClientError, TimeoutError, TokeniaError) as e:
                if isinstance(e, TokeniaError) and e.status < 500:
                    raise  # 404: Tokenia doesn't know this turn (any more)
                failing_since = failing_since or loop.time()
                if loop.time() - failing_since > give_up:
                    raise TokeniaError(503, f"Tokenia didn't answer for {give_up / 60:.0f} minutes: {e}") from e
                log.warning("waiting for %s: %s; trying again", response, e)
                await asyncio.sleep(min(T.turn_poll_max, poll * 5))
                continue
            failing_since = None
            if data.get("status") in DONE:
                return data
            await asyncio.sleep(poll)

    async def send_input(self, response: str, text: str) -> bool:
        """A message into a running turn: the agent reads it before its next model call.
        False when the turn can't take it (over or ending: 409; Cursor: 501; the CLI refused it: 502
        input_failed): send it as a new turn. One accepted can still go unread: see `undelivered_input`."""
        try:
            await self._call("POST", f"/v1/responses/{response}/input", {"input": text})
            return True
        except TokeniaError as e:
            if e.status in (404, 409, 501, 502):
                return False
            raise

    async def cancel_turn(self, response: str) -> None:
        try:
            await self._call("POST", f"/v1/responses/{response}/cancel")
        except TokeniaError as e:
            if e.status not in (404, 409):
                raise


def output_text(response: dict) -> str:
    """The text of a finished response (OpenAI Responses shape)."""
    if response.get("output_text"):
        return response["output_text"]
    parts = []
    for item in response.get("output") or []:
        for content in item.get("content") or []:
            if content.get("type") in ("output_text", "text") and content.get("text"):
                parts.append(content["text"])
    return "\n\n".join(parts)
