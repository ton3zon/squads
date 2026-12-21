"""Squads core running: `squads run` (the service runs it). The other commands are in cli.py."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path

from . import tuning
from .config import Config
from .tuning import T

log = logging.getLogger("squads")



async def homeserver_up(url: str, stop: asyncio.Event) -> bool:
    """Wait until the homeserver answers, so a boot that starts Squads first doesn't crash it.
    False: told to stop meanwhile."""
    import aiohttp

    told = False
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=T.homeserver_timeout)) as http:
        while not stop.is_set():
            try:
                async with http.get(f"{url}/_matrix/client/versions") as resp:
                    if resp.status == 200:
                        if told:
                            log.info("the homeserver is up")
                        return True
            except (aiohttp.ClientError, TimeoutError):
                pass
            if not told:
                log.info("waiting for the homeserver at %s", url)
                told = True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), T.homeserver_check)
    return False


async def run(args: argparse.Namespace) -> int:
    from .accounts import Accounts
    from .attention import Attention
    from .commands import Commands
    from .documents import Documents
    from .gateways import Gateways, pin_primary
    from .liaison import Liaison
    from .matrix import Matrix
    from .page import Page
    from .registry import Registry
    from .router import Router
    from .service import Squads
    from .tokenia import TokeniaClient
    from .tools import SquadTools, build_app, serve_app

    if not Path(args.config).exists():
        print(f"No config at {args.config}: run `squads install --admin @you:squads.local` first, or set "
              "SQUADS_CONFIG (in ~/.config/squads/env) to where it is.", file=sys.stderr)
        return 2
    config = Config.load(Path(args.config))
    for warning in tuning.apply(config.tuning):  # Squads' numbers, from [tuning] (defaults for the rest)
        log.warning("%s", warning)
    registry = Registry(config.data_path / "registry.sqlite", admin=config.admin)
    matrix = Matrix(config, registry)
    # Each squad's bots run on one of the config's Tokenias: a client and tool servers for each
    gateways = Gateways(config, make=lambda spec: TokeniaClient(spec.url, spec.key, spec.name))
    pin_primary(config, registry)  # another Tokenia made primary: squads stay with their conversations
    router = Router(config, registry, matrix, gateways)
    primary = gateways.primary.client
    squads = Squads(config, registry, matrix, primary.agent_models, sessions=router, governor=router.governor)
    tools = SquadTools(config, registry, matrix, router)
    squads.on_member_left = tools.release_tasks
    squads.liaison = tools.liaison = Liaison(config, registry, matrix)  # links between squads
    commands = Commands(squads, quota=gateways.quota)
    matrix.on_control = lambda text, account: commands.handle(text, None, account)
    router.on_command = commands.handle  # `!bot add …` typed in a squad's room

    async def pin_page(room: str) -> None:
        if config.page_address:
            try:
                await matrix.pin_widget(room, config.page_address)
            except Exception as e:
                log.warning("couldn't pin the page in %s: %s", room, e)

    accounts = Accounts(config, registry, matrix, squads, router.governor, on_new_control_room=pin_page)
    documents = Documents(config, registry, matrix, router)  # shared documents
    if adopted := documents.adopt():  # before any bot runs: Squads' own copies of older documents
        log.info("kept Squads' own copy of %d document version(s)", adopted)
    router.documents = tools.documents = documents
    attention = Attention(config, registry, matrix, router, tools)  # Needs you
    router.on_change = tools.on_change = router.governor.on_change = documents.on_change = attention.poke
    page = Page(config, registry, squads, tools, router, quota=gateways.quota, accounts=accounts,
                attention=attention)
    matrix.on_room_message = router.on_message
    matrix.on_redaction = router.on_redaction

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        if not await homeserver_up(config.homeserver, stop):
            return 0
        await matrix.start()
        for gateway in gateways:  # each Tokenia's
            await gateway.client.agent_models()  # what each agent can do (agents.learn); a warning if it's down
            await gateway.toolbox.catalog()  # its tool servers, for the squad lists and the page
        await router.resume()
        attention.start()
        mcp = asyncio.create_task(serve_app(build_app(tools, config.listen_host), config.listen_host,
                                            config.mcp_port, stop), name="squads-mcp")  # /mcp and /crew
        mcp.add_done_callback(lambda t: stop.is_set() or log.error("the Squads MCP server stopped"))
        log.info("Squads MCP at %s", config.mcp_url)
        web = asyncio.create_task(serve_app(page.app(), config.listen_host, config.page_port, stop), name="squads-page")
        web.add_done_callback(lambda t: stop.is_set() or log.error("the Squads page stopped"))
        log.info("Squads page at http://%s:%s/squads/", config.listen_host, config.page_port)
        for account in registry.accounts():  # each control room has the page pinned
            if account.control_room and not account.suspended_at:
                await pin_page(account.control_room)

        async def direct_chats() -> None:  # squads that have 2 or more bots, and bots added since
            for squad in registry.squads():
                try:
                    opened = await squads.open_direct_chats(squad.name)
                except Exception:
                    log.exception("opening %s's direct chats", squad.name)
                    continue
                if opened:
                    log.info("opened direct chats in %s: %s", squad.name, ", ".join(opened))
                try:  # a squad on another Tokenia carries its mark in Element (or no longer does)
                    if warned := await squads.mark_rooms(squad.name):
                        log.warning("marking %s: %s", squad.name, " ".join(warned))
                except Exception:
                    log.exception("marking %s's names", squad.name)
        chats = asyncio.create_task(direct_chats(), name="direct-chats")
        tool_lists = [asyncio.create_task(g.toolbox.watch(stop), name=f"tool-servers:{g.name}")  # servers each adds
                      for g in gateways]
        await stop.wait()
        chats.cancel()
        for task in tool_lists:
            task.cancel()
        await attention.close()
        await router.close()  # first: open `ask` calls end, so the MCP server can stop
        for name, server in (("MCP server", mcp), ("page", web)):
            try:
                await asyncio.wait_for(server, T.shutdown_grace)
            except Exception:
                log.warning("the Squads %s didn't stop cleanly", name)
    finally:
        await router.close()
        await matrix.stop()
        await gateways.close()
        await accounts.close()
        registry.close()
    return 0
