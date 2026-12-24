"""A rule's season (2.9, Doren 11-28: "I don't need a heads-up about the
mowers till Spring again. My only option is to delete & remake").

A threshold rule may carry two dates, a start and an end, as "MM-DD".
They repeat every year. Inside them the rule is judged as always; outside
them it is not judged at all, and its trigger state is cleared so the
first crossing of the new season speaks. No dates means all year, which
is every rule made before 2.9.

Both ends are inclusive and the day is the SERVER's local day
(settings.timezone), the clock quiet hours already use. A start after
the end wraps the new year: 11-01 to 03-31 is the winter. 02-29 is a
real date: in a year without one, a season that ends on it ends on
02-28, and one that starts on it starts on 03-01.

Everything here is pure.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

_DAYS_IN_MONTH = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def clean_day(value: Any) -> str | None:
    """A stored "MM-DD", or None for anything that is not a calendar day.
    Accepts "4-1" and "04-01" alike; never raises."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split("-")
    if len(parts) != 2 or not all(p.isascii() and p.isdigit() and len(p) <= 2
                                  for p in parts):
        return None
    month, day = int(parts[0]), int(parts[1])
    if not 1 <= month <= 12 or not 1 <= day <= _DAYS_IN_MONTH[month - 1]:
        return None
    return f"{month:02d}-{day:02d}"


def clean_pair(start: Any, end: Any) -> tuple[str | None, str | None]:
    """A season is two valid days or it is nothing: one bad or missing end
    means all year, never a half-open season nobody chose."""
    s, e = clean_day(start), clean_day(end)
    if s is None or e is None:
        return None, None
    return s, e


def _ordinal(day: str) -> int:
    """MM-DD as a sortable number (month * 100 + day)."""
    return int(day[:2]) * 100 + int(day[3:])


def in_season(now_ms: int, tz_name: str,
              start: str | None, end: str | None) -> bool:
    """Is the server's local day inside the rule's season? True when the
    rule has no season."""
    s, e = clean_pair(start, end)
    if s is None or e is None:
        return True
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = None
    local = datetime.fromtimestamp(now_ms / 1000, tz)
    today = local.month * 100 + local.day
    lo, hi = _ordinal(s), _ordinal(e)
    # Which way the season runs is read from the days as written. Read
    # after the Feb 29 adjustment below, a season of Feb 29 alone turned
    # into "Mar 1 to Feb 28" and was open all year (CodeRabbit, PR #173).
    wraps = lo > hi
    if not _is_leap(local.year):
        # No Feb 29 this year: a season ending on it ends Feb 28, one
        # starting on it starts Mar 1.
        if hi == 229:
            hi = 228
        if lo == 229:
            lo = 301
    if not wraps:
        return lo <= today <= hi
    return today >= lo or today <= hi


def _is_leap(year: int) -> bool:
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


def season_opened_ms(now_ms: int, tz_name: str,
                     start: str | None, end: str | None) -> int | None:
    """Local midnight of the day the season the clock is in opened. None
    when the rule has no season or is outside it.

    The monitor uses it to tell a trigger recorded in THIS season from one
    left over from the last: a rule paused, or a server stopped, through
    the whole off-season never ran the out-of-season cleanup, and its
    stale triggered=1 would swallow the new season's first crossing."""
    s, e = clean_pair(start, end)
    if s is None or e is None or not in_season(now_ms, tz_name, s, e):
        return None
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = None
    local = datetime.fromtimestamp(now_ms / 1000, tz)
    today = local.month * 100 + local.day

    def opening(year: int) -> tuple[int, int]:
        lo = _ordinal(s)
        if lo == 229 and not _is_leap(year):
            lo = 301
        return lo // 100, lo % 100

    year = local.year
    month, day = opening(year)
    if today < month * 100 + day:
        # In season but before this year's opening day: a season that
        # wraps the new year, opened last year.
        year -= 1
        month, day = opening(year)
    opened = datetime(year, month, day, tzinfo=local.tzinfo)
    return int(opened.timestamp() * 1000)
