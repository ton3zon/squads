"""Wakes: when a recurring one is next due."""

import os
import time
from datetime import datetime, timedelta

from squads_core.registry import Wake
from squads_core.wakes import next_due

# recurring wakes keep their times


def test_a_recurring_wake_keeps_its_rhythm_after_a_miss():
    nine = datetime(2026, 12, 14, 9, 0).timestamp()
    daily = Wake(1, "web", "dev", "standup", None, nine, 86400, None, 0, "")
    two_days_late = datetime(2026, 12, 16, 10, 30).timestamp()
    assert datetime.fromtimestamp(next_due(daily, two_days_late)) == datetime(2026, 12, 17, 9, 0)
    assert datetime.fromtimestamp(next_due(daily, nine + 60)) == datetime(2026, 12, 15, 9, 0)  # on time
    hourly = Wake(2, "web", "dev", "poll", None, nine, 3600, None, 0, "")
    assert next_due(hourly, nine + 3 * 3600) == nine + 4 * 3600  # exactly at a due time: the next one
    assert next_due(hourly, nine + 3 * 3600 + 1) == nine + 4 * 3600


def test_a_daily_wake_keeps_its_local_time_across_dst():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    try:
        for month, day in ((3, 28), (10, 24)):  # the day before spring forward (03-29), fall back (10-25)
            due = datetime(2026, month, day, 9, 0).timestamp()
            daily = Wake(1, "web", "dev", "standup", None, due, 86400, None, 0, "")
            assert datetime.fromtimestamp(next_due(daily, due + 60)) == datetime(2026, month, day + 1, 9, 0)
            weekly = Wake(2, "web", "dev", "report", None, due, 7 * 86400, None, 0, "")
            assert datetime.fromtimestamp(next_due(weekly, due + 60)) == datetime(2026, month, day, 9) + timedelta(7)
            hourly = Wake(3, "web", "dev", "poll", None, due, 3600, None, 0, "")
            assert next_due(hourly, due + 60) == due + 3600  # not whole days: plain seconds
        # missed across the change: the next is still at 09:00, neither skipped nor an hour off
        for month, day in ((3, 27), (10, 23)):
            due, at = datetime(2026, month, day, 9, 0).timestamp(), datetime(2026, month, day + 2, 8, 30)
            daily = Wake(1, "web", "dev", "standup", None, due, 86400, None, 0, "")
            assert datetime.fromtimestamp(next_due(daily, at.timestamp())) == datetime(2026, month, day + 2, 9, 0)
            at = datetime(2026, month, day + 2, 9, 30)
            assert datetime.fromtimestamp(next_due(daily, at.timestamp())) == datetime(2026, month, day + 3, 9, 0)
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()
