"""Rain-START nowcast (1.7) — the front half of the storm story.

The storm summary reports the trailing edge; this warns about the leading
one: "rain expected around 7:40 PM". The prediction is NOT ours — Open-Meteo's
free, keyless `minutely_15` endpoint serves 15-minute precipitation from
HRRR-class models; this module just polls it for the primary station's
coordinates and turns the first wet bucket into one alert through the
existing channels. The station's own gauge then ground-truths the event
(and the storm summary closes it), which is the part no consumer app has.

Design guards:
- OFF unless cfg.rain_start (alert_prefs.rain_start DB-over-env, default
  env RAIN_START_ALERTS=0) — a self-hosted box must opt into new outbound
  polling.
- One nowcast per SERVER, for the first device with coordinates (multiple
  stations in one yard would otherwise alert once each for the same sky).
- Poll at most every POLL_INTERVAL_S regardless of the monitor's tick rate.
- Edge-triggered with a cooldown, state in server_kv so a restart doesn't
  re-alert mid-event.
- "Not already raining" gate uses hourlyrainin ONLY as a suppressor —
  NEVER as onset detection (the storm-summary lesson: it's the trailing
  60-minute accumulation, defined once beside FIELD_LABELS in alerts.py). Worst case a wet trailing hour suppresses a warning about
  rain the user can already hear.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import db
from . import config

log = logging.getLogger("nowcast")

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
POLL_INTERVAL_S = 600           # ask Open-Meteo at most every 10 min
LEAD_MAX_MIN = 60               # alert only for rain starting within the hour
RAIN_MM_MIN = 0.15              # a 15-min bucket under this is drizzle-noise
COOLDOWN_S = 3 * 3600           # one alert per event, re-arm after 3h
DRY_GATE_IN = 0.02              # trailing-hour accumulation that counts as wet

_KV_STATE = "nowcast.state"     # {"alerted_at_ms", "start_ms", "total_in",
                                #  "ended_ms" once the card was ended}
# The countdown card lives this long past the predicted onset, then the
# server ENDS it explicitly (2.0.1). The start push also carries a
# dismissal-date, but ActivityKit honours that field only on `end`
# events: a start-only card outlived its hour by up to iOS's 8-hour cap
# (2026-09-03: a 7:35 PM "rain around 8:30" card was still on the Lock
# Screen at 1:30 AM).
ACTIVITY_LIFETIME_MS = 60 * 60_000

# Module-scope throttle; per-process on purpose (a restart just polls once
# more, which is harmless — the kv state is what prevents duplicate alerts).
_next_poll_ms: int = 0


def _reset_for_tests() -> None:
    global _next_poll_ms
    _next_poll_ms = 0


async def fetch_minutely(lat: float, lon: float) -> list[tuple[int, float]] | None:
    """(epoch_ms, mm) per 15-min bucket for the next ~4h, or None on any
    failure — the nowcast is best-effort and must never take the alert
    monitor down with it."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(OPEN_METEO, params={
                "latitude": round(lat, 3), "longitude": round(lon, 3),
                "minutely_15": "precipitation",
                "forecast_minutely_15": 16,
                "timezone": "UTC",
            })
            r.raise_for_status()
            body = r.json()
    except Exception as e:
        log.warning("nowcast fetch failed: %s", e)
        return None
    block = body.get("minutely_15") or {}
    times = block.get("time") or []
    precip = block.get("precipitation") or []
    out: list[tuple[int, float]] = []
    for t, p in zip(times, precip):
        if p is None:
            continue
        try:
            ms = int(datetime.fromisoformat(t).replace(
                tzinfo=timezone.utc).timestamp() * 1000)
            out.append((ms, float(p)))
        except (ValueError, TypeError):
            continue
    return out


def first_wet_bucket(series: list[tuple[int, float]], now_ms: int,
                     lead_max_min: int = LEAD_MAX_MIN,
                     rain_mm_min: float = RAIN_MM_MIN) -> tuple[int, float] | None:
    """(start_ms, total_mm_next_2h) for the first meaningful wet bucket
    within the lead window, else None. Buckets already in the past are
    ignored (the API returns the current quarter-hour too)."""
    horizon = now_ms + lead_max_min * 60_000
    for i, (ms, mm) in enumerate(series):
        if ms + 15 * 60_000 <= now_ms:      # bucket fully in the past
            continue
        if ms > horizon:
            break
        if mm >= rain_mm_min:
            total = sum(p for t, p in series[i:] if t < ms + 2 * 3600_000)
            return ms, total
    return None


def build_message(name: str, start_ms: int, total_mm_2h: float,
                  tz_name: str, now_ms: int | None = None) -> tuple[str, str]:
    """The push. A bucket that has already begun (the API returns the
    current quarter-hour, and a poll can land six minutes into it) is
    "starting now", never a clock time that has passed: Doren, 2026-11-12,
    read "Rain expected around 11:30 AM" at 11:36 and asked whether it was
    delivered late. It was not; it was worded for a time that was gone."""
    inches = total_mm_2h / 25.4
    if now_ms is not None and start_ms <= now_ms:
        title = "Rain starting now"
        body = (f"{name}: the forecast shows rain starting about now "
                f"(~{inches:.2f} in over the next two hours, Open-Meteo "
                f"15-minute model). Your station will confirm when it arrives.")
        return title, body
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    local = datetime.fromtimestamp(start_ms / 1000, tz)
    when = local.strftime("%-I:%M %p") if hasattr(local, "strftime") else str(local)
    title = f"Rain expected around {when}"
    body = (f"{name}: the forecast shows rain starting around {when} "
            f"(~{inches:.2f} in over the following two hours, Open-Meteo "
            f"15-minute model). Your station will confirm when it arrives.")
    return title, body


async def _storm_open(devices: list[dict[str, Any]]) -> bool:
    """True when any weather station on this server has a storm episode
    open: the rain the card promised has arrived (or the user pressed the
    storm-watch button), and the Storm Watch card takes over."""
    for d in devices:
        if db.is_air_monitor_device(d):
            continue
        mac = d.get("mac")
        if not mac:
            continue
        st = await db.get_storm_state(mac)
        if st and st.get("started_ms") is not None:
            return True
    return False


async def end_activity_if_due(devices: list[dict[str, Any]],
                              now_ms: int, *, force: bool = False) -> bool:
    """End the rain-start Live Activity once it is due: the predicted onset
    is ACTIVITY_LIFETIME_MS old, or a storm episode opened. Silent (the
    rain either came, which the storm watch announces, or it did not, which
    is not news). One attempt, then stamped, like every other Live Activity
    push: a transport failure must not retry every tick, and iOS ends the
    card itself at eight hours regardless. Runs BEFORE the poll throttle so
    a throttled tick still ends a due card. Returns True when it ended one."""
    state = await _get_state()
    start_ms = int(state.get("start_ms") or 0)
    if not start_ms or state.get("ended_ms"):
        return False
    if (not force and now_ms < start_ms + ACTIVITY_LIFETIME_MS
            and not await _storm_open(devices)):
        return False
    try:
        from . import apns
        payload = apns.build_live_activity_update(
            {"startMs": start_ms,
             "totalIn": float(state.get("total_in") or 0.0)},
            now_s=now_ms // 1000, event="end", dismiss_s=now_ms // 1000)
        res = await apns.send_live_activity_update(
            "rain", payload, "Rain watch ended", "the countdown is over")
        if res.get("sent"):
            log.info("rain-start live activity ended on %d device(s)",
                     res["sent"])
    except Exception as e:  # noqa: BLE001 — best-effort by contract
        log.warning("rain-start live activity end failed: %s", e)
    state["ended_ms"] = now_ms
    await db.set_kv(_KV_STATE, json.dumps(state))
    return True


async def _get_state() -> dict[str, Any]:
    raw = await db.get_kv(_KV_STATE)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {}


async def upcoming(now_ms: int, enabled: bool = True) -> dict[str, Any] | None:
    """The rain the nowcast currently expects, for the dashboard's "next
    few hours" line (2.5, C12): the start and the expected total, while
    the start is still ahead or under an hour past. None otherwise,
    including when the nowcast is switched off (it then never writes)."""
    if not enabled:
        return None   # R25-12: a stored prediction from before it was switched off
    state = await _get_state()
    start = int(state.get("start_ms") or 0)
    if not start or state.get("ended_ms") or now_ms > start + ACTIVITY_LIFETIME_MS:
        return None
    total = state.get("total_in")
    return {"start_ms": start,
            "total_in": float(total) if isinstance(total, (int, float)) else None}


async def check(cfg, devices: list[dict[str, Any]], now_ms: int,
                deliver) -> None:
    """One monitor-tick entry point. `deliver` is alerts._deliver, passed in
    to keep this module import-cycle-free and trivially testable."""
    global _next_poll_ms
    if not getattr(cfg, "rain_start", False):
        # Switched off: a countdown already on the Lock Screen ends now
        # rather than running out its hour for a watch the owner stopped
        # (R25-12, the 2.5 detailed review).
        await end_activity_if_due(devices, now_ms, force=True)
        return
    # A live countdown card ends on its own schedule, whatever this
    # tick decides about polling.
    await end_activity_if_due(devices, now_ms)
    if now_ms < _next_poll_ms:
        return
    # First device with coordinates = the nowcast location (one sky per
    # server). Stations without coords never nowcast.
    target = None
    for d in devices:
        if db.is_air_monitor_device(d):
            continue
        info = d.get("info") or {}
        coords = (info.get("coords") or {}).get("coords") or {}
        lat, lon = coords.get("lat"), coords.get("lon")
        if lat is not None and lon is not None:
            target = (d, float(lat), float(lon))
            break
    if target is None:
        return
    _next_poll_ms = now_ms + POLL_INTERVAL_S * 1000
    d, lat, lon = target

    # Suppressor only, never detection: a wet trailing hour means the user
    # doesn't need a forecast to know it's raining.
    last = d.get("lastData") or {}
    try:
        hourly = float(last.get("hourlyrainin") or 0.0)
    except (TypeError, ValueError):
        hourly = 0.0
    if hourly > DRY_GATE_IN:
        return
    # The gauge has already confirmed it (a storm episode is open, which
    # the storm watch opened on the first tips, under the dry gate's
    # 0.02 in): the Storm Watch card is the story now and a forecast of
    # rain that is falling is noise. Doren, 2026-11-12: a "rain expected"
    # push landed with his storm watch sixteen minutes old and 0.01 in on
    # the gauge. Checked AFTER the throttle stamp on purpose, so a storm
    # does not make the nowcast poll Open-Meteo every tick.
    if await _storm_open(devices):
        return

    series = await fetch_minutely(lat, lon)
    if not series:
        return
    hit = first_wet_bucket(series, now_ms)
    if hit is None:
        return
    start_ms, total_mm = hit

    state = await _get_state()
    alerted_at = int(state.get("alerted_at_ms") or 0)
    prev_start = int(state.get("start_ms") or 0)
    # One alert per event: inside the cooldown, or the same predicted onset
    # sliding around by a bucket or two, stays silent.
    if now_ms - alerted_at < COOLDOWN_S * 1000:
        return
    if prev_start and abs(start_ms - prev_start) < 45 * 60_000:
        return

    # Asked again at the point of sending: the storm-watch button opens an
    # episode from a request, outside the monitor tick, so one can open
    # while the forecast above is being fetched (CodeRabbit, PR #154).
    # This narrows the window to the lines below; it cannot close it.
    if await _storm_open(devices):
        return

    name = d.get("name") or d.get("mac") or "Your station"
    title, body = build_message(name, start_ms, total_mm, config.settings.timezone, now_ms=now_ms)
    if await deliver(cfg, f"[Zasder Weather] {title}", body, title, body,
                     email_ok=cfg.email_scope == "all"):
        await db.set_kv(_KV_STATE, json.dumps(
            {"alerted_at_ms": now_ms, "start_ms": start_ms,
             "total_in": round(total_mm / 25.4, 2)}))
        log.info("rain-start alert sent: %s (+%.1f min)",
                 name, (start_ms - now_ms) / 60000)
        # Phase 2 (1.7): the same event also starts a Live Activity on any
        # phone that registered a push-to-start token — a lock-screen
        # countdown to the onset. The countdown is client-rendered from
        # startMs and staleness greys it out shortly after onset; the
        # dismissal-date below is NOT honoured on a start event, so
        # end_activity_if_due sends the real end (2.0.1). Rides
        # INSIDE the delivered-branch on purpose — the plain push is the
        # authoritative alert, and best-effort means a Live Activity
        # failure must neither retry-loop nor block the kv stamp.
        try:
            from . import apns
            payload = apns.build_live_activity_start(
                "RainStartActivityAttributes",
                {"stationName": name},
                {"startMs": start_ms,
                 "totalIn": round(total_mm / 25.4, 2)},
                title, body,
                now_s=now_ms // 1000,
                stale_s=(start_ms + 30 * 60_000) // 1000,
                dismiss_s=(start_ms + 60 * 60_000) // 1000)
            res = await apns.send_live_activity_start(payload, title, body)
            if res.get("sent"):
                log.info("rain-start live activity started on %d device(s)",
                         res["sent"])
        except Exception as e:  # noqa: BLE001 — best-effort by contract
            log.warning("rain-start live activity failed: %s", e)
    # A failed delivery retries naturally: state stays unset and the next
    # poll re-detects the same bucket.
