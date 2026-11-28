"""Pressure-only Weather Underground sync for the primary AcuRite station.

Unlike wu_import, this module never inserts observations or imports any
non-pressure field. It fills baromrelin only where the existing outdoor
observation is NULL, mirrors that value into data_json, and refreshes the
pressure columns in the affected daily rollup.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import math
import time
from datetime import date, datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo

import httpx

from . import db
from .config import settings

log = logging.getLogger("zasder.wu_pressure")

WU_BASE = "https://api.weather.com/v2/pws/history/all"
WU_STATION_ID = "KNJSOMER85"
OUTDOOR_MAC = "5D:5D:01:00:02:AD"
SYNC_INTERVAL_S = 300
PREVIOUS_DAY_INTERVAL_S = 3600
RETRY_429_SLEEP_S = 65
RETRY_TRANSPORT_SLEEP_S = 5

_task: asyncio.Task[None] | None = None
_run_lock: asyncio.Lock | None = None


def _timezone() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:
        log.warning("invalid TIMEZONE setting for WU pressure sync; using UTC")
        return ZoneInfo("UTC")


def _day_bounds_ms(day: date) -> tuple[int, int]:
    tz = _timezone()
    start = datetime.combine(day, dt_time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), dt_time.min, tzinfo=tz)
    return (int(start.timestamp() * 1000), int(end.timestamp() * 1000))


def _pressure_value(observation: dict) -> float | None:
    imperial = observation.get("imperial")
    if not isinstance(imperial, dict):
        return None

    def valid(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        return value if math.isfinite(value) and 20.0 <= value <= 35.0 else None

    high = valid(imperial.get("pressureMax"))
    low = valid(imperial.get("pressureMin"))
    if high is not None and low is not None:
        return (high + low) / 2.0
    return high if high is not None else low


def _pressure_samples(observations: list[dict]) -> list[tuple[int, float]]:
    samples = []
    for item in observations:
        if not isinstance(item, dict):
            continue
        epoch = item.get("epoch")
        if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
            continue
        epoch = float(epoch)
        if not math.isfinite(epoch) or epoch <= 0:
            continue
        epoch_ms = int(epoch if epoch > 10**12 else epoch * 1000)
        pressure = _pressure_value(item)
        if pressure is not None:
            samples.append((epoch_ms, pressure))
    samples.sort(key=lambda pair: pair[0])
    return samples


def _nearest_pressure(timestamp_ms: int,
                      samples: list[tuple[int, float]],
                      epochs: list[int]) -> float | None:
    """Nearest same-day WU sample; clamp to the first/last sample at edges."""
    if not samples:
        return None
    pos = bisect.bisect_left(epochs, timestamp_ms)
    if pos == 0:
        return samples[0][1]
    if pos == len(samples):
        return samples[-1][1]
    before, after = samples[pos - 1], samples[pos]
    return before[1] if timestamp_ms - before[0] <= after[0] - timestamp_ms else after[1]


async def _fetch_day(client: httpx.AsyncClient, day: date,
                     api_key: str) -> list[dict]:
    params = {
        "stationId": WU_STATION_ID,
        "date": day.strftime("%Y%m%d"),
        "format": "json",
        "units": "e",
        "numericPrecision": "decimal",
        "apiKey": api_key,
    }
    try:
        response = await client.get(WU_BASE, params=params)
    except httpx.TransportError:
        await asyncio.sleep(RETRY_TRANSPORT_SLEEP_S)
        try:
            response = await client.get(WU_BASE, params=params)
        except httpx.TransportError as exc:
            # Never log the exception text: httpx embeds the request URL,
            # and Weather Underground puts the API key in its query string.
            raise RuntimeError(f"WU transport error ({type(exc).__name__})") from None
    if response.status_code == 429:
        await asyncio.sleep(RETRY_429_SLEEP_S)
        response = await client.get(WU_BASE, params=params)
    if response.status_code in (204, 404):
        return []
    if response.status_code == 401:
        raise PermissionError("Weather Underground rejected WU_API_KEY (401)")
    response.raise_for_status()
    if not response.content:
        return []
    body = response.json()
    rows = body.get("observations") if isinstance(body, dict) else None
    return rows if isinstance(rows, list) else []


async def _merge_day(day: date, observations: list[dict]) -> int:
    """Fill missing outdoor pressure only; returns the number of rows changed."""
    samples = _pressure_samples(observations)
    if not samples:
        return 0
    epochs = [sample[0] for sample in samples]
    start_ms, end_ms = _day_bounds_ms(day)
    changed = 0

    async with db.connect() as conn:
        rows = await (await conn.execute(
            "SELECT dateutc_ms FROM observations "
            "WHERE mac = ? AND dateutc_ms >= ? AND dateutc_ms < ? "
            "AND baromrelin IS NULL ORDER BY dateutc_ms",
            (OUTDOOR_MAC, start_ms, end_ms),
        )).fetchall()
        updates = []
        for row in rows:
            timestamp_ms = int(row["dateutc_ms"])
            pressure = _nearest_pressure(timestamp_ms, samples, epochs)
            if pressure is not None:
                updates.append((pressure, pressure, OUTDOOR_MAC, timestamp_ms))

        if not updates:
            return 0

        await conn.execute("BEGIN IMMEDIATE")
        try:
            for values in updates:
                cursor = await conn.execute(
                    "UPDATE observations "
                    "SET baromrelin = ?, "
                    "data_json = json_set(data_json, '$.baromrelin', ?) "
                    "WHERE mac = ? AND dateutc_ms = ? AND baromrelin IS NULL",
                    values,
                )
                changed += max(0, cursor.rowcount)
            if changed and settings.insights:
                # Pressure is represented in daily_rollups, not hour_rollups.
                # Recompute just this station/day from the raw observations
                # so NULL-to-value enrichment cannot leave stale aggregates.
                aggregate = await (await conn.execute(
                    "SELECT MIN(baromrelin), MAX(baromrelin), "
                    "SUM(baromrelin), COUNT(baromrelin) "
                    "FROM observations WHERE mac = ? "
                    "AND dateutc_ms >= ? AND dateutc_ms < ?",
                    (OUTDOOR_MAC, start_ms, end_ms),
                )).fetchone()
                await conn.execute(
                    "UPDATE daily_rollups SET "
                    "baromrelin_min = ?, baromrelin_max = ?, "
                    "baromrelin_sum = ?, baromrelin_n = ? "
                    "WHERE mac = ? AND day = ?",
                    (aggregate[0], aggregate[1], aggregate[2], aggregate[3],
                     OUTDOOR_MAC, day.isoformat()),
                )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise

    if changed:
        db.invalidate_caches(OUTDOOR_MAC)
        log.info("WU pressure sync: filled %d outdoor row(s) for %s",
                 changed, day.isoformat())
    return changed


async def sync_day(day: date, client: httpx.AsyncClient | None = None) -> int:
    api_key = settings.wu_api_key
    if not api_key:
        return 0
    if client is not None:
        observations = await _fetch_day(client, day, api_key)
        return await _merge_day(day, observations)
    async with httpx.AsyncClient(timeout=30) as owned_client:
        observations = await _fetch_day(owned_client, day, api_key)
    return await _merge_day(day, observations)


async def _run_forever() -> None:
    global _run_lock
    if _run_lock is None:
        _run_lock = asyncio.Lock()
    previous_day_checked: date | None = None
    previous_day_check_s = 0.0
    startup_catchup_done = False
    while True:
        try:
            async with _run_lock:
                today = datetime.now(_timezone()).date()
                total = await sync_day(today)
                now_s = time.monotonic()
                if not startup_catchup_done:
                    # A restart after an outage catches up the most recent
                    # seven local calendar days; each day is one WU API call.
                    for days_back in range(1, 7):
                        total += await sync_day(today - timedelta(days=days_back))
                    startup_catchup_done = True
                    previous_day_checked = today
                    previous_day_check_s = now_s
                elif (previous_day_checked != today
                        or now_s - previous_day_check_s >= PREVIOUS_DAY_INTERVAL_S):
                    total += await sync_day(today - timedelta(days=1))
                    previous_day_checked = today
                    previous_day_check_s = now_s
                if total:
                    log.info("WU pressure sync pass complete: %d row(s) filled", total)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not include exception text; request exceptions can contain
            # the API key because the WU endpoint accepts it in the URL.
            log.error("WU pressure sync pass failed (%s)", type(exc).__name__)
        await asyncio.sleep(SYNC_INTERVAL_S)


async def start() -> None:
    """Start the periodic pressure-only job when WU_API_KEY is configured."""
    global _task
    if not settings.wu_api_key:
        log.info("WU pressure sync not started: WU_API_KEY is not configured")
        return
    if _task is None or _task.done():
        _task = asyncio.create_task(_run_forever(), name="wu-pressure-sync")
        log.info("WU pressure sync started (station %s, every %ss)",
                 WU_STATION_ID, SYNC_INTERVAL_S)


async def stop() -> None:
    """Cancel and await the task before the app's event loop closes."""
    global _task
    task = _task
    if task is None or task.done():
        _task = None
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        _task = None
