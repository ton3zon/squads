"""Wakes: timers a bot sets with the `wake` tool. Squads keeps them and starts the bot's turn
when one is due, because the CLI's own timers end with the turn that set them. They survive restarts.

Times are the user's local time (this machine's). A recurring wake that was due while Squads was down
goes off once, then keeps its rhythm: no burst of missed ones, and the next at its usual time.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta

from .errors import WakeError
from .registry import Wake
from .tuning import T

UNITS = {"s": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(w|d|h|min|m|s)", re.I)


def parse_duration(text: str) -> int:
    """'20m', '2h', '1h30m', '1d', '90s' -> seconds."""
    text = text.strip().lower().replace(" ", "")
    parts = DURATION_RE.findall(text)
    if not parts or DURATION_RE.sub("", text):
        raise WakeError(f"`{text}` isn't a duration: write it like 20m, 2h, 1h30m or 1d.")
    return int(sum(float(n) * UNITS[unit] for n, unit in parts))


def parse_time(text: str, now: float | None = None) -> float:
    """'15:00' (today, or tomorrow if that's past), '2026-12-15 09:00' or an ISO time -> Unix time."""
    now = time.time() if now is None else now
    text = text.strip()
    if m := re.fullmatch(r"(\d{1,2}):(\d{2})", text):
        base = datetime.fromtimestamp(now)
        try:
            when = base.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        except ValueError:  # 25:00, 12:75
            raise WakeError(f"`{text}` isn't a time of day: write it like 15:00 (00:00 to 23:59).") from None
        if when.timestamp() <= now:
            when += timedelta(days=1)
        return when.timestamp()
    try:
        return datetime.fromisoformat(text).timestamp()  # no zone given: local time
    except ValueError:
        raise WakeError(f"`{text}` isn't a time: write it like 15:00 or 2026-12-15 09:00.") from None


def plan(after: str | None, at: str | None, every: str | None, until: str | None,
         now: float | None = None) -> tuple[float, int | None, float | None]:
    """When a new wake first goes off, how often after that, and until when."""
    now = time.time() if now is None else now
    if after and at:
        raise WakeError("Give `after` or `at`, not both.")
    step = parse_duration(every) if every else None
    if step is not None and step < T.wake_min_every:
        raise WakeError(f"A recurring wake goes off at most every {int(T.wake_min_every // 60)} minutes.")
    if after:
        due = now + parse_duration(after)
    elif at:
        due = parse_time(at, now)
        if due <= now:
            raise WakeError(f"`{at}` has passed already. Give a time to come (check the date), or use `after`.")
    elif step:
        due = now + step
    else:
        raise WakeError("Say when: `after` (like 20m) or `at` (like 15:00), or `every` for a recurring one.")
    if due - now > T.wake_max_ahead:
        raise WakeError(f"A wake can be at most {T.wake_max_ahead / 86400:g} days ahead.")
    end = None
    if until:
        if not step:
            raise WakeError("`until` is for a recurring wake (with `every`).")
        try:
            end = now + parse_duration(until)
        except WakeError:
            end = parse_time(until, now)
        if end <= due:
            raise WakeError("`until` is before the first time it would go off.")
    return due, step, end


def later(due: float, every: int, times: int) -> float:
    """`times` intervals after `due`. Whole days are calendar days, at the same local time, so a daily
    09:00 stays at 09:00 across a DST change."""
    if every % 86400 == 0:
        return (datetime.fromtimestamp(due) + timedelta(days=every // 86400 * times)).timestamp()
    return due + every * times


def next_due(wake: Wake, now: float | None = None) -> float | None:
    """After it went off: when it's due again, or None when it's done. Missed ones (Squads down, the squad
    paused, a long turn) are skipped whole, so it keeps its rhythm: the next one comes at its usual time.
    """
    if not wake.every:
        return None
    now = time.time() if now is None else now
    times = max(1, math.ceil((now - wake.due) / wake.every))
    while times > 1 and later(wake.due, wake.every, times - 1) > now:  # a day an hour longer (DST)
        times -= 1
    due = later(wake.due, wake.every, times)
    while due <= now:  # exactly on time, or a day an hour shorter (DST)
        times += 1
        due = later(wake.due, wake.every, times)
    if wake.until and due > wake.until:
        return None
    return due


def clock(when: float, now: float | None = None) -> str:
    """'15:20', or 'Tue 09:00' when it isn't within the next day."""
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(when)
    return stamp.strftime("%H:%M") if when - now < 20 * 3600 else stamp.strftime("%a %d %b %H:%M")


def span(seconds: int) -> str:
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds // 60}m" if seconds >= 60 else f"{seconds}s"


def describe(wake: Wake, now: float | None = None) -> str:
    parts = [f"#{wake.id} at {clock(wake.due, now)}"]
    if wake.every:
        parts.append(f"every {span(wake.every)}" + (f" until {clock(wake.until, now)}" if wake.until else ""))
    if wake.thread:
        parts.append(f"in thread {wake.thread}")
    return " · ".join(parts) + f": {wake.note}"


def wake_message(wake: Wake) -> str:
    """What the bot gets when its wake goes off."""
    again = f" It goes off again every {span(wake.every)}; `wake_cancel` {wake.id} stops it." if wake.every else ""
    return f"⏰ Your wake #{wake.id} went off: {wake.note}{again}"
