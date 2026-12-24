"""The Weather Company (TWC) forecast source.

The free WU PWS-owner API key unlocks exactly one forecast product —
`v3/wx/forecast/daily/5day` (verified live: 3day/7day/10day/hourly all
401 on a PWS key). This module fetches it and transforms the response
into the OPEN-METEO shape the app already parses, so choosing TWC in the
app changes the data source without touching the client's decoder.

Design rules (user decisions, 2026-08-12):
- 5 honest TWC days — never splice Open-Meteo days 6-7 onto the end;
  mixed-forecaster seams read as breakage.
- The caller (main.get_forecast) falls back to Open-Meteo on ANY failure
  here — WU deactivates keys when a station stops uploading, and WU has
  outages; the forecast strip must always work. The stored preference is
  never auto-flipped; TWC is retried on the next refresh.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import time
from typing import Any

import httpx
from .coerce import finite_number

log = logging.getLogger("zasder.forecast_twc")

TWC_URL = "https://api.weather.com/v3/wx/forecast/daily/5day"

# TWC iconCode (0..47) → WMO weather_code (what the app's icon mapper
# reads). Approximate by weather family; unknown codes fall back to 3
# (overcast) — a bland icon beats a crash or a blank.
_ICON_TO_WMO = {
    0: 95, 1: 95, 2: 95, 3: 95, 4: 95,            # tornado/storms
    5: 68, 6: 68, 7: 71,                          # rain+snow mixes
    8: 56, 9: 51, 10: 66,                         # freezing drizzle/drizzle/freezing rain
    11: 80, 12: 63,                               # showers / rain
    13: 71, 14: 73, 15: 73, 16: 75,               # snow flurries → heavy snow
    17: 96, 18: 67, 35: 96,                       # hail / sleet / rain+hail
    19: 45, 20: 45, 21: 45, 22: 45,               # dust/fog/haze/smoke
    23: 2, 24: 2, 25: 2,                          # windy/frigid → fair-ish
    26: 3, 27: 3, 28: 3,                          # cloudy
    29: 2, 30: 2,                                 # partly cloudy
    31: 0, 32: 0,                                 # clear / sunny
    33: 1, 34: 1,                                 # fair
    36: 0,                                        # hot → clear sky
    37: 95, 38: 95, 47: 95,                       # thunderstorms
    39: 80, 40: 63, 45: 80,                       # scattered showers / rain
    41: 71, 42: 73, 43: 75, 46: 71,               # snow showers → heavy
    44: 3,                                        # not available
}


def transform(twc: dict[str, Any]) -> dict[str, Any]:
    """TWC 5-day JSON → Open-Meteo-shaped response (+ source marker)."""
    times = twc.get("validTimeLocal") or []
    n = len(times)
    cal_max = twc.get("calendarDayTemperatureMax") or []
    cal_min = twc.get("calendarDayTemperatureMin") or []
    alt_max = twc.get("temperatureMax") or []
    alt_min = twc.get("temperatureMin") or []
    dp = twc.get("daypart") or [{}]
    dp0 = dp[0] if isinstance(dp, list) and dp else {}
    dp_precip = dp0.get("precipChance") or []
    dp_wind = dp0.get("windSpeed") or []
    dp_dir = dp0.get("windDirection") or []
    dp_icon = dp0.get("iconCode") or []
    # Liquid precipitation per daypart, inches under units=e (2.6: the
    # snapshot archive scores rain calls, and TWC's are archived now).
    dp_qpf = dp0.get("qpf") or []
    # The written forecast, which we already download and used to discard
    # (Doren's request, 2026-08-16). `narrative` is the prose and
    # `daypartName` is its own heading — and TWC advances that heading itself
    # ("Today"/"Tonight"/"Tomorrow"/"Tomorrow night"), so the app does not
    # need sunset arithmetic to know which half it is showing.
    dp_narrative = dp0.get("narrative") or []
    dp_name = dp0.get("daypartName") or []

    def at(arr: list, i: int) -> Any:
        return arr[i] if i < len(arr) else None

    days: dict[str, list] = {k: [] for k in (
        "time", "weather_code", "temperature_2m_max", "temperature_2m_min",
        "precipitation_probability_max", "precipitation_sum",
        "wind_speed_10m_max", "wind_direction_10m_dominant")}

    for i in range(n):
        t = times[i]
        days["time"].append(t[:10] if isinstance(t, str) else None)
        # Day-0's calendar max goes null after mid-afternoon (the "day" part
        # is over); the plain temperatureMax still carries a value.
        hi = finite_number(at(cal_max, i))
        if hi is None:
            hi = finite_number(at(alt_max, i))
        lo = finite_number(at(cal_min, i))
        if lo is None:
            lo = finite_number(at(alt_min, i))
        days["temperature_2m_max"].append(hi)
        days["temperature_2m_min"].append(lo)
        # Dayparts interleave day/night (2 per calendar day); either half can
        # be null (day-0 evening). Take the worst precip chance, the peak
        # wind, and prefer the daytime icon/direction.
        d_idx, n_idx = 2 * i, 2 * i + 1
        chances = [c for c in (finite_number(at(dp_precip, d_idx)), finite_number(at(dp_precip, n_idx)))
                   if c is not None]
        days["precipitation_probability_max"].append(
            int(max(chances)) if chances else None)
        # Day and night halves ADD (two 12 h amounts); a day with neither
        # stays None rather than claiming a dry day the feed never called.
        amounts = [q for q in (finite_number(at(dp_qpf, d_idx)), finite_number(at(dp_qpf, n_idx)))
                   if q is not None]
        days["precipitation_sum"].append(round(sum(amounts), 3) if amounts else None)
        winds = [w for w in (finite_number(at(dp_wind, d_idx)), finite_number(at(dp_wind, n_idx)))
                 if w is not None]
        days["wind_speed_10m_max"].append(max(winds) if winds else None)
        wdir = finite_number(at(dp_dir, d_idx))
        if wdir is None:
            wdir = finite_number(at(dp_dir, n_idx))
        days["wind_direction_10m_dominant"].append(wdir)
        icon = at(dp_icon, d_idx)
        if icon is None:
            icon = at(dp_icon, n_idx)
        days["weather_code"].append(
            _ICON_TO_WMO.get(int(icon), 3) if isinstance(icon, (int, float)) else 3)

    if not days["time"]:
        # A 200 with an empty/malformed payload ({} transforms into
        # valid-shaped all-empty arrays) must not count as a successful TWC
        # forecast — the iOS strip would render blank instead of falling
        # back. Raising here routes the caller's blanket except to the
        # marked Open-Meteo fallback ("the strip must always work").
        raise ValueError("TWC returned no daily forecast")

    # Dayparts, in TWC's own order, as a flat sequence rather than folded into
    # `days` — they are twice as many as the days and the first one expires at
    # mid-afternoon, so index 0 is simply "the half we are in now". Nulls are
    # dropped rather than kept as placeholders, which is what makes that true.
    # Each entry says WHICH DAY it belongs to (2.3, Doren: tapping a day in
    # the strip should reveal that day's written forecast). The daypart
    # arrays interleave day/night two per calendar day, so the index BEFORE
    # the nulls are dropped is what carries that — after the drop it is
    # gone, which is exactly why this loop replaced the comprehension.
    #
    # The day is sent as a DATE rather than an index because the app drops
    # individual malformed days from the strip; an index would then point
    # at the wrong cell, while a date still matches the right one or
    # matches nothing.
    narrative = []
    for i, (name, text) in enumerate(zip(dp_name, dp_narrative)):
        if not (isinstance(name, str) and isinstance(text, str) and text.strip()):
            continue
        day_i = i // 2
        t = times[day_i] if day_i < len(times) else None
        entry = {"name": name, "text": text, "night": i % 2 == 1}
        if isinstance(t, str):
            entry["date"] = t[:10]
        narrative.append(entry)
    return {"daily": days, "timezone": None, "source": "twc",
            "narrative": narrative}


# A PWS key allows about 1,500 calls a day and 30 a minute, shared by every
# WU endpoint. Each app asks for the forecast about every 70 s, so one
# device alone used ~1,240 a day, and with a second device, the morning
# report and the snapshots, Doren's key came back "401 API key is
# throttled" and his forecast fell back to Open-Meteo (2026-12-15).
# The 5-day forecast changes a few times an hour at most, so one answer
# per place per FRESH_S serves every caller; after a failure the key rests
# for COOLDOWN_S so a throttled key can recover instead of being re-hit
# every minute.
FRESH_S = 900.0
COOLDOWN_S = 600.0
# A server serves a handful of places; the cap only stops a caller cycling
# coordinates from growing the table without end (CodeRabbit, PR #178).
MAX_SLOTS = 64
_CACHE: dict[tuple[float, float, str], tuple[float, dict[str, Any]]] = {}
# key digest -> (rest until, HTTP status of the failure or 0)
_COOLDOWN: dict[str, tuple[float, int]] = {}
# One upstream call per slot at a time: a second caller waits for the
# first answer instead of spending another call. Built lazily (an
# asyncio.Lock binds to its first loop).
_LOCKS: dict[tuple[float, float, str], asyncio.Lock] = {}
# Callers holding or waiting on each slot's lock: a lock is dropped only
# when nobody is on it, or a waiter woken after a cancelled holder could
# find a fresh lock and a second caller beside it (CodeRabbit, PR #178).
_USERS: dict[tuple[float, float, str], int] = {}
# Its own name so tests can move this clock without moving asyncio's.
_now = time.monotonic


class CoolingDown(Exception):
    """TWC failed a moment ago for this key; not asked again yet. `status`
    is the HTTP status of that failure (0 for a timeout or a bad payload),
    so a caller that treats 401/403 as a refused key still sees one
    (forecast_snapshots; CodeRabbit, PR #178)."""

    def __init__(self, status: int = 0) -> None:
        super().__init__(status)
        self.status = status


def _key_id(api_key: str) -> str:
    # The cache keys on a digest, so no repr of the tables shows the key.
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def _prune(now: float) -> None:
    for slot in [k for k, (exp, _) in _CACHE.items() if exp <= now]:
        del _CACHE[slot]
    for kid in [k for k, (until, _) in _COOLDOWN.items() if until <= now]:
        del _COOLDOWN[kid]
    while len(_CACHE) >= MAX_SLOTS:
        del _CACHE[min(_CACHE, key=lambda k: _CACHE[k][0])]
    for slot in [k for k in _LOCKS
                 if k not in _CACHE and not _USERS.get(k)]:
        del _LOCKS[slot]


def _cached(slot: tuple[float, float, str], kid: str) -> dict[str, Any] | None:
    now = _now()
    hit = _CACHE.get(slot)
    if hit is not None and hit[0] > now:
        return copy.deepcopy(hit[1])
    rest = _COOLDOWN.get(kid)
    if rest is not None and rest[0] > now:
        raise CoolingDown(rest[1])
    return None


async def fetch(lat: float, lon: float, api_key: str) -> dict[str, Any]:
    """Fetch + transform, served from a short cache. Raises on any upstream
    problem — the caller owns the Open-Meteo fallback. The key travels as a
    query parameter, so error messages must never include the URL."""
    kid = _key_id(api_key)
    slot = (round(lat, 2), round(lon, 2), kid)
    body = _cached(slot, kid)
    if body is not None:
        return body
    lock = _LOCKS.setdefault(slot, asyncio.Lock())
    _USERS[slot] = _USERS.get(slot, 0) + 1
    try:
        return await _fetch_locked(lock, slot, kid, lat, lon, api_key)
    finally:
        left = _USERS.get(slot, 1) - 1
        if left:
            _USERS[slot] = left
        else:
            _USERS.pop(slot, None)


async def _fetch_locked(lock: asyncio.Lock, slot: tuple[float, float, str],
                        kid: str, lat: float, lon: float,
                        api_key: str) -> dict[str, Any]:
    async with lock:
        # A caller that waited here finds the first caller's answer.
        body = _cached(slot, kid)
        if body is not None:
            return body
        # The rest this request may clear on success: only one that was
        # already over when it started, never one a newer failure for the
        # same key set while it was in flight (CodeRabbit, PR #178).
        seen = _COOLDOWN.get(kid)
        try:
            body = await _fetch_upstream(lat, lon, api_key)
        except Exception as e:
            status = (e.response.status_code
                      if isinstance(e, httpx.HTTPStatusError)
                      and e.response is not None else 0)
            _prune(_now())
            _COOLDOWN[kid] = (_now() + COOLDOWN_S, status)
            # Logged once here, where the rest starts, whoever asked: the
            # type and status only, never the exception (its URL carries
            # the key).
            log.warning("TWC forecast failed (%s%s); not asking again for "
                        "%d min", type(e).__name__,
                        f" HTTP {status}" if status else "",
                        int(COOLDOWN_S // 60))
            raise
        if _COOLDOWN.get(kid) is seen:
            _COOLDOWN.pop(kid, None)
        _prune(_now())
        _CACHE[slot] = (_now() + FRESH_S, body)
        return copy.deepcopy(body)


async def _fetch_upstream(lat: float, lon: float, api_key: str) -> dict[str, Any]:
    params = {"geocode": f"{lat},{lon}", "format": "json", "units": "e",
              "language": "en-US", "apiKey": api_key}
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(TWC_URL, params=params)
        r.raise_for_status()
        return transform(r.json())


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    _CACHE.clear()
    _COOLDOWN.clear()
    _LOCKS.clear()
    _USERS.clear()
