"""Seasonal heads-ups (2.9, Doren 11-07: "Automower Winter Storage
Heads-Up, inspired by my Dad").

Some chores follow the season, not a reading: bring the robot mower in,
shut off the hose bibs, blow out the sprinklers. The signal is a
forecast: `days` days in a row with HIGHS at or below `threshold_f`.
Every six hours the server reads Open-Meteo's 16-day daily forecast and,
when such a stretch begins within `notice_days` days, sends one
reminder:

    Automower winter storage
    Time to plan the mower's winter storage. Highs at or below 50°F are
    forecast for 7 days in a row from Thursday, November 26.

The stretch has to be visible whole, so days + notice_days <= 16 (the
forecast's length). A stretch first seen further out than `notice_days`
waits until it is that close; one that appears closer is told at once.

One reminder per cold season: after a send the heads-up is quiet for
REARM_DAYS, which outlasts a winter and ends before the next. Turning it off and on again re-arms it. `muted` silences the
reminder while the watching goes on: what would have been sent lands in
the heads-up's own history, marked silenced, and nowhere else.

A heads-up is a row in a small list (the Automower is the first preset,
not the only use); each has its own wording, numbers, email switch and
history. Every temperature is °F, the storage unit. Nothing runs until a
heads-up exists and is on.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from . import db
from . import live_state as ls

log = logging.getLogger("seasonal-headsup")

KV_CONFIG = "seasonal_headsup.config"
KV_STATE = "seasonal_headsup.state"
FORECAST_DAYS = 16
CHECK_EVERY_MS = 6 * 3_600_000
# A failed fetch is asked again sooner than a good one.
RETRY_AFTER_MS = 30 * 60_000
# Eight months. At 120 days a reminder sent in late October was armed again
# in late February, with the highs still under the limit, and went out a
# second time for the same winter (2.9 pre-release review). From an early
# October start this lasts into June; from a late February one (a heads-up
# set up in midwinter) it is over by the next October.
REARM_DAYS = 240
DAY_MS = 86_400_000
MAX_ITEMS = 8
HISTORY_KEEP = 20
TITLE_MAX = 80
MESSAGE_MAX = 300

DEFAULT_TITLE = "Automower winter storage"
DEFAULT_MESSAGE = "Time to plan the mower's winter storage."


@dataclass
class HeadsUp:
    id: str = ""
    preset: str = "automower"
    enabled: bool = True
    muted: bool = False
    email: bool = False
    title: str = DEFAULT_TITLE
    message: str = DEFAULT_MESSAGE
    threshold_f: float = 50.0
    days: int = 7
    notice_days: int = 7

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "HeadsUp | None":
        """A stored or restored row, cleaned: an out-of-range value falls
        back to its default. None when the row has no usable id."""
        if not isinstance(d, dict):
            return None
        rid = d.get("id")
        if not isinstance(rid, str) or not valid_id(rid):
            return None
        h = cls(id=rid)
        for key in ("enabled", "muted", "email"):
            if isinstance(d.get(key), bool):
                setattr(h, key, d[key])
        preset = d.get("preset")
        if isinstance(preset, str) and preset.strip():
            h.preset = preset.strip()[:32]
        title = clean_text(d.get("title"), TITLE_MAX)
        if title:
            h.title = title
        message = clean_text(d.get("message"), MESSAGE_MAX)
        if message is not None:
            h.message = message
        v = ls.num(d.get("threshold_f"))
        if v is not None and -40.0 <= v <= 120.0:
            h.threshold_f = float(v)
        days, notice = d.get("days"), d.get("notice_days")
        if _whole(days, 1, FORECAST_DAYS - 1):
            h.days = days
        if _whole(notice, 1, FORECAST_DAYS - 1):
            h.notice_days = notice
        if h.days + h.notice_days > FORECAST_DAYS:
            # The pair must fit the forecast together; an edited file that
            # breaks that keeps the days and shortens the notice.
            h.notice_days = max(1, FORECAST_DAYS - h.days)
        return h


def _whole(v: Any, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def valid_id(rid: str) -> bool:
    """An id this module minted: short lowercase hex, safe in a push route
    (`headsup/<id>`, see apns._ROUTE_RE) and as a JSON key."""
    return 1 <= len(rid) <= 16 and all(c in "0123456789abcdef" for c in rid)


def new_id() -> str:
    return secrets.token_hex(4)


def clean_text(v: Any, limit: int) -> str | None:
    """One line of owner wording: control characters out, runs of white
    space collapsed, clipped. None when it is not text at all."""
    if not isinstance(v, str):
        return None
    flat = " ".join("".join(c if c.isprintable() else " " for c in v).split())
    return flat[:limit].strip()


@dataclass
class Config:
    items: list[HeadsUp] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "Config":
        c = cls()
        rows = d.get("items") if isinstance(d, dict) else None
        if not isinstance(rows, list):
            return c
        seen: set[str] = set()
        for row in rows:
            h = HeadsUp.from_dict(row)
            if h is None or h.id in seen:
                continue
            seen.add(h.id)
            c.items.append(h)
            if len(c.items) >= MAX_ITEMS:
                break
        return c

    def find(self, rid: str) -> HeadsUp | None:
        return next((h for h in self.items if h.id == rid), None)

    def to_dict(self) -> dict[str, Any]:
        return {"items": [asdict(h) for h in self.items]}


async def load_config() -> Config:
    raw = await db.get_kv(KV_CONFIG)
    try:
        return Config.from_dict(json.loads(raw) if raw else None)
    except (ValueError, TypeError):
        return Config()


async def save_config(c: Config) -> None:
    await db.set_kv(KV_CONFIG, json.dumps(c.to_dict()))


async def load_state() -> dict[str, Any]:
    raw = await db.get_kv(KV_STATE)
    try:
        st = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        st = {}
    return st if isinstance(st, dict) else {}


async def save_state(st: dict[str, Any]) -> None:
    await db.set_kv(KV_STATE, json.dumps(st))


# Every read-change-write of the list or its state takes this lock: the
# three routes, a config restore, and the tick's save. Without it two
# writers each save the snapshot they read and one change is lost after
# it was answered (CodeRabbit, #164). Built lazily and reset per test: a
# lock binds to the loop that first awaits it.
_WRITE_LOCK: asyncio.Lock | None = None


def write_lock() -> asyncio.Lock:
    global _WRITE_LOCK
    if _WRITE_LOCK is None:              # no await between test and assignment
        _WRITE_LOCK = asyncio.Lock()
    return _WRITE_LOCK


def _reset_for_tests() -> None:
    global _WRITE_LOCK
    _WRITE_LOCK = None


_TICK_MARKS = ("checkedMs", "retryAtMs")


async def _save_tick(before: dict[str, Any], st: dict[str, Any],
                     looked_at: set[str]) -> None:
    """Writes what this tick changed onto the state as it is NOW.

    The tick read `before`, then waited on the forecast (and on a send);
    a route may have written in that wait. Saving the tick's whole copy
    put back a mark "on again" had just cleared, which silenced that
    reminder for the season, and brought back a removed reminder's row
    (CodeRabbit, #164). So: only the rows this tick changed, only for
    reminders that still exist, and the two tick marks only where no
    route moved them meanwhile. The lock is held for this read and
    write alone, never across the forecast request."""
    async with write_lock():
        fresh = await load_state()
        c = await load_config()
        ids = {h.id for h in c.items}
        changed = False
        for key, row in st.items():
            if key in _TICK_MARKS or row == before.get(key):
                continue
            if key not in ids:
                continue                 # removed while the tick waited
            fresh[key] = row
            changed = True
        # A reminder turned on in the wait was not in this tick's list:
        # "looked" would make it wait six hours for a look it never got.
        unseen = any(h.enabled and h.id not in looked_at for h in c.items)
        for key in _TICK_MARKS:
            if st.get(key) == before.get(key) or fresh.get(key) != before.get(key):
                continue                 # unchanged here, or a route moved it
            if key in st and not (key == "checkedMs" and unseen):
                fresh[key] = st[key]
            else:
                fresh.pop(key, None)
            changed = True
        if changed:
            await save_state(fresh)


def _item_state(st: dict[str, Any], rid: str) -> dict[str, Any]:
    row = st.get(rid)
    if not isinstance(row, dict):
        row = {}
        st[rid] = row
    return row


# ───────────────────────── pure decisions ─────────────────────────

def daily_highs(daily: dict[str, Any]) -> list[tuple[_dt.date, float | None]]:
    """Open-Meteo's `daily` block as (date, high °F) pairs, in order. A
    row whose date does not parse is dropped; a missing high stays None."""
    times = daily.get("time") if isinstance(daily, dict) else None
    highs = daily.get("temperature_2m_max") if isinstance(daily, dict) else None
    if not isinstance(times, list) or not isinstance(highs, list):
        return []
    out: list[tuple[_dt.date, float | None]] = []
    for i, t in enumerate(times):
        try:
            day = _dt.date.fromisoformat(str(t)[:10])
        except ValueError:
            continue
        out.append((day, ls.num(highs[i]) if i < len(highs) else None))
    return out


def cold_run(highs: list[tuple[_dt.date, float | None]], threshold_f: float,
             days: int, today: _dt.date) -> _dt.date | None:
    """The first day, today or later, of the first stretch of `days`
    consecutive days whose highs are all at or below `threshold_f`. None
    when the forecast holds no such stretch. A missing high breaks the
    stretch (absent is not cold), and so does a skipped date."""
    run = 0
    start: _dt.date | None = None
    prev: _dt.date | None = None
    for day, high in highs:
        if day < today:
            continue
        if prev is not None and (day - prev).days != 1:
            run = 0
        prev = day
        if high is not None and high <= threshold_f:
            if run == 0:
                start = day
            run += 1
            if run >= days:
                return start
        else:
            run = 0
    return None


def due(run_start: _dt.date | None, today: _dt.date, notice_days: int) -> bool:
    """Tell now? The stretch begins within the notice (today counts)."""
    if run_start is None:
        return False
    return 0 <= (run_start - today).days <= notice_days


def rearmed(sent_ms: int | None, now_ms: int) -> bool:
    return sent_ms is None or now_ms - sent_ms >= REARM_DAYS * DAY_MS


def facts(threshold_f: float, days: int, run_start: _dt.date) -> str:
    stretch = "1 day" if days == 1 else f"{days} days in a row"
    return (f"Highs at or below {threshold_f:.0f}°F are forecast for "
            f"{stretch} from {run_start:%A, %B} {run_start.day}.")


def compose(h: HeadsUp, run_start: _dt.date) -> tuple[str, str]:
    """(title, body): the owner's wording, then the forecast's facts, so a
    reworded message can never lose the reason it was sent."""
    said = facts(h.threshold_f, h.days, run_start)
    return h.title, f"{h.message} {said}".strip()


def remember(row: dict[str, Any], entry: dict[str, Any]) -> None:
    hist = row.get("history")
    if not isinstance(hist, list):
        hist = []
    row["history"] = ([entry] + hist)[:HISTORY_KEEP]


# ───────────────────────── the forecast ─────────────────────────

async def fetch_highs(lat: float, lon: float) -> list[tuple[_dt.date, float | None]]:
    """Open-Meteo's 16 daily highs, °F, in the server's zone. Raises on a
    failed request: the caller retries sooner."""
    import httpx
    from .config import settings
    params = {
        "latitude": lat, "longitude": lon,
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
        "timezone": settings.timezone, "forecast_days": FORECAST_DAYS,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
        r.raise_for_status()
        body = r.json()
    return daily_highs(body.get("daily") or {})


# ───────────────────────── the tick ─────────────────────────

async def check(cfg, devices: list[dict[str, Any]], now_ms: int, deliver) -> None:
    """One monitor tick. Cheap on every tick but the one in six hours that
    reads the forecast. `deliver` is alerts._deliver (injected so the tests
    drive it without a channel)."""
    c = await load_config()
    live = [h for h in c.items if h.enabled]
    if not live:
        return
    st = await load_state()
    before = json.loads(json.dumps(st))
    looked_at = {h.id for h in live}
    if not _check_due(st, now_ms):
        return
    from . import alerts
    from .config import settings

    def held(at_ms: int) -> bool:
        return any(not h.muted for h in live) and alerts.in_quiet_hours(
            at_ms, settings.timezone, getattr(cfg, "quiet_start_min", None),
            getattr(cfg, "quiet_end_min", None))

    if held(now_ms):
        # A reminder decided during quiet hours would go out with its push
        # held, and it is sent once a season: look again when they end.
        return
    from . import forecast_snapshots as fs
    coords = fs.coords(devices)
    if coords is None:
        return
    try:
        highs = await fetch_highs(coords[0], coords[1])
    except Exception as e:
        log.warning("seasonal heads-up: forecast fetch failed (%s)", type(e).__name__)
        st["retryAtMs"] = now_ms + RETRY_AFTER_MS
        await _save_tick(before, st, looked_at)
        return
    if held(_clock_ms()):
        # Quiet hours began while the forecast was being read. The send
        # holds its push by the clock (alerts._deliver), not by this
        # tick's start, so the same hold applies here; nothing is saved
        # and the next tick stops at the gate above until they end.
        return
    st.pop("retryAtMs", None)
    today = ls.local_dt(now_ms).date()
    all_handled = True
    for h in live:
        row = _item_state(st, h.id)
        try:
            if not await _check_one(h, row, highs, today, now_ms, cfg, deliver):
                all_handled = False
        except Exception:
            all_handled = False
            log.exception("seasonal heads-up %s failed", h.id)
    if all_handled:
        st["checkedMs"] = now_ms
    else:
        # A send that failed is tried again soon, not in six hours.
        st["retryAtMs"] = now_ms + RETRY_AFTER_MS
    await _save_tick(before, st, looked_at)


def _clock_ms() -> int:
    return int(time.time() * 1000)


def _check_due(st: dict[str, Any], now_ms: int) -> bool:
    retry = ls.num(st.get("retryAtMs"))
    if retry is not None:
        # A clock set back must not strand the retry in the future.
        return now_ms >= retry or retry - now_ms > RETRY_AFTER_MS
    checked = ls.num(st.get("checkedMs"))
    return checked is None or now_ms - checked >= CHECK_EVERY_MS or checked > now_ms


async def _check_one(h: HeadsUp, row: dict[str, Any],
                     highs: list[tuple[_dt.date, float | None]],
                     today: _dt.date, now_ms: int, cfg, deliver) -> bool:
    """False only when a send was tried and not handled."""
    start = cold_run(highs, h.threshold_f, h.days, today)
    row["checkedMs"] = now_ms
    row["runStart"] = start.isoformat() if start else None
    if start is None or not due(start, today, h.notice_days):
        return True
    if not rearmed(ls.num(row.get("sentMs")), now_ms):
        return True
    title, body = compose(h, start)
    if h.muted:
        row["sentMs"] = now_ms
        remember(row, {"ts_ms": now_ms, "title": title, "body": body,
                       "muted": True, "test": False})
        log.info("seasonal heads-up %s due while silenced: %s", h.id, body)
        return True
    handled = await deliver(cfg, f"[Zasder Weather] {title}", body, title, body,
                            email_ok=h.email, kind="headsup", severity="watch",
                            route=f"headsup/{h.id}")
    if not handled:
        return False
    row["sentMs"] = now_ms
    remember(row, {"ts_ms": now_ms, "title": title, "body": body,
                   "muted": False, "test": False})
    log.info("seasonal heads-up %s sent: %s", h.id, body)
    return True


# ───────────────────────── what the app reads ─────────────────────────

def public_item(h: HeadsUp, row: dict[str, Any] | None) -> dict[str, Any]:
    """One heads-up as the app sees it: its settings plus what the watch
    last saw and sent."""
    row = row if isinstance(row, dict) else {}
    out = asdict(h)
    out["last_check_ms"] = _int_or_none(row.get("checkedMs"))
    start = row.get("runStart")
    out["run_start"] = start if isinstance(start, str) else None
    out["last_sent_ms"] = _int_or_none(row.get("sentMs"))
    hist = row.get("history")
    out["history"] = [e for e in hist if isinstance(e, dict)] if isinstance(hist, list) else []
    return out


def _int_or_none(v: Any) -> int | None:
    n = ls.num(v)
    return int(n) if n is not None else None


async def listing() -> dict[str, Any]:
    c = await load_config()
    st = await load_state()
    return {"items": [public_item(h, st.get(h.id)) for h in c.items],
            "max_items": MAX_ITEMS, "forecast_days": FORECAST_DAYS}


async def send_test(h: HeadsUp, cfg, now_ms: int, deliver,
                    outcome: dict[str, Any] | None = None) -> bool:
    """The reminder as it would read, with a stretch that starts
    `notice_days` from today, through the real channels. Recorded in the
    heads-up's history as a test; never counts as the season's send."""
    start = ls.local_dt(now_ms).date() + _dt.timedelta(days=h.notice_days)
    title, body = compose(h, start)
    title = f"{title} (test)"
    handled = await deliver(cfg, f"[Zasder Weather] {title}", body, title, body,
                            email_ok=h.email, kind="headsup", severity="watch",
                            route=f"headsup/{h.id}", quiet_hours_exempt=True,
                            outcome=outcome)
    if handled:
        # Read, changed and written under the lock the tick's save takes: a
        # copy read before the season's own send was saved put `sentMs` back
        # to unsent. A heads-up removed while its test went out stays gone.
        async with write_lock():
            if (await load_config()).find(h.id) is not None:
                st = await load_state()
                remember(_item_state(st, h.id), {
                    "ts_ms": now_ms, "title": title, "body": body,
                    "muted": False, "test": True})
                await save_state(st)
    return bool(handled)
