"""Per-bot tools: Tokenia's tool servers a bot gets, as set with `tools=`."""

import asyncio

import pytest

from squads_core import toolbox
from squads_core.config import Config
from squads_core.errors import UserError
from squads_core.registry import Bot, Registry, Squad
from squads_core.service import Squads
from squads_core.toolbox import Catalog, Toolbox

from fakes import FakeSessions, ServiceMatrix

ADMIN = "@maya:squads.local"
TOOLS = {"data": [{"name": "search", "builtin": True, "description": "Web search (SearXNG).\nMore.",
                   "tools": [{"name": "web_search"}]},
                  {"name": "image", "builtin": True, "description": "Make and edit images.", "tools": []},
                  {"name": "email-tokenia", "builtin": False, "url": "http://127.0.0.1:9940/mcp", "exclusive": True},
                  {"name": "squads", "builtin": False}],  # never one of these: Squads' own name
         "defaults": {"claude": ["image"], "opencode-free": ["search", "image"]}}


def test_parsing_and_the_catalog():
    assert toolbox.parse("") is None and toolbox.parse("default") is None
    assert toolbox.parse("none") == []
    assert toolbox.parse("search, image search") == ["search", "image"]
    catalog = Catalog.of(TOOLS)
    assert set(catalog.servers) == {"search", "image", "email-tokenia"}
    assert catalog.offered() == ["search", "image", "email-tokenia"]  # any account's bots: custom ones too
    assert catalog.exclusive("email-tokenia") and not catalog.exclusive("search") and not catalog.exclusive("x")
    assert catalog.default_for("claude") == ["image"] and catalog.default_for("codex") == []
    assert catalog.summary("search") == "Web search (SearXNG)."
    assert toolbox.shown(None, "claude", catalog) == ["image"] and toolbox.shown([], "claude", catalog) == []
    assert toolbox.shown(None, "claude", None) is None
    # names something else put on the session: not in what Squads gave it, or with no record its defaults
    assert toolbox.others(["image", "telegram-x"], None, ["image"]) == ["telegram-x"]
    assert toolbox.others(["search", "telegram-x"], ["search"], ["image"]) == ["telegram-x"]
    assert toolbox.others(None, ["search"], []) == []


async def test_the_list_is_asked_for_once_in_a_while():
    calls = []

    async def fetch():
        calls.append(1)
        return TOOLS if len(calls) == 1 else None
    box = Toolbox(fetch)
    assert box.cached() is None
    assert set((await box.catalog()).servers) == {"search", "image", "email-tokenia"}
    assert await box.catalog() is box.cached() and len(calls) == 1  # kept, not asked again
    box._at = None  # stale: asked again; a failed answer keeps the last list
    assert (await box.catalog()) is not None and len(calls) == 2


def toolbox_sessions(config):
    """Sessions whose primary Tokenia offers TOOLS."""
    async def fetch():
        return TOOLS
    sessions = FakeSessions(config)
    sessions.gateways.primary.toolbox = Toolbox(fetch)
    return sessions


def squads_with(owner=None):
    config = Config.new(ADMIN, data_dir="/nonexistent")
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id="!r:x", owner=owner))
    reg.save_bot(Bot(squad="web", name="dev", mxid="@sq_web_dev:x", agent="claude", model="claude"))
    reg.save_bot(Bot(squad="web", name="ed", mxid="@sq_web_ed:x", agent="cursor", model="cursor"))

    async def models():
        return {"claude": ["claude"], "cursor": ["cursor"]}
    return Squads(config, reg, ServiceMatrix(), models, sessions=toolbox_sessions(config)), reg


async def test_setting_a_bots_tools():
    squads, reg = squads_with()
    await squads.set_bot("web", "dev", {"tools": "search,email-tokenia"})
    assert reg.bot("web", "dev").tools == ["search", "email-tokenia"]  # the admin's bot: its own servers too
    await squads.set_bot("web", "dev", {"tools": "none"})
    assert reg.bot("web", "dev").tools == []
    await squads.set_bot("web", "dev", {"tools": "default"})
    assert reg.bot("web", "dev").tools is None
    for value, says in (("maps", "no tool server `maps`"), ("squads", "Squads' own servers"),):
        with pytest.raises(UserError, match=says):
            await squads.set_bot("web", "dev", {"tools": value})
    with pytest.raises(UserError, match="Cursor can't use tool servers"):
        await squads.set_bot("web", "ed", {"tools": "search"})
    await squads.set_bot("web", "ed", {"tools": "default"})  # nothing to give: fine


async def test_an_exclusive_server_is_one_bots_at_a_time():
    """Any account's bots may have custom servers. One that is one identity (exclusive: a mailbox, a
    Telegram account) is for one bot at a time on its Tokenia: the others see who has it, and get it
    once that bot no longer has it. A copy leaves it with the original."""
    squads, reg = squads_with(owner="@ann:squads.local")
    await squads.set_bot("web", "dev", {"tools": "search,email-tokenia"})  # another account: fine
    assert reg.bot("web", "dev").tools == ["search", "email-tokenia"]
    reg.save_bot(Bot(squad="web", name="qa", mxid="@sq_web_qa:x", agent="claude", model="claude"))
    with pytest.raises(UserError, match="`email-tokenia` is one identity.*@dev in web has it"):
        await squads.set_bot("web", "qa", {"tools": "email-tokenia"})
    await squads.set_bot("web", "dev", {"tools": "search,email-tokenia,image"})  # its own: kept
    reg.save_squad(Squad(name="ops", room_id="!o:x"))  # the admin's squad: not told whose
    reg.save_bot(Bot(squad="ops", name="cap", mxid="@sq_ops_cap:x", agent="claude", model="claude"))
    with pytest.raises(UserError, match="a bot of another account has it"):
        await squads.set_bot("ops", "cap", {"tools": "email-tokenia"})
    await squads.set_bot("web", "dev", {"tools": "default"})  # dev lets it go
    await squads.set_bot("ops", "cap", {"tools": "email-tokenia"})
    assert reg.bot("ops", "cap").tools == ["email-tokenia"]
    reg.delete_bot("ops", "cap")  # removed: free again
    await squads.set_bot("web", "qa", {"tools": "email-tokenia"})


async def test_the_list_follows_servers_tokenia_adds(caplog, monkeypatch):

    from squads_core.tuning import T
    caplog.set_level("INFO", "squads.toolbox")
    answers = [TOOLS, {**TOOLS, "data": TOOLS["data"] + [{"name": "video", "builtin": True}]}]

    async def fetch():
        return answers[0] if len(answers) == 1 else answers.pop(0)
    box = Toolbox(fetch)
    await box.refresh()
    monkeypatch.setattr(T, "toolbox_fresh", 0.01)
    stop = asyncio.Event()
    watching = asyncio.create_task(box.watch(stop))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if "video" in box.cached().servers:
            break
    stop.set()
    await watching
    assert "video" in box.cached().servers  # without anyone asking: cached() follows Tokenia
    assert "added video" in caplog.text


# Tokenia not answering, the list is
# kept with a warning, whoever's bot it is

async def test_unchecked_tools_are_kept_with_a_warning():
    for owner in ("@ann:squads.local", None):
        squads, reg = squads_with(owner=owner)
        squads.gateways.primary.toolbox = Toolbox(None)  # Tokenia doesn't answer: no catalog
        _, warnings = await squads.set_bot("web", "dev", {"tools": "email-tokenia"})
        assert reg.bot("web", "dev").tools == ["email-tokenia"] and "weren't checked" in warnings[0]


async def test_the_first_list_is_asked_for_even_just_after_a_boot(monkeypatch):
    """time.monotonic() counts from about the boot: a machine up for less than toolbox_fresh still asks."""
    import time as time_module

    from squads_core.toolbox import Toolbox
    monkeypatch.setattr(time_module, "monotonic", lambda: 5.0)

    async def fetch():
        return {"data": [{"name": "search"}], "defaults": {}}
    assert "search" in (await Toolbox(fetch).catalog()).servers
