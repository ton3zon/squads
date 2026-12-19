"""Conversations between bots: recorded, with a message budget the last message must settle."""

import asyncio
import json

import pytest
from mautrix.types import MessageEvent

from squads_core import conversations as talk
from squads_core.attention import Attention
from squads_core.config import Config
from squads_core.errors import ToolError, UserError
from squads_core.keys import QUEUES
from squads_core.messages import Incoming
from squads_core.registry import Bot, Registry, Squad, Turn
from squads_core.router import Router
from squads_core.tools import SquadTools
from squads_core.tuning import T

from fakes import ROOM, USER, FakeTokenia, TagMatrix, one_tokenia
from helpers import briefly, echo, held_turns, msg, settle, turns_of, wait_for

CAP, DEV, QA = "@sq_cap:squads.local", "@sq_dev:squads.local", "@sq_qa:squads.local"


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    for name, extra in (("cap", {"captain": True}), ("dev", {}), ("qa", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent="claude", model="claude",
                         **extra))
    matrix, tokenia = TagMatrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    return router, reg, matrix, tokenia, tools


async def test_a_conversation_runs_to_its_budget_and_closes(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@dev [2] can you build the login page?", sender=CAP, event_id="$o"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.opener, c.budget, c.used, c.state, c.topic) == ("cap", 2, 0, "open", "can you build the login page?")
    assert 'conversation 💬 #1 "can you build the login page?", opened by cap, between you and cap: 0 of 2 messages used. Your answer here would be message 1 of 2; 1 is left after it' \
        in turns_of(tokenia, "dev")[-1]

    await router.on_message(msg("@cap built it. Sessions or tokens?", sender=DEV, thread="$o", event_id="$m1"))
    await settle(router)
    assert reg.conversation_in("$o").used == 1 and ("$m1", "1/2") in matrix.tags
    assert turns_of(tokenia, "cap")[-1].endswith("Without one, it closes as it is, with your answer as its summary.]")
    assert "the last. Start it (after any @names) with your choice: ✅" in turns_of(tokenia, "cap")[-1]

    # The last message chooses nothing: it closes as it is, and the opener (who wrote it) wakes nobody.
    await router.on_message(msg("@dev sessions, thanks", sender=CAP, thread="$o", event_id="$m2"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary, c.used, c.counts) == ("closed", "squads", "sessions, thanks", 2,
                                                             {"cap": 1, "dev": 1})
    assert len(turns_of(tokenia, "dev")) == 1
    # Mentions in a closed thread wake nobody: asking again takes a new conversation in the room.
    await router.on_message(msg("@dev one more thing", sender=CAP, thread="$o", event_id="$m3"))
    await settle(router)
    assert len(turns_of(tokenia, "dev")) == 1 and len(reg.conversations("web")) == 1
    assert not matrix.alerts  # a normal close tells the user nothing


async def test_closing_wakes_the_opener_once_with_the_summary(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@dev [1] which file handles login?", sender=CAP, event_id="$o"))
    await settle(router)
    assert "the last. Start it (after any @names) with your choice: ✅" in turns_of(tokenia, "dev")[-1]
    # No @cap: closing still tells the opener, so it can go on.
    await router.on_message(msg("✅ app/auth.py, `login()`", sender=DEV, thread="$o", event_id="$a"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary) == ("closed", "dev", "app/auth.py, `login()`")
    text = turns_of(tokenia, "cap")[-1]
    assert "is closed (by dev). Nothing you post in this thread wakes anyone now" in text
    assert "dev (message 1 of 1 in 💬 #1, closing it): ✅ app/auth.py" in text


async def test_extending_once_per_bot(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@qa [1] please review the form", sender=DEV, event_id="$o"))
    await router.on_message(msg("@dev ➕3 the tests decide it\n\nWhere are they?", sender=QA, thread="$o",
                                event_id="$q1"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.budget, c.extended) == ("open", 4, [{"bot": "qa", "why": "the tests decide it"}])
    assert "Where are they?" in turns_of(tokenia, "dev")[-1]
    for i, sender in enumerate((DEV, QA)):
        await router.on_message(msg(f"@{'qa' if sender == DEV else 'dev'} more {i}", sender=sender, thread="$o",
                                    event_id=f"$x{i}"))
    await settle(router)
    assert reg.conversation_in("$o").used == 3
    assert "➕ to extend it" in turns_of(tokenia, "dev")[-1].splitlines()[-1]  # dev's extension is unused
    used = talk.last_choice(reg.conversation_in("$o"), "qa", "maya")  # qa's is used: sign off or unresolved
    assert "➕" not in used and "✅ to sign off" in used and "🙋 if it's unresolved" in used
    assert "You've used your extension here, so it's one of these two." in used
    # qa's own extension is used: its last message closes the conversation.
    await router.on_message(msg("@dev ➕3 still more", sender=QA, thread="$o", event_id="$q2"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.budget) == ("closed", "squads", 4)


async def test_a_conversation_with_no_conclusion_asks_the_user(env):
    router, reg, matrix, tokenia, tools = env
    attention = Attention(router.config, reg, matrix, router, tools)
    await router.on_message(msg("@qa [2] is the form done?", sender=DEV, event_id="$o"))
    await router.on_message(msg("@maya 🙋 dev and I disagree on whether email is required", sender=QA,
                                thread="$o", event_id="$q"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary) == ("held", "qa", "dev and I disagree on whether email is required")
    assert "needs you in conversation 💬 #1" in matrix.alerts[-1]
    item = attention.items(USER)[0]
    assert item.kind == "talk" and item.actions == ("reset", "more", "close") and item.event == "$o"
    dev_turns = len(turns_of(tokenia, "dev"))
    await router.on_message(msg("@dev what do you think?", sender=QA, thread="$o", event_id="$q2"))
    await settle(router)
    assert len(turns_of(tokenia, "dev")) == dev_turns  # held: nothing wakes anyone

    # The page's Give 3 more: the bot that asked goes on.
    assert "qa goes on" in await attention.act(USER, "talk:1", "more")
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.used, c.budget) == ("open", 1, 4)
    assert "I gave this conversation 3 more messages" in turns_of(tokenia, "qa")[-1]
    assert not attention.items(USER)


async def test_the_users_message_reopens_a_conversation(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@dev [1] which port?", sender=CAP, event_id="$o"))
    await router.on_message(msg("@cap ✅ 8080", sender=DEV, thread="$o", event_id="$a"))
    await settle(router)
    assert reg.conversation_in("$o").state == "closed"
    await router.on_message(msg("why not 443?", thread="$o", event_id="$u"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.used, c.budget) == ("open", 0, T.talk_default) and ("$u", "0/3") in matrix.tags
    assert "maya: why not 443?" in turns_of(tokenia, "dev")[-1]  # the thread's bots hear it, as before


async def test_budgets_within_the_rules(env):
    router, reg, matrix, _, _ = env
    await router.on_message(msg("@qa [9] look", sender=DEV, event_id="$a"))
    await router.on_message(msg("@qa [9: a long review] look", sender=DEV, event_id="$b"))
    await router.on_message(msg("@qa [12: the whole release] look", sender=CAP, event_id="$c"))
    await router.on_message(msg("@qa look", sender=DEV, event_id="$d"))
    await settle(router)
    budgets = {c.thread: (c.budget, c.reason) for c in reg.conversations("web")}
    assert budgets == {"$a": (3, None), "$b": (6, "a long review"), "$c": (10, "the whole release"),
                       "$d": (3, None)}
    assert any("more than 3 needs a reason" in n for n in matrix.notices)


async def test_a_task_thread_is_one_conversation(env):
    """The brief opens it; state changes never count; a message naming nobody goes to the others in it;
    after a close, asking there again takes a new budget and opens the same conversation for another round."""
    router, reg, matrix, tokenia, tools = env
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    out = await tools.task(cap, "Login page", brief="build it", owner="dev")
    thread = reg.tasks("web")[0].thread
    assert matrix.sent[-1][2]["body"] == "@dev [3] build it" and "3 messages" in out
    await router.on_message(echo(matrix, event_id="$brief"))
    await settle(router)
    c = reg.conversation_in(thread)
    assert (c.task, c.budget, c.used, c.opener) == (1, 3, 0, "cap") and ("$brief", "0/3") in matrix.tags
    assert len(turns_of(tokenia, "dev")) == 1
    await tools.task_update(dev, 1, "working")  # a status line: never counted
    await router.on_message(echo(matrix, event_id="$working"))
    await router.on_message(msg("sessions or tokens?", sender=DEV, thread=thread, event_id="$q"))  # names nobody
    await settle(router)
    assert reg.conversation_in(thread).used == 1 and "dev (message 1 of 3 in 💬 #1; 2 left): sessions or tokens?" in turns_of(tokenia, "cap")[-1]
    await router.on_message(msg("✅ sessions", sender=CAP, thread=thread, event_id="$a"))
    await settle(router)
    c = reg.conversation_in(thread)
    assert (c.state, c.by, c.summary) == ("closed", "cap", "sessions")
    assert "💬 Conversation #1 closed by cap after 2 of 3 messages." in matrix.notices
    # closed: a state change still wakes whom it names; an @ without a budget wakes nobody, and says so
    asked = len(turns_of(tokenia, "cap"))
    await tools.task_update(dev, 1, "review", note="done")
    await router.on_message(echo(matrix, event_id="$review"))
    await settle(router)
    assert len(turns_of(tokenia, "cap")) == asked + 1 and reg.conversation_in(thread).state == "closed"
    before = len(turns_of(tokenia, "dev"))
    await router.on_message(msg("@dev please fix the typo", sender=CAP, thread=thread, event_id="$x"))
    await settle(router)
    assert len(turns_of(tokenia, "dev")) == before and "is closed, so this woke nobody" in matrix.notices[-1]
    with pytest.raises(ToolError, match="set `replies`"):
        await tools.post(cap, "@dev please fix the typo", thread=thread)
    await tools.post(cap, "@dev please fix the typo", thread=thread, replies=1)
    await router.on_message(echo(matrix, event_id="$again"))
    await settle(router)
    c = reg.conversation_in(thread)
    assert (c.id, c.state, c.budget, c.used) == (1, "open", 1, 0) and len(reg.conversations("web")) == 1
    assert len(turns_of(tokenia, "dev")) == before + 1


async def test_answers_to_the_user_dont_count(env):
    """The user asking in a conversation's thread: the bot's answer there is theirs, not a bot's."""
    router, reg, matrix, tokenia, tools = env
    await router.on_message(msg("@dev [2] can you build it?", sender=CAP, event_id="$o"))
    await settle(router)
    await router.on_message(echo(matrix, event_id="$ans"))  # dev's answer (to cap): counted, wakes cap
    await settle(router)
    assert reg.conversation_in("$o").used == 1
    asked = len(turns_of(tokenia, "cap"))
    await router.on_message(msg("@dev how's it going?", thread="$o", event_id="$u"))
    await settle(router)
    answer = matrix.sent[-1][2]
    assert answer[talk.FOR_USER] is True and "This turn answers the user" in turns_of(tokenia, "dev")[-1]
    await router.on_message(echo(matrix, event_id="$for_user"))
    await settle(router)
    assert reg.conversation_in("$o").used == 1 and len(turns_of(tokenia, "cap")) == asked  # not counted, no bot woken


async def test_post_adds_the_markers_and_refuses_a_missing_choice(env):
    router, reg, matrix, tokenia, tools = env
    dev, qa = reg.bot("web", "dev"), reg.bot("web", "qa")
    with pytest.raises(ToolError, match="set `replies`"):
        await tools.post(dev, "@qa please look")
    with pytest.raises(ToolError, match="needs a `reason`"):
        await tools.post(dev, "@qa please look", replies=5)
    with pytest.raises(ToolError, match="1 to 6"):
        await tools.post(dev, "@qa please look", replies=7, reason="big")
    await tools.post(dev, "@qa please look", replies=1)
    assert matrix.sent[-1][2]["body"] == "@qa [1] please look"
    assert (await tools.post(dev, "just a note for the room")).endswith("no bot is asked: news for the room.")

    await router.on_message(msg("@qa [1] please look", sender=DEV, event_id="$o"))
    with pytest.raises(ToolError, match="last message of conversation 💬 #1"):
        await tools.post(qa, "@dev looks fine", thread="$o")
    with pytest.raises(ToolError, match="say what one more exchange|Say what one more exchange"):
        await tools.post(qa, "@dev looks fine", thread="$o", end="extend")
    out = await tools.post(qa, "@dev looks fine, but check the labels", thread="$o", end="close")
    assert matrix.sent[-1][2]["body"] == "@dev ✅ looks fine, but check the labels" and "closes" in out
    await tools.post(qa, "@dev I need more", thread="$o", end="extend", reason="labels")
    assert matrix.sent[-1][2]["body"] == "@dev ➕3 labels\n\nI need more"
    await tools.post(qa, "@maya which is it?", thread="$o", end="ask_user")
    assert matrix.sent[-1][2]["body"] == "@maya 🙋 which is it?"

    await router.on_message(msg("@dev ✅ fine", sender=QA, thread="$o", event_id="$c"))
    with pytest.raises(ToolError, match="is closed. To ask here again, set `replies`"):
        await tools.post(qa, "@dev also", thread="$o")
    with pytest.raises(ToolError, match="no open conversation here to end"):
        await tools.post(qa, "@dev also", thread="$o", end="close")
    assert "opens conversation 💬 #1 again: up to 1 message may follow" in await tools.post(qa, "@dev also", thread="$o",
                                                                                     replies=1)


async def test_the_user_closes_or_resets_a_held_conversation(env):
    router, reg, matrix, tokenia, tools = env
    await router.on_message(msg("@qa [2] ready?", sender=DEV, event_id="$o"))
    await router.on_message(msg("🙋 the spec is missing", sender=QA, thread="$o", event_id="$q"))
    await settle(router)
    assert "fresh budget of 3" in await router.user_conversation(USER, 1, "reset")
    c = reg.conversation_in("$o")
    assert (c.state, c.used, c.budget) == ("open", 0, 3)
    await router.on_message(msg("🙋 still missing", sender=QA, thread="$o", event_id="$q2"))
    assert "Closed" in await router.user_conversation(USER, 1, "close")
    c = reg.conversation_in("$o")
    assert c.state == "closed" and c.by == "maya" and "still missing" in c.summary
    with pytest.raises(UserError):
        await router.user_conversation(USER, 1, "reset")


async def test_messages_handled_at_once_are_all_counted(env):
    """Matrix events are handled concurrently: a slow tag must not lose a count."""
    router, reg, matrix, tokenia, _ = env

    async def slow_react(room_id, event_id, key):
        await asyncio.sleep(0.01)
        matrix.tags.append((event_id, key))
    matrix.react = slow_react
    await router.on_message(msg("@dev @qa [3] both of you: ready?", sender=CAP, event_id="$o"))
    await asyncio.gather(router.on_message(msg("@cap yes", sender=DEV, thread="$o", event_id="$d")),
                         router.on_message(msg("@cap yes too", sender=QA, thread="$o", event_id="$q")))
    await settle(router)
    c = reg.conversation_in("$o")
    assert c.used == 2 and c.counts == {"cap": 0, "dev": 1, "qa": 1}
    assert sorted(key for _, key in matrix.tags) == ["0/3", "1/3", "2/3"]


async def test_a_paused_squad_records_nothing_and_an_empty_close_still_says_so(env):
    router, reg, matrix, tokenia, _ = env
    squad = reg.squad("web")
    squad.paused = "by you"
    reg.save_squad(squad)
    await router.on_message(msg("@dev [1] anything?", sender=CAP, event_id="$p"))
    assert reg.conversations("web") == []
    squad.paused = None
    reg.save_squad(squad)
    await router.on_message(msg("@dev [2] anything?", sender=CAP, event_id="$o"))
    await router.on_message(msg("@cap ✅", sender=DEV, thread="$o", event_id="$c"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary) == ("closed", "dev", "(closed without a summary)")


async def test_post_reads_markers_already_in_the_text(env):
    router, reg, matrix, tokenia, tools = env
    dev, qa = reg.bot("web", "dev"), reg.bot("web", "qa")
    await tools.post(dev, "@qa [2] please look")
    assert matrix.sent[-1][2]["body"] == "@qa [2] please look"
    with pytest.raises(ToolError, match="needs a `reason`"):
        await tools.post(dev, "@qa [5] please look")
    await router.on_message(msg("@qa [1] please look", sender=DEV, event_id="$o"))
    await tools.post(qa, "@dev ✅ looks fine", thread="$o")  # no `end`: the ✅ is the choice
    assert matrix.sent[-1][2]["body"] == "@dev ✅ looks fine"
    await tools.post(qa, "@dev ✅ looks fine", thread="$o", end="close")
    assert matrix.sent[-1][2]["body"] == "@dev ✅ looks fine"
    await tools.post(qa, "@dev ➕3 the labels\nWhich ones?", thread="$o")
    assert matrix.sent[-1][2]["body"] == "@dev ➕3 the labels\n\nWhich ones?"


async def test_post_reads_a_later_marker_as_the_router_does(env):
    """A ✅ opening a later paragraph is the choice for `post` too (it says it closes, and
    the marker leads), while a status list chooses nothing."""
    router, reg, matrix, tokenia, tools = env
    qa = reg.bot("web", "qa")
    await router.on_message(msg("@qa [3] please look", sender=DEV, event_id="$o"))
    out = await tools.post(qa, "@dev Checked the form.\n\n✅ It's fine; ship it.", thread="$o")
    assert matrix.sent[-1][2]["body"] == "@dev ✅ Checked the form.\n\nIt's fine; ship it." and "closes" in out
    await router.on_message(msg("@qa [3] again", sender=DEV, event_id="$p"))
    out = await tools.post(qa, "@dev Status:\n\n✅ build passes\n❌ tests fail", thread="$p")
    assert matrix.sent[-1][2]["body"] == "@dev Status:\n\n✅ build passes\n❌ tests fail" and "closes" not in out


async def test_a_task_handed_on_opens_its_thread_again(env):
    """Handing a task to a new owner is a status line: in an open conversation it adds the owner;
    with none open, it opens the thread's conversation."""
    router, reg, matrix, tokenia, tools = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "Login page", brief="build it", owner="dev")
    thread = reg.tasks("web")[0].thread
    await router.on_message(echo(matrix, event_id="$brief"))
    await tools.task_update(cap, 1, "assigned", note="qa takes it", owner="qa")
    await router.on_message(echo(matrix, event_id="$to_qa"))
    await settle(router)
    c = reg.conversation_in(thread)
    assert (c.used, set(c.counts)) == (0, {"cap", "dev", "qa"}) and len(turns_of(tokenia, "qa")) == 1
    await router.on_message(msg("✅ handed to qa", sender=CAP, thread=thread, event_id="$c"))
    await tools.task_update(cap, 1, "assigned", note="back to dev", owner="dev")
    await router.on_message(echo(matrix, event_id="$to_dev"))
    await settle(router)
    c = reg.conversation_in(thread)
    assert (c.id, c.state, c.used, c.budget) == (1, "open", 0, T.talk_default) and ("$to_dev", "0/3") in matrix.tags


# a bot knows where the budget stands at every message it writes; the loose ends of 12-17


def test_a_decision_after_the_agents_notes():
    assert talk.decision("Now the edits.\n\n✅ All fixed.", anywhere=True) == ("close", "All fixed.")
    assert talk.decision("Checking.\n\n🙋 Which one?", anywhere=True) == ("ask", "Which one?")
    assert talk.decision("Now the edits.\n\n✅ All fixed.") == (None, "Now the edits.\n\n✅ All fixed.")
    assert talk.decision("Done:\n- ✅ tests\n- ✅ docs", anywhere=True)[0] is None  # a list, not a paragraph
    assert talk.after_message(2) == "2 are left after it" and talk.after_message(1).startswith("1 is left")
    # a status list is no decision; one marker line after the notes still is
    status = "Status:\n\n✅ build passes\n❌ tests fail\n\nCan you look at the failures?"
    assert talk.decision(status, anywhere=True)[0] is None
    assert talk.decision("Status:\n\n✅ build passes\n\n⚠️ lint warns", anywhere=True)[0] is None
    assert talk.decision("Now the edits, file by file.\n\n✅ All 10 issues are fixed in 0e6a3e8.", anywhere=True) \
        == ("close", "All 10 issues are fixed in 0e6a3e8.")
    assert talk.decision("✅ build passes\n❌ tests fail")[0] == "close"  # at the very start: as before


async def test_each_message_says_where_the_budget_stands(env):
    router, reg, matrix, tokenia, tools = env
    await router.on_message(msg("@dev [3] which store?", sender=CAP, event_id="$o"))
    await settle(router)
    first = turns_of(tokenia, "dev")[-1]
    assert "0 of 3 messages used. Your answer here would be message 1 of 3; 2 are left after it." in first
    assert "cap (opening 💬 #1: up to 3 messages may follow, all of you together): @dev [3] which store?" in first
    assert talk.NOT_COUNTED in first
    await router.on_message(msg("sessions or tokens?", sender=DEV, thread="$o", event_id="$a"))
    await settle(router)
    second = turns_of(tokenia, "cap")[-1]
    assert "1 of 3 messages used. Your answer here would be message 2 of 3; 1 is left after it: the next" in second
    assert "dev (message 1 of 3 in 💬 #1; 2 left): sessions or tokens?" in second
    await router.on_message(msg("sessions", sender=CAP, thread="$o", event_id="$b"))
    await settle(router)
    third = turns_of(tokenia, "dev")[-1]
    assert "Your answer here would be message 3 of 3, the last: see the reminder after the messages." in third
    # right before it writes, after the messages, the choice it has to make
    assert third.splitlines()[-1] == (
        "[Squads · Reminder: your answer is message 3 of 3 in 💬 #1, the last. Start it (after any @names) with "
        "your choice: ✅ to sign off, with a short summary (what was agreed, what's left, who acts next); ➕ to "
        "extend it by 3 messages, with why one more exchange settles it (your one extension here); 🙋 if it's "
        "unresolved, with what's open and what you need from maya: it goes to them and waits. Without one, it "
        "closes as it is, with your answer as its summary.]")
    assert "cap (message 2 of 3 in 💬 #1; 1 left): sessions" in third


async def test_a_close_after_the_agents_notes_closes(env):
    router, reg, matrix, tokenia, tools = env
    await router.on_message(msg("@dev [3] fix the ten items", sender=CAP, event_id="$o"))
    await settle(router)
    await router.on_message(msg("Now the edits, file by file.\n\n✅ All ten are fixed in 0e6a3e8.", sender=DEV,
                                thread="$o", event_id="$a"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary) == ("closed", "dev", "All ten are fixed in 0e6a3e8.")


async def test_the_tools_say_where_it_stands(env):
    router, reg, matrix, tokenia, tools = env
    cap, dev = reg.bot("web", "cap"), reg.bot("web", "dev")
    out = await tools.task(cap, "Login page", brief="build it", owner="dev")
    assert "up to 3 messages may follow" in out
    thread = reg.tasks("web")[0].thread
    await router.on_message(echo(matrix, event_id="$brief"))
    await settle(router)
    reg.add_turn(Turn(response="resp_dev", squad="web", bot="dev", room_id=ROOM, thread=thread))  # dev's turn there
    out = await tools.task_update(dev, 1, "review", note="Built: app/login.py.")
    assert out.startswith("Task #1: assigned → review. It reaches @cap.")
    assert ("Not counted: conversation 💬 #1 is still at 0 of 3 messages. This turn's final answer here would be "
            "message 1 of 3: end with NO_REPLY if you have nothing to add.") in out
    out = await tools.post(dev, "One more thing: the CSS is shared.", thread=thread)
    assert ("Counted: message 1 of 3 in conversation 💬 #1, to cap; 2 are left after it. This turn's final answer "
            "here would be message 2 of 3") in out
    await router.on_message(echo(matrix, event_id="$more"))
    await settle(router)
    out = await tools.post(dev, "And the footer too.", thread=thread)  # message 2: the final answer is the last
    assert "This turn's final answer here would be the last message. Reminder: your answer is message 3 of 3" in out


async def test_a_task_done_closes_its_conversation_and_its_note_reaches_the_owner(env):
    router, reg, matrix, tokenia, tools = env
    cap = reg.bot("web", "cap")
    await tools.task(cap, "Alerts", brief="add the alerts", owner="dev")
    task = reg.tasks("web")[0]
    await router.on_message(echo(matrix, event_id="$brief"))
    await settle(router)
    assert reg.conversation_in(task.thread).state == "open"
    asked = len(turns_of(tokenia, "dev"))
    out = await tools.task_update(cap, task.id, "done", note="Accepted. Keep the 2-day wait for late days.")
    assert matrix.sent[-1][2]["body"].startswith("@dev #1 → **done**: Accepted.")
    assert out.endswith("Its thread's conversation closed with it.")
    c = reg.conversation_in(task.thread)
    assert (c.state, c.by) == ("closed", "task") and c.summary.startswith("task #1 done: Accepted.")
    assert "💬 Conversation #1 closed: task #1 is done." in matrix.notices
    await router.on_message(echo(matrix, event_id="$done"))  # the status line, back from the homeserver
    await settle(router)
    assert len(turns_of(tokenia, "dev")) == asked + 1 and "Keep the 2-day wait" in turns_of(tokenia, "dev")[-1]
    assert "its task ended" in router.conversation_note(reg.bot("web", "dev"), task.thread)
    assert await router.task_ended(task) is None  # once


async def test_waiting_messages_outlive_a_restart(env):
    router, reg, matrix, tokenia, tools = env
    router._enqueue("web", "qa", Incoming("dev", "@qa #15 → review", "$r", "$t", from_bot=True, label="a task update"))
    router._enqueue("web", "qa", Incoming("squads", "Carry on.", "$x", "$t", again="interrupted", carry_on=True))
    await router.close()
    kept = json.loads(reg.get(QUEUES))
    # a cut-off turn's carry-on is kept too: that turn is over, nothing else brings it back
    assert kept == [{"project": "web", "bot": "qa", "sender": "dev", "text": "@qa #15 → review", "event_id": "$r",
                     "thread": "$t", "from_bot": True, "label": "a task update"},
                    {"project": "web", "bot": "qa", "sender": "squads", "text": "Carry on.", "event_id": "$x",
                     "thread": "$t", "again": "interrupted", "carry_on": True}]
    # one that comes while Squads stops starts no turn: it's added to what was kept
    await router.on_message(msg("@dev [2] the footer?", sender=CAP, event_id="$late"))
    await settle(router)
    assert tokenia.inputs == []
    await router.close()  # twice on the way down: added to, not replaced, and each message once
    after = json.loads(reg.get(QUEUES))
    assert after[:2] == kept and [(m["bot"], m["event_id"]) for m in after[2:]] == [("dev", "$late")]
    router2 = Router(router.config, reg, matrix, one_tokenia(router.config, tokenia))
    await router2.resume()
    await settle(router2)
    assert reg.get(QUEUES) is None
    qa = turns_of(tokenia, "qa")
    assert len(qa) == 1 and qa[0].endswith("dev (a task update): @qa #15 → review")
    assert "your last turn was cut off: Tokenia restarted" in qa[0] and "Carry on." not in qa[0]
    assert turns_of(tokenia, "dev")[-1].endswith("@dev [2] the footer?")


async def test_nothing_to_add_closes_a_conversation(env):
    """A bot that answers other bots in an open conversation with NO_REPLY, posting nothing, has
    nothing to add: it closes, and the opener goes on. A task's conversation stays (its end closes it)."""
    router, reg, matrix, tokenia, tools = env
    tokenia.results = [{"status": "completed", "output_text": "Checked: nothing to add.\n\nNO_REPLY"}]
    await router.on_message(msg("@dev [3] anything to add on login?", sender=CAP, event_id="$o"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.by, c.summary) == ("closed", "dev", "dev had nothing to add")
    assert "💬 Conversation #1 closed: dev had nothing to add." in matrix.notices
    assert turns_of(tokenia, "cap")[-1].endswith("squads: 💬 Conversation #1 closed: dev had nothing to add.")

    cap = reg.bot("web", "cap")
    await tools.task(cap, "Login page", brief="build it", owner="dev")
    thread = reg.tasks("web")[0].thread
    tokenia.results = [{"status": "completed", "output_text": "NO_REPLY"}]
    await router.on_message(echo(matrix, event_id="$brief"))
    await settle(router)
    assert reg.conversation_in(thread).state == "open"  # a task's: dev may still be at work


# NO_REPLY closes a conversation only when nobody else in it is still answering, and only posts in
# that conversation's thread count as having said something

async def test_nothing_to_add_waits_for_another_bots_answer(env):
    router, reg, matrix, tokenia, _ = env
    end = held_turns(tokenia)
    tokenia.results = [{"status": "completed", "output_text": "NO_REPLY"}]
    await router.on_message(msg("@dev @qa [3] anything on login?", sender=CAP, event_id="$o"))
    await wait_for(lambda: len(tokenia.inputs) == 2)
    dev = next(f"resp{i + 1}" for i, (s, *_) in enumerate(tokenia.inputs) if s == "sess-sq-dev@web")
    qa = next(f"resp{i + 1}" for i, (s, *_) in enumerate(tokenia.inputs) if s == "sess-sq-qa@web")
    end(dev)  # dev has nothing to add, but qa is still at work in the thread
    await wait_for(lambda: not reg.running_turns("web", "dev"))
    await briefly()
    assert reg.conversation_in("$o").state == "open"
    end(qa)
    await wait_for(lambda: not reg.running_turns("web", "qa"))
    await router.on_message(echo(matrix, event_id="$qa1"))  # qa's answer, counted
    assert reg.conversation_in("$o").used == 1
    for r in ("resp3", "resp4", "resp5"):
        end(r)
    await settle(router)


async def test_a_post_elsewhere_doesnt_keep_a_conversation_open(env):
    router, reg, matrix, tokenia, _ = env
    end = held_turns(tokenia)
    tokenia.results = [{"status": "completed", "output_text": "NO_REPLY"}]
    await router.on_message(msg("@dev [3] anything on login?", sender=CAP, event_id="$o"))
    await wait_for(lambda: reg.running_turns("web", "dev"))
    await router._post("web", "dev", ROOM, "$elsewhere", None, "@qa [1] unrelated: the footer?")
    end("resp1")
    await wait_for(lambda: reg.conversation_in("$o").state == "closed")
    assert reg.conversation_in("$o").by == "dev"
    end("resp2")
    await settle(router)


# Needs you's "Give 3 more" lets the bot go on in the conversation, counted

async def test_more_messages_from_needs_you_go_on_in_the_conversation(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@qa [2] ready?", sender=DEV, event_id="$o"))
    await settle(router)
    await router.on_message(msg("🙋 the spec is missing", sender=QA, thread="$o", event_id="$q"))
    await settle(router)
    assert reg.conversation_in("$o").state == "held"
    asked = len(turns_of(tokenia, "dev"))
    await router.user_conversation(USER, 1, "more")
    await settle(router)
    text = turns_of(tokenia, "qa")[-1]
    assert "1 of 4 messages used" in text and "This turn answers the user" not in text
    assert text.endswith("I gave this conversation 3 more messages (3 left): go on.")
    answer = matrix.sent[-1][2]
    assert talk.FOR_USER not in answer
    await router.on_message(echo(matrix, event_id="$a"))
    await settle(router)
    assert reg.conversation_in("$o").used == 2 and len(turns_of(tokenia, "dev")) == asked + 1  # counted, to dev


# another round in a closed thread is the asker's

async def test_another_round_is_opened_by_the_bot_that_asked_again(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@dev [1] the header?", sender=CAP, event_id="$o"))
    await router.on_message(msg("✅ done", sender=DEV, thread="$o", event_id="$d1"))
    await settle(router)
    caps = len(turns_of(tokenia, "cap"))
    await router.on_message(msg("@dev [2] and the footer?", sender=QA, thread="$o", event_id="$q1"))
    await settle(router)
    c = reg.conversation_in("$o")
    assert (c.state, c.opener, c.topic) == ("open", "qa", "and the footer?")
    assert "opened by qa" in router.conversation_note(reg.bot("web", "dev"), "$o")
    qas = len(turns_of(tokenia, "qa"))
    await router.on_message(msg("✅ done too", sender=DEV, thread="$o", event_id="$d2"))
    await settle(router)
    assert len(turns_of(tokenia, "qa")) == qas + 1 and len(turns_of(tokenia, "cap")) == caps  # qa goes on


# a bot's message under another room's thread isn't counted in that room's conversation

async def test_a_thread_from_another_room_isnt_counted(env):
    router, reg, matrix, tokenia, _ = env
    await router.on_message(msg("@dev [3] the header?", sender=CAP, event_id="$o"))
    await settle(router)
    stray = MessageEvent.deserialize({"type": "m.room.message", "room_id": "!elsewhere:x", "event_id": "$s",
                                      "sender": DEV, "origin_server_ts": 1,
                                      "content": {"msgtype": "m.text", "body": "@cap ✅ all done",
                                                  "m.relates_to": {"rel_type": "m.thread", "event_id": "$o"}}})
    squad = reg.squad("web")
    members = {b.name: b for b in reg.bots("web")}
    assert await router._converse(squad, stray, members, "dev", "$o", {"cap"}, "@cap ✅ all done") == {"cap"}
    c = reg.conversation_in("$o")
    assert (c.state, c.used, c.id) == ("open", 0, 1) and len(reg.conversations("web")) == 1
