"""Needs you: the list of what waits on the user, its pinned message, and the quiet-turn watchdog."""

import asyncio
import json
import time

import pytest

from squads_core.attention import Attention
from squads_core.config import Config
from squads_core.errors import UserError
from squads_core.polls import Waiting
from squads_core.progress import Progress
from squads_core.registry import Account, Bot, Registry, Squad, Turn, now
from squads_core.router import Router
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import ROOM, USER, FakeMatrix, FakeTokenia, one_tokenia
from helpers import msg, settle

OTHER = "@ann:squads.local"


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_account(Account(mxid=USER, control_room=FakeMatrix.control_room, created_at=now()))
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x", owner=USER))
    reg.save_squad(Squad(name="ops", room_id="!ops:x", space_id="!s2:x", owner=OTHER, paused="her limits"))
    for name, extra in (("cap", {"captain": True}), ("dev", {}), ("qa", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent="codex", model="codex",
                         **extra))
    matrix, tokenia = FakeMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    attention = Attention(config, reg, matrix, router, tools)
    return attention, router, reg, matrix, tools


def poll(reg, event, kind="choose", question="Which database?", bot="dev"):
    reg.set(f"poll:{event}", json.dumps({"project": "web", "bot": bot, "room": ROOM, "thread": None,
                                         "question": question, "answers": {"a1": "yes", "a2": "no"},
                                         "kind": kind, "multi": False, "asked": time.time()}))


def age(reg, task_id, hours):
    reg.db.execute("update tasks set updated_at = ? where id = ?",
                   (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - hours * 3600)), task_id))


async def test_what_waits_on_the_user(env):
    attention, router, reg, matrix, tools = env
    poll(reg, "$q1")  # a question still open
    poll(reg, "$a1", kind="approval", question="Allow: rm -rf build?")  # its turn is gone (a restart): not listed
    poll(reg, "$a2", kind="approval", question="Allow: npm install?", bot="qa")
    router.polls.waiting["$a2"] = Waiting("web", "qa", ROOM, None, "Allow: npm install?", {}, "approval")
    blocked = reg.add_task("web", "Build the API", "cap", "dev")  # the captain's, but the user may unblock it
    blocked.state, blocked.note = "blocked", "needs the staging DB password"
    reg.update_task(blocked)
    theirs = reg.add_task("web", "Tidy the CSS", "cap", "qa")  # the captain's: it reviews it, not the user
    theirs.state = "review"
    reg.update_task(theirs)
    idle = reg.add_task("web", "Write the docs", "maya", "qa")
    age(reg, idle.id, 3)
    fresh = reg.add_task("web", "Fix the login", "maya", "dev")  # assigned a minute ago: not idle yet
    await tools.request_member(reg.bot("web", "cap"), "designer", "Nobody here does UI.")
    router.in_terminal.add(("web", "dev"))

    assert "idle" not in [i.kind for i in attention.items(USER)]  # Squads nudges it first
    await attention.nudge_stalled({"web": reg.squad("web")}, "maya")
    await settle(router)
    assert f"⏰ Squads reminded qa about task #{idle.id}." in matrix.notices
    items = attention.items(USER)
    kinds = [i.kind for i in items]
    assert kinds == ["approval", "question", "blocked", "request", "idle", "terminal"]
    assert "even after a nudge from Squads" in items[4].text
    assert "npm install" in items[0].text and items[1].actions == ("dismiss",) and items[1].event == "$q1"
    assert items[2].text == (f"⛔ **dev** is blocked on task #{blocked.id} in **web** (Build the API): needs the "
                             "staging DB password") and items[2].event == blocked.thread and items[2].bot == "dev"
    assert "designer" in items[3].text and f"#{idle.id}" in items[4].text and items[4].actions == ("nudge",)
    assert all(f"#{t.id}" not in " ".join(i.text for i in items) for t in (theirs, fresh))
    assert attention.items(OTHER)[0].kind == "paused"  # each account sees only its own squads
    assert all(i.squad == "web" for i in items)

    later = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 1))
    reg.save_bot(Bot(squad="web", name="ux", mxid="@sq_web_ux:squads.local", agent="claude", model="claude",
                     created_at=later))
    assert "request" not in [i.kind for i in attention.items(USER)]  # a bot joined: the request is answered
    assert not reg.keys("request:")


async def test_the_pinned_list_changes_only_with_what_it_shows(env):
    attention, router, reg, matrix, tools = env
    await attention.patrol()
    assert matrix.alerts == ["📌 **Needs you** · nothing right now."] and matrix.pinned == ["$notice1"]
    await attention.patrol()
    assert matrix.edits == []  # nothing new: no edit
    poll(reg, "$q1")
    await attention.patrol()
    (event, text), = matrix.edits
    assert event == "$notice1" and "Which database?" in text
    assert f"[open](https://matrix.to/#/{ROOM}/$q1?via=squads.local)" in text
    assert len(matrix.alerts) == 1  # edited, never posted again: it doesn't notify


async def test_a_quiet_turn_is_listed_then_told_once_and_can_be_stopped(env, monkeypatch):
    """Quiet for T.stall, it's worth a look; still quiet at T.stall_tell, the user hears once."""
    attention, router, reg, matrix, tools = env
    monkeypatch.setattr(T, "stall_tell", 3600)
    reg.add_turn(Turn(response="resp9", squad="web", bot="dev", room_id=ROOM, started_at=now()))
    progress = Progress(started=time.time() - 1200)
    progress.following = True
    progress.feed({"type": "response.output_item.added",
                   "item": {"type": "agent_activity", "id": "c1", "kind": "command", "summary": "npm run dev"}})
    progress.active = time.time() - 1000  # its last step began 16 minutes ago
    router._progress["resp9"] = (progress, asyncio.get_running_loop().create_future())

    await attention.patrol()
    assert not [a for a in matrix.alerts if a.startswith("@maya")]  # 16 minutes: listed, no mention
    (item,) = attention.items(USER)
    assert item.kind == "quiet" and "**Worth a look**" in matrix.alerts[0]  # the pinned list
    monkeypatch.setattr(T, "stall_tell", 900)
    await attention.patrol()
    told = [a for a in matrix.alerts if a.startswith("@maya")]
    assert len(told) == 1 and "**dev** in **web** has shown no activity for 16 min · ▸ `npm run dev`" in told[0]
    assert "`bot stop web dev`" in told[0]
    await attention.patrol()
    assert len([a for a in matrix.alerts if a.startswith("@maya")]) == 1  # once

    progress.following = False  # nobody reads its stream (Tokenia lost it): no guessing
    assert not attention.items(USER)
    progress.following = True
    assert await attention.act(USER, "quiet:resp9", "stop") == "Stopped dev."
    assert router.gateways.primary.client.cancelled == ["resp9"] and not reg.running_turns()


async def test_only_what_needs_the_user_is_counted_the_rest_is_worth_a_look(env):
    attention, router, reg, matrix, tools = env
    router.in_terminal.add(("web", "dev"))
    await attention.patrol()
    text = matrix.alerts[0]
    assert text.startswith("📌 **Needs you** · nothing right now.") and "**Worth a look**" in text
    assert "🖥 **dev** in **web** is open in your terminal" in text
    poll(reg, "$q1")
    await attention.patrol()
    (_, text), = matrix.edits
    assert text.index("Which database?") < text.index("**Worth a look**") < text.index("🖥 **dev**")
    assert [i.kind for i in attention.items(USER)] == ["question", "terminal"]


async def test_the_page_actions(env):
    attention, router, reg, matrix, tools = env
    poll(reg, "$q1")
    task = reg.add_task("web", "Write the docs", "maya", "qa")
    age(reg, task.id, 3)
    reg.set(f"nudged:{task.id}", reg.task(task.id).updated_at)  # Squads nudged it already
    squad = reg.squad("web")
    squad.paused = "8 bot messages in a row"
    reg.save_squad(squad)

    with pytest.raises(UserError):  # only what's in this account's list
        await attention.act(USER, "paused:ops", "resume")
    with pytest.raises(UserError):
        await attention.act(USER, f"idle:{task.id}", "stop")
    assert "Closed" in await attention.act(USER, "question:$q1", "dismiss")
    assert not reg.keys("poll:")
    assert await attention.act(USER, "paused:web", "resume") == "Resumed web."
    assert not reg.squad("web").paused
    assert await attention.act(USER, f"idle:{task.id}", "nudge") == f"Asked qa about task #{task.id}."
    assert f"maya asked qa about task #{task.id}." in matrix.notices
    assert attention.items(USER) == [] or all(i.kind != "question" for i in attention.items(USER))


async def test_changes_are_looked_at_soon(env, monkeypatch):
    attention, router, reg, matrix, tools = env
    monkeypatch.setattr(T, "needs_settle", 0)
    monkeypatch.setattr(T, "needs_patrol", 60)
    router.on_change = tools.on_change = router.governor.on_change = attention.poke
    attention.start()
    try:
        await asyncio.sleep(0.05)
        squad = reg.squad("web")
        assert matrix.alerts == ["📌 **Needs you** · nothing right now."]  # looked at once at start
        await router.governor.pause(squad, "too many turns")
        for _ in range(50):
            if any("**web** is paused: too many turns" in t for _, t in matrix.edits):
                break
            await asyncio.sleep(0.02)
        assert any("**web** is paused: too many turns" in t for _, t in matrix.edits)  # the pinned list, edited
    finally:
        await attention.close()


async def test_a_review_waiting_on_a_bot_is_nudged_once_then_shown(env):
    """A task in review waits on the bot that gave it out; nothing moving it, Squads nudges that bot
    once, and only then is it on Needs you. Moving the task forgets the nudge."""
    attention, router, reg, matrix, tools = env
    task = reg.add_task("web", "Tidy the CSS", "cap", "qa")
    task.state = "review"
    reg.update_task(task)
    age(reg, task.id, 3)
    squads = {"web": reg.squad("web")}
    await attention.nudge_stalled(squads, "maya")
    await settle(router)
    assert matrix.notices.count(f"⏰ Squads reminded cap about task #{task.id}.") == 1
    sent = [text for session, _, text, _ in router.gateways.primary.client.inputs if session == "sess-sq-cap@web"][-1]
    assert f"@cap task #{task.id} (Tidy the CSS) has waited for your review since" in sent
    await attention.nudge_stalled(squads, "maya")  # once
    await settle(router)
    assert matrix.notices.count(f"⏰ Squads reminded cap about task #{task.id}.") == 1
    item = next(i for i in attention.items(USER) if i.kind == "idle")
    assert item.bot == "cap" and "has waited for **cap**'s review" in item.text
    assert await attention.act(USER, f"idle:{task.id}", "nudge") == f"Asked cap about task #{task.id}."
    task = reg.task(task.id)
    task.state = "done"
    reg.update_task(task)
    await attention.nudge_stalled(squads, "maya")
    assert not reg.keys("nudged:")


async def test_bots_gone_on_without_the_user_are_on_needs_you(env):
    attention, router, reg, matrix, tools = env
    web = reg.squad("web")
    web.limits = {"chain": 1}
    reg.save_squad(web)
    cap = reg.bot("web", "cap")
    assert "not delivered yet" not in await tools.post(cap, "@dev one", replies=1)
    await router.on_message(msg("@dev [1] one", sender=cap.mxid, event_id="$b1"))
    said = await tools.post(cap, "@dev two", replies=1)  # the sender is told that it waits
    assert "not delivered yet" in said and "Don't send it again" in said
    assert "not delivered yet" in await tools.task(cap, "Build it", owner="dev")
    assert "not delivered yet" not in await tools.post(cap, "news for the room")
    await router.on_message(msg("@dev [1] two", sender=cap.mxid, event_id="$b2"))
    await settle(router)
    item, = [i for i in attention.items(USER) if i.kind == "held"]
    assert "1 message waits" in item.text and item.actions == ("go_on",) and item.event
    assert "go on" in await attention.act(USER, item.key, "go_on")
    await settle(router)
    assert not [i for i in attention.items(USER) if i.kind == "held"]
    assert "two" in "".join(i[2] for i in router.gateways.primary.client.inputs)
