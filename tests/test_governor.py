"""The governor: a squad's pace, and holds on liaison rooms."""


from squads_core.config import Config
from squads_core.governor import Governor
from squads_core.registry import Registry, Squad, Turn

from fakes import ROOM, USER, FakeMatrix

LIAISON = "!liaison:squads.local"


def governor(tmp_path, reg=None):
    reg = reg or Registry(":memory:")
    if not reg.squad("web"):
        reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    return Governor(Config.new(USER, data_dir=str(tmp_path)), reg, FakeMatrix()), reg


async def test_resuming_a_squad_paused_for_its_pace_lets_it_go_on(tmp_path):
    """The turns before a resume don't pause the squad again."""
    gov, reg = governor(tmp_path)
    web = reg.squad("web")
    web.limits = {"turns_per_hour": 2}
    reg.save_squad(web)
    for i in range(2):
        reg.add_turn(Turn(f"r{i}", "web", "cap", ROOM))
    assert not await gov.allow_turn(reg.squad("web"))
    assert reg.squad("web").paused == "2 turns in the last hour"
    await gov.resume(reg.squad("web"))
    assert await gov.allow_turn(reg.squad("web"))  # before the fix: paused again at once
    assert reg.squad("web").paused is None
    # the pace still holds after the resume
    reg.set("resumed:web", "2000-01-01T00:00:00+00:00")  # as if resumed long ago
    reg.add_turn(Turn("r2", "web", "cap", ROOM))
    assert not await gov.allow_turn(reg.squad("web"))


async def test_resume_clears_the_liaison_rooms_and_holds_last_a_restart(tmp_path):
    """A resume starts every room of the squad afresh, its liaison rooms too; a room
    held for the user stays held over a restart."""
    gov, reg = governor(tmp_path)
    reg.save_squad(Squad(name="api", room_id="!api:x", space_id="!s2:x"))
    reg.add_link("web", "api", LIAISON)
    web = reg.squad("web")
    web.limits = {"chain": 1}
    reg.save_squad(web)
    # a repeat in the liaison room, then the squad is paused (by the user, say)
    assert await gov.allow_message(web, LIAISON, "cap", "Thanks!")
    gov.user_wrote(LIAISON)
    assert await gov.allow_message(web, LIAISON, "cap", "Thanks!")
    assert await gov.allow_message(web, LIAISON, "cap", "Thanks!") is False  # held: over the chain
    assert gov.keep(LIAISON, [{"project": "api", "bot": "cap", "event_id": "$1"}])

    reg.set("held:web/qa", "claude")  # a bot waiting out a usage limit (limits.py): not a room
    again, _ = governor(tmp_path, reg)  # a restart: the hold is still there
    assert set(again.holds()) == {LIAISON} and again.kept_for("api", "cap")
    assert await again.allow_message(web, LIAISON, "dev", "news") is False
    again.recent[LIAISON].append(("cap", "thanks"))  # one repeat already: the next would pause the squad
    again.repeats[LIAISON].append("cap")

    await again.pause(web, "paused by you", by_user=True)
    await again.resume(reg.squad("web"))
    assert not again.hold(LIAISON) and not again.repeats[LIAISON] and not again.recent[LIAISON]
    assert await again.allow_message(reg.squad("web"), LIAISON, "cap", "Thanks!")  # no repeat, no pause
    assert reg.squad("web").paused is None
    assert not governor(tmp_path, reg)[0].holds()  # released for good

    reg.set(f"room-held:{ROOM}", "1")  # a hold from before messages were kept
    assert gov.hold(ROOM)["messages"] == []
    gov.user_wrote(ROOM)
    assert not governor(tmp_path, reg)[0].holds()


async def test_what_waits_for_a_paused_squad_waits_until_it_resumes(tmp_path):
    gov, reg = governor(tmp_path)
    web, given = reg.squad("web"), []
    gov.give_back = given.extend
    web.limits = {"chain": 1}
    reg.save_squad(web)
    assert await gov.allow_message(web, ROOM, "cap", "one") and gov.will_hold(web, ROOM)
    assert not await gov.allow_message(web, ROOM, "cap", "two")
    assert gov.keep(ROOM, [{"project": "web", "bot": "dev", "event_id": "$2"}])
    await gov.pause(web, "paused by you", by_user=True)
    gov.user_active("web")
    assert not given and gov.kept_for("web", "dev")
    await gov.resume(reg.squad("web"))
    assert [m["event_id"] for m in given] == ["$2"] and not gov.holds()
    assert not gov.keep(ROOM, [{"project": "web", "bot": "dev"}])  # nothing held: it goes on at once
    # closing a link or deleting the squad leaves no hold behind
    reg.save_squad(Squad(name="api", room_id="!api:x", space_id="!s2:x"))
    link = reg.add_link("web", "api", LIAISON)
    for room in (ROOM, LIAISON):
        reg.set(f"room-held:{room}", "{}")
    reg.set_link_state(link, "closed")
    assert set(gov.holds()) == {ROOM}
    reg.delete_squad("web")
    assert not gov.holds()


async def test_turns_being_started_count_toward_the_hourly_limit(tmp_path):
    """Two bots let start at once, before either turn is recorded, can't both pass the last slot; a
    start that fails gives its slot back."""
    gov, reg = governor(tmp_path)
    web = reg.squad("web")
    web.limits = {"turns_per_hour": 2}
    reg.save_squad(web)
    assert await gov.allow_turn(web)
    gov.recorded("web")  # its start failed: nothing recorded, its slot is free again
    assert await gov.allow_turn(web) and await gov.allow_turn(web)
    assert not await gov.allow_turn(reg.squad("web")) and reg.squad("web").paused
