"""Shared plans and model windows: two Tokenias signed in to the same plans keep one set of
limits and alerts; a window only one model is under (Claude's weekly one for Fable) holds only that
model's bots."""

import json
import time

import pytest

from squads_core.config import Config
from squads_core.gateways import Gateways
from squads_core.governor import quota_lines
from squads_core.limits import Limits, hold_notice, limit_name, model_window, same_model, split_plan
from squads_core.registry import Bot, Registry, Squad
from squads_core.router import Router

from fakes import ROOM, USER, FakeMatrix, FakeTokenia, QuotaClient, WorkTokenia, one_tokenia
from helpers import config_with, cut, say, settle

OPS = "!ops:squads.local"
MODELS = [{"id": "claude-max", "type": "agent", "vendor": "claude", "model": "fable"},
          {"id": "claude", "type": "agent", "vendor": "claude", "model": "opus"},
          {"id": "claude-flash", "type": "agent", "vendor": "claude", "model": "claude-haiku-4-5"},
          {"id": "codex", "type": "agent", "vendor": "codex", "model": "gpt-5"}]


def week(name, used, resets=None):
    return {"name": name, "used_pct": used, "budget_left_pct": 100 - used, "time_left_pct": 50,
            "resets_at": resets or time.time() + 86400, "window_seconds": 604800}




def test_plans_is_checked(tmp_path):
    main = {"url": "http://a", "primary": True}
    with pytest.raises(ValueError, match="`plans` names another Tokenia"):
        config_with(tmp_path, main=main, lab={"url": "http://b", "plans": "lab"})
    with pytest.raises(ValueError, match="`plans` names another Tokenia"):
        config_with(tmp_path, main=main, lab={"url": "http://b", "plans": "gone"})
    with pytest.raises(ValueError, match="name 'main' instead"):
        config_with(tmp_path, main=main, lab={"url": "http://b", "plans": "main"},
               beta={"url": "http://c", "plans": "lab"})
    c = config_with(tmp_path, main=main, lab={"url": "http://b", "plans": "main"})
    assert c.tokenia_spec("lab").plans == "main" and c.tokenia_spec("main").plans is None
    c.save(tmp_path / "core.toml")
    assert Config.load(tmp_path / "core.toml").tokenia_spec("lab").plans == "main"


async def test_shared_plans_are_one(tmp_path):
    c = config_with(tmp_path, main={"url": "http://a", "primary": True}, lab={"url": "http://b", "plans": "main"},
               work={"url": "http://c"})
    main, lab, work = (QuotaClient([{"vendor": "claude", "windows": [week("week", 30)]}]),
                         QuotaClient([{"vendor": "claude", "windows": [week("week", 30)]}]),
                         QuotaClient([{"vendor": "claude", "windows": [week("week", 5)]}]))
    gateways = Gateways(c, clients={"main": main, "lab": lab, "work": work})
    assert gateways.get("lab").plan("claude") == "claude" and gateways.get("lab").plans == "main"
    assert gateways.get("work").plan("claude") == "work/claude"
    found = await gateways.quota()  # main's plans once, for main and lab
    assert [(q["tokenia"], q["tokenias"]) for q in found] == [("main", ["main", "lab"]), ("work", ["work"])]
    assert quota_lines(found)[0].startswith("- claude on main and lab: week 70% left")
    only = await gateways.quota(["lab"])  # an account allowed lab only: from lab, named for it
    assert [(q["tokenia"], q["tokenias"]) for q in only] == [("main", ["lab"])]

    main.fails = True  # the plans' own Tokenia down: one that shares them answers
    assert [q.get("error") for q in await gateways.quota(["main", "lab"])] == [None]


def test_model_windows():
    assert split_plan("work/claude+fable") == ("work", "claude", "fable") and split_plan("claude") == ("", "claude", "")
    assert same_model("fable", "fable") and same_model("fable", "claude-fable-5-2")
    assert not same_model("fable", "opus") and not same_model("", "opus") and not same_model("fab", "fable")
    fable_out = [week("5h", 10), week("week", 40), week("week_fable", 100)]
    assert model_window(fable_out, "fable")["name"] == "week_fable"
    assert model_window(fable_out, "opus") is None  # another model's window: the whole plan, as before
    assert model_window([week("week", 100), week("week_fable", 100)], "fable") is None  # all models out
    assert model_window([week("week", 40)], "fable") is None  # nothing used up: as before
    assert limit_name("claude+fable", "weekly") == "Claude's weekly usage limit for Fable"
    assert limit_name("work/claude", "5h") == "Claude on work's 5-hour usage limit"
    assert "Claude bots on Fable wait, in every squad." in hold_notice("claude+fable", {"until": 0}, True)


def test_a_model_hold_stops_only_its_models():
    limits = Limits(Registry(":memory:"))
    limits.hit("claude+fable", "weekly", time.time() + 3600, models=["claude-max"])
    assert limits.active_for("claude", "claude-max")[0] == "claude+fable"
    assert limits.active_for("claude", "claude") is None and limits.active_for("work/claude", "claude-max") is None
    limits.hit("claude", "5h", time.time() + 60)  # the whole plan: everyone
    assert limits.active_for("claude", "claude")[0] == "claude"


class MaxTokenia(FakeTokenia):
    async def models(self):
        return MODELS


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path / "data"))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    reg.save_bot(Bot(squad="web", name="max", mxid="@sq_web_max:squads.local", agent="claude", model="claude-max"))
    reg.save_bot(Bot(squad="web", name="opus", mxid="@sq_web_opus:squads.local", agent="claude", model="claude"))
    tokenia, matrix = MaxTokenia(), FakeMatrix()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    return router, reg, matrix, tokenia


async def test_fables_week_holds_only_fable_bots(env):
    router, reg, matrix, tokenia = env
    tokenia.windows = [week("5h", 20), week("week", 40), week("week_fable", 100)]
    tokenia.results = [cut("usage_limited", vendor="claude", window="weekly")]
    say(router, "web", "max", "draw it")
    await settle(router)
    assert reg.get("limit:claude+fable") and reg.get("limit:claude") is None
    assert any("Claude's weekly usage limit for Fable is reached" in n and "Claude bots on Fable wait" in n
               for n in matrix.notices)
    say(router, "web", "opus", "and you?", "$o")  # Opus: its windows have room, it goes on
    say(router, "web", "max", "again", "$m")  # Fable waits
    await settle(router)
    assert [i[0] for i in tokenia.inputs][-1] == "sess-sq-opus@web" and len(tokenia.inputs) == 2
    assert "for Fable" in router.workers[("web", "max")].waiting


async def test_the_whole_plan_out_holds_everyone(env):
    router, reg, matrix, tokenia = env
    tokenia.windows = [week("5h", 100), week("week_fable", 100)]
    tokenia.results = [cut("usage_limited", vendor="claude", window="5h", resets_at=time.time() + 3600)]
    say(router, "web", "max", "draw it")
    await settle(router)
    assert reg.get("limit:claude") and reg.get("limit:claude+fable") is None


@pytest.fixture
def shared(tmp_path):
    """Squad web on main, squad ops on lab, signed in to main's plans."""
    config = Config.new(USER, data_dir=str(tmp_path / "data"),
                        tokenias={"main": {"url": "http://127.0.0.1:1", "primary": True},
                                  "lab": {"url": "http://127.0.0.1:2", "plans": "main"}})
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    reg.save_squad(Squad(name="ops", room_id=OPS, space_id="!s2:x", tokenia="lab"))
    for squad in ("web", "ops"):
        reg.save_bot(Bot(squad=squad, name="cap", mxid=f"@sq_{squad}_cap:squads.local", agent="claude",
                         model="claude"))
    main, lab, matrix = FakeTokenia(), WorkTokenia(), FakeMatrix()
    router = Router(config, reg, matrix, Gateways(config, clients={"main": main, "lab": lab}))
    router.ready.set()
    return router, reg, matrix, main, lab


async def test_a_limit_met_on_a_sharing_tokenia_holds_both(shared):
    router, reg, matrix, main, lab = shared
    lab.results = [cut("usage_limited", vendor="claude", window="5h", resets_at=time.time() + 3600)]
    say(router, "ops", "cap", "plan it")
    await settle(router)
    assert reg.get("limit:claude") and reg.get("limit:lab/claude") is None
    say(router, "web", "cap", "hi", "$w")  # main's squad: the same plan, waits too
    await settle(router)
    assert main.inputs == []
    assert "Claude's 5-hour usage limit" in router.workers[("web", "cap")].waiting


async def test_quota_alerts_for_shared_plans_come_once(shared):
    router, reg, matrix, main, lab = shared
    alerts = []

    async def alert(text, squad=None):
        alerts.append(text)
    router.governor.alert = alert
    for t in (main, lab):
        t.windows = [week("week_fable", 100)]
    await router.governor.check_quota("claude", now=True, tokenia="main")
    assert len(alerts) == 1 and "claude on main and lab" in alerts[0]
    assert "claude bots on Fable on main and lab will fail" in alerts[0] and "model=" in alerts[0]


class Lab(WorkTokenia):
    async def models(self):  # its own ids for the same models
        return [{"id": "fable-a", "type": "agent", "vendor": "claude", "model": "fable"},
                {"id": "claude", "type": "agent", "vendor": "claude", "model": "opus"}]


async def test_a_model_hold_covers_every_tokenia_on_the_plans(tmp_path):
    """Fable's week used up by lab's bot holds main's Fable bots too when lab shares main's plans,
    whatever each Tokenia calls the model."""
    config = Config.new(USER, data_dir=str(tmp_path / "data"),
                        tokenias={"main": {"url": "http://127.0.0.1:1", "primary": True},
                                  "lab": {"url": "http://127.0.0.1:2", "plans": "main"}})
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    reg.save_squad(Squad(name="ops", room_id=OPS, space_id="!s2:x", tokenia="lab"))
    reg.save_bot(Bot(squad="web", name="max", mxid="@sq_web_max:squads.local", agent="claude", model="claude-max"))
    reg.save_bot(Bot(squad="ops", name="max", mxid="@sq_ops_max:squads.local", agent="claude", model="fable-a"))
    main, lab, matrix = MaxTokenia(), Lab(), FakeMatrix()
    router = Router(config, reg, matrix, Gateways(config, clients={"main": main, "lab": lab}))
    router.ready.set()
    for t in (main, lab):
        t.windows = [week("5h", 20), week("week", 40), week("week_fable", 100)]
    lab.results = [cut("usage_limited", vendor="claude", window="weekly")]
    say(router, "ops", "max", "draw it")
    await settle(router)
    assert json.loads(reg.get("limit:claude+fable"))["models"] == ["claude-max", "fable-a"]
    say(router, "web", "max", "draw too", "$w")
    await settle(router)
    assert main.inputs == [] and "for Fable" in router.workers[("web", "max")].waiting
