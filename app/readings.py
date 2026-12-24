"""A station's served reading and records (2.9).

Three things every reader of a station shares, whichever door it comes
through (/api/devices/{mac}/current and /records, the public pages, the
status page, the MCP tools):

  * the records cache: all-time / yearly / monthly / today records are a
    full per-MAC history scan, so they are computed once per 15 minutes
    per station, serialised per MAC, bounded, and warmed in the
    background for the pages that must not wait;
  * `fill_rain_periods`: the period buckets a source does not post, read
    from the rollups (an SDR sensor posts only a lifetime counter, a
    Tempest only hourly and daily);
  * what a read-only token does NOT see: the free-text location, the
    exact coordinates, and the poster's raw `_source` payload.

They lived in main.py until 2.9, reached by mcp.py through a function-
body `from . import main` (2.9 architecture review, backend A4). This
module imports db and config only and reads `config.settings` at call
time.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from . import config, db

log = logging.getLogger("api")


# ── the records cache ───────────────────────────────────────────────────
# Records are expensive (all-time window scans the full per-mac history) and
# barely change minute-to-minute, so cache per-mac for a while. Shared by the
# API endpoint and the public dashboard.
_RECORDS_CACHE: dict[str, tuple[float, dict]] = {}
_RECORDS_TTL_S = 900  # 15 min
_RECORDS_MAX_ENTRIES = 64          # far above any real device count
_RECORDS_LOCKS: dict[str, "asyncio.Lock"] = {}
# Strong refs to in-flight background warms (see _records_cached_or_warm).
_WARM_TASKS: set = set()


async def _warm_records(mac: str) -> dict:
    """Compute records for a device + refresh the cache.

    Serialized per MAC: the all-time window scans the full per-mac history, so
    a second caller must WAIT for the in-flight compute, not race it. The old
    dedupe short-circuited to `{}` when a warm was already running, which
    handed concurrent clients a 200 with an empty body (blank Records screen)
    whenever the status page had kicked off a background warm.
    """
    lock = _RECORDS_LOCKS.setdefault(mac, asyncio.Lock())
    async with lock:
        # A caller that queued behind the compute gets its fresh result.
        hit = _RECORDS_CACHE.get(mac)
        if hit and time.time() - hit[0] < _RECORDS_TTL_S:
            return hit[1]
        token = db.cache_token()
        data = await db.records(mac, config.settings.timezone)
        if db.cache_token_current(token):
            _RECORDS_CACHE[mac] = (time.time(), data)
            _prune_records_cache()
        return data


def _prune_records_cache() -> None:
    """Drop expired entries and bound the cache.

    `mac` is an unvalidated path param, so without this a token holder could
    request unlimited distinct MACs and each would leave a permanent entry
    (db.records happily returns an empty skeleton for an unknown device).
    """
    def _drop_lock(key: str) -> None:
        # Never evict a HELD lock: dropping it lets the next caller build a fresh
        # one and run a second concurrent compute for the same MAC, defeating the
        # serialization the lock exists for.
        lk = _RECORDS_LOCKS.get(key)
        if lk is not None and not lk.locked():
            del _RECORDS_LOCKS[key]

    now = time.time()
    for k, (ts, _) in list(_RECORDS_CACHE.items()):
        if now - ts >= _RECORDS_TTL_S:
            del _RECORDS_CACHE[k]
            _drop_lock(k)
    while len(_RECORDS_CACHE) > _RECORDS_MAX_ENTRIES:      # oldest-first
        oldest = min(_RECORDS_CACHE, key=lambda k: _RECORDS_CACHE[k][0])
        del _RECORDS_CACHE[oldest]
        _drop_lock(oldest)


async def _cached_records(mac: str) -> dict:
    """Fresh cached records, else compute synchronously. Used by the API
    endpoint (authenticated, infrequent — OK to wait for a cold compute)."""
    hit = _RECORDS_CACHE.get(mac)
    if hit and time.time() - hit[0] < _RECORDS_TTL_S:
        return hit[1]
    return await _warm_records(mac)


def _records_cached_or_warm(mac: str) -> dict | None:
    """NON-blocking: fresh cached records, else spawn a background warm and
    return None. Keeps the status-page render off the full-history scan."""
    hit = _RECORDS_CACHE.get(mac)
    if hit and time.time() - hit[0] < _RECORDS_TTL_S:
        return hit[1]
    lock = _RECORDS_LOCKS.get(mac)
    if lock is None or not lock.locked():
        # Hold a strong reference: a bare create_task can be garbage-collected
        # mid-flight, and without a done-callback any failure (e.g. "database
        # is locked" during maintenance) surfaces only as a GC-time warning and
        # the records strip silently never appears.
        t = asyncio.create_task(_warm_records(mac))
        _WARM_TASKS.add(t)
        t.add_done_callback(_warm_task_done)
    return None


def _warm_task_done(t: "asyncio.Task") -> None:
    _WARM_TASKS.discard(t)
    if not t.cancelled() and t.exception() is not None:
        log.warning("records warm failed: %s", t.exception())


# ── the status page's row counts ────────────────────────────────────────
# Row counts for the status page: cosmetic inventory stats that cost real
# I/O (COUNT(*) over a 300k-row mac walks cold index pages every request —
# each request opens a fresh SQLite connection, so the page cache never
# warms). Stale-while-refresh: past the TTL the OLD count is served
# instantly and one background task recounts; only a mac never counted
# blocks. Reset by the test fixture like its dashboard sibling.
_OBS_COUNT_CACHE: dict[str, tuple[float, int]] = {}


_OBS_COUNT_TTL_S = 600


# One in-flight recount per station (R18 finding 7): the set this replaced
# only kept tasks alive, so every anonymous hit past the TTL spawned its
# own COUNT(*) — 25 simultaneous refreshes made 25 six-second scans of the
# same station. Keyed by mac; a station whose recount is still running
# gets the stale value and no new task. Reaped at shutdown with the rest.
_OBS_COUNT_TASKS: dict[str, asyncio.Task] = {}


async def _cached_observation_count(mac: str) -> int:
    now = time.time()
    hit = _OBS_COUNT_CACHE.get(mac)
    if hit is not None and now - hit[0] < _OBS_COUNT_TTL_S:
        return hit[1]
    if hit is not None:
        running = _OBS_COUNT_TASKS.get(mac)
        if running is None or running.done():
            async def _recount() -> None:
                try:
                    token = db.cache_token()
                    n = await db.observation_count(mac)
                    if db.cache_token_current(token):
                        _OBS_COUNT_CACHE[mac] = (time.time(), n)
                except Exception:
                    log.exception("count refresh failed for %s", mac)
            task = asyncio.create_task(_recount())
            _OBS_COUNT_TASKS[mac] = task
            task.add_done_callback(
                lambda t, m=mac: _OBS_COUNT_TASKS.pop(m, None)
                if _OBS_COUNT_TASKS.get(m) is t else None)
        return hit[1]
    token = db.cache_token()
    n = await db.observation_count(mac)
    if db.cache_token_current(token):
        _OBS_COUNT_CACHE[mac] = (time.time(), n)
    return n


def forget_records(mac: str | None = None) -> None:
    """The per-station entry goes with a deleted device (R25-10): a MAC
    re-added within the TTL must not be served the old station's records.
    No MAC: every entry, for a restored database."""
    if mac is None:
        _RECORDS_CACHE.clear()
    else:
        _RECORDS_CACHE.pop(mac, None)


def forget_counts(mac: str | None = None) -> None:
    """The row count goes with a deleted device (Greptile, PR #50); no
    MAC, every count, for a restored database."""
    if mac is None:
        _OBS_COUNT_CACHE.clear()
    else:
        _OBS_COUNT_CACHE.pop(mac, None)


def background_tasks() -> list["asyncio.Task"]:
    """The in-flight records warms and station recounts, for the
    lifespan's shutdown reaper."""
    return [*_WARM_TASKS, *_OBS_COUNT_TASKS.values()]


# ── the served reading ──────────────────────────────────────────────────

async def fill_rain_periods(mac: str, obs: dict[str, Any]) -> None:
    """Rain rollup enrichment: fill period totals the source doesn't post.
    SDR posts only yearlyrainin (2.3: the day, week, month and year are
    read from daily_rollups when the ledger can answer them, the counter
    differenced at the boundary otherwise — see db.rain_rollups), the
    Tempest posts only hourly+daily (summed per-day, rain_rollups tier 3 —
    before that tier, the old yearlyrainin-only gate here meant a Tempest
    dashboard simply had no week/month/year). AWN-sourced rows ship every
    bucket pre-computed and the fill-only-None leaves them untouched. Gated
    on SOME rain counter being present: a station with no rain sensor at
    all must stay absent everywhere, not gain zeros. Shared by /current and
    the public dashboard's rain-periods board."""
    has_rain_counter = any(obs.get(k) is not None for k in
                           ("yearlyrainin", "monthlyrainin", "dailyrainin"))
    if not has_rain_counter or not any(
        obs.get(k) is None for k in
        ("dailyrainin", "hourlyrainin", "weeklyrainin", "monthlyrainin",
         "yearlyrainin")
    ):
        return
    # A source that posts ONLY a yearly counter — no daily, no monthly — is
    # an SDR/LilyGO sensor, and that counter is the sensor's LIFETIME total
    # (a WH24 read 18.47" in a 1.6" year). Decided before the fill below
    # adds the buckets the source lacks. Every other shape (AWN, Davis,
    # Ecowitt, Tempest) posts a yearly that resets on Jan 1 or none at all.
    lifetime_counter = (obs.get("yearlyrainin") is not None
                        and obs.get("monthlyrainin") is None
                        and obs.get("dailyrainin") is None)
    try:
        rollups = await db.rain_rollups(mac, config.settings.timezone)
    except Exception as e:
        log.warning("rain_rollups failed for %s: %s", mac, e)
        rollups = {}
    for k, v in (("dailyrainin",   rollups.get("daily_in")),
                  ("hourlyrainin",  rollups.get("hourly_in")),
                  ("weeklyrainin",  rollups.get("weekly_in")),
                  ("monthlyrainin", rollups.get("monthly_in")),
                  ("yearlyrainin",  rollups.get("yearly_in"))):
        if obs.get(k) is None and v is not None:
            obs[k] = v
    # Lifetime counter: the YEAR bucket becomes the counter differenced
    # against Jan 1 (or the first reading on file), and the raw counter
    # moves to `totalrainin` — Ambient's own name for a lifetime total —
    # so nothing is lost and a reader can tell the two apart. Read-side
    # only: the 2026-08-11 ingest offset rewrote stored history and broke
    # rollups and records; this touches the served dict and nothing else.
    #
    # Also when the ledger has no year to give (it raised, or cannot reach
    # back): the counter still moves out, and the year is absent rather
    # than the lifetime total under the year's name (CodeRabbit, PR #161).
    if lifetime_counter:
        obs["totalrainin"] = obs["yearlyrainin"]
        obs["yearlyrainin"] = rollups.get("yearly_in")


# ── what a read-only token sees ─────────────────────────────────────────

def strip_device_pii(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coarsen the operator's home location for read-only tokens.

    `location` is a free-text label that routinely names a house — dropped
    entirely, same as always. Coordinates used to be dropped too, which
    silently broke every coords-driven feature on shared installs: the sun
    dial and the NWS weather alerts are computed client-side from station
    coords, so guests got neither (Volney, 2026-08-23 — read-only installs
    should match the owner wherever the difference isn't a secret). Since
    1.7 coords are ROUNDED to one decimal (~11 km, town scale — the same
    granularity the public dashboard's location label already publishes),
    which keeps sunrise within a minute and the NWS zone correct while
    still hiding the address."""
    out = []
    for d in devices:
        info = {k: v for k, v in (d.get("info") or {}).items()
                if k not in ("coords", "location")}
        coords = ((d.get("info") or {}).get("coords") or {}).get("coords") or {}
        try:
            lat, lon = float(coords["lat"]), float(coords["lon"])
            info["coords"] = {"coords": {"lat": round(lat, 1),
                                         "lon": round(lon, 1)}}
        except (KeyError, TypeError, ValueError):
            pass
        out.append({**d, "location": None, "info": info})
    return out


def strip_observation_pii(obs: dict[str, Any]) -> dict[str, Any]:
    """The reading for a read-only token. `_source` is the poster's own
    payload kept verbatim, and for a cloud-polled station (Tempest,
    AirGradient) it carries the station's name and exact coordinates —
    the fields strip_device_pii hides on /api/devices. The apps never
    read it; it exists for the owner's debugging (CodeRabbit, PR #36)."""
    return {k: v for k, v in obs.items() if k != "_source"}


def _reset_for_tests() -> None:
    """Tests: forget the records cache, its per-MAC locks (loop-bound) and
    the in-flight warms."""
    _RECORDS_CACHE.clear()
    _RECORDS_LOCKS.clear()
    _WARM_TASKS.clear()
    _OBS_COUNT_CACHE.clear()
    _OBS_COUNT_TASKS.clear()
