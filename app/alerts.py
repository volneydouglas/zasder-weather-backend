"""Device-staleness email alerting.

A background task polls each device's last-report age and emails the operator
when a device that was reporting goes quiet (e.g. an SDR/LilyGO board hangs, a
sensor battery dies, a cloud API key expires). The decision logic is pure and
unit-tested (`decide`); the task layer adds DB-persisted state + SMTP delivery.

Off unless `alert_email_to` and `smtp_host` are configured (see Settings).
"""
import asyncio
import functools
import json
import logging
import math
from typing import Any
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

from . import apns, db, integrations, storm, storm_watch
from .config import settings

log = logging.getLogger("alerts")


# ───────────────────────── pure decision logic ─────────────────────────
@dataclass
class AlertDecision:
    state: str            # 'ok' | 'stale'  — the device's state this tick
    event: str | None     # None | 'stale' | 'recovered' | 'repeat'
    changed_ms: int       # when the state last flipped


def decide(prior: dict | None, last_seen_ms: int | None, now_ms: int,
           threshold_ms: int, repeat_ms: int) -> AlertDecision:
    """Decide whether to alert for one device this tick.

    `prior` is the persisted state (dict with 'state'/'changed_ms'/'notified_ms')
    or None on first sight. Transition-based: a device is *baselined* on first
    sight with no alert, so we never alert for devices that were already
    dead/removed when monitoring started. Thereafter:
      * OK→stale  → 'stale' event
      * stale→OK  → 'recovered' event
      * stays stale and repeat_ms>0 and that long since last notify → 'repeat'
    """
    is_stale = last_seen_ms is not None and (now_ms - last_seen_ms) > threshold_ms
    cur = "stale" if is_stale else "ok"

    if prior is None:
        return AlertDecision(cur, None, now_ms)        # baseline, no alert

    if cur != prior["state"]:
        return AlertDecision(cur, "stale" if cur == "stale" else "recovered", now_ms)

    # State unchanged. Optionally re-remind while still stale. Repeats key
    # off notified_ms ONLY: a device that was already dead at first sight is
    # baselined 'stale' with notified_ms=None (per the promise above, no
    # alert), and the old `or changed_ms` fallback made the repeat branch
    # fire "still not reporting" for it anyway once repeat_hours elapsed.
    # notified_ms is set exactly when a stale notification delivered, so a
    # never-notified device never "re"-notifies.
    if cur == "stale" and repeat_ms > 0:
        last_notified = prior.get("notified_ms")
        if last_notified is not None and now_ms - last_notified >= repeat_ms:
            return AlertDecision("stale", "repeat", prior["changed_ms"])

    return AlertDecision(cur, None, prior["changed_ms"])


def _fmt_ts(ms: int | None, tz_name: str) -> str:
    if not ms:
        return "never"
    try:
        zi = ZoneInfo(tz_name)
    except Exception:
        zi = ZoneInfo("UTC")
    return datetime.fromtimestamp(ms / 1000, zi).strftime("%Y-%m-%d %H:%M %Z")


# Canonical header scrub lives in storm._clean_name (alerts imports storm;
# the reverse would be a cycle). It grew as a verbatim copy in both modules
# — hardening one would have left the other alert channel breakable
# (2026-08-20 review). Local name kept for the many call sites.
_clean_name = storm._clean_name


def build_alert(event: str, name: str, mac: str, last_seen_ms: int | None,
                now_ms: int, threshold_min: float, tz_name: str) -> tuple[str, str]:
    """Build (subject, body) for an alert. Pure — unit-testable."""
    name = _clean_name(name)
    last = _fmt_ts(last_seen_ms, tz_name)
    if event in ("stale", "repeat"):
        age_min = (now_ms - last_seen_ms) / 60000 if last_seen_ms else None
        age_txt = f"{age_min:.0f} min" if age_min is not None else "an unknown time"
        still = "still " if event == "repeat" else ""
        subject = f"[Zasder Weather] {name} {still}not reporting"
        body = (
            f"Device '{name}' ({mac}) has not reported for {age_txt} "
            f"(threshold {threshold_min:.0f} min).\n\n"
            f"Last reading: {last}\n\n"
            "If this is an SDR/LilyGO receiver it may have hung — power-cycle "
            "or reset it. If it's a cloud feed, check the upstream service and "
            "your API credentials. The status page lists every device's "
            "last-seen time.\n"
        )
    else:  # recovered
        subject = f"[Zasder Weather] {name} is reporting again"
        body = (f"Device '{name}' ({mac}) is back online.\n\n"
                f"Latest reading: {last}\n")
    return subject, body


def build_push(event: str, name: str, last_seen_ms: int | None,
               now_ms: int, threshold_min: float) -> tuple[str, str]:
    """Short (title, body) for an APNs alert push. Pure — unit-testable."""
    name = _clean_name(name)
    if event in ("stale", "repeat"):
        age = (now_ms - last_seen_ms) / 60000 if last_seen_ms else None
        body = f"No data for {age:.0f} min (threshold {threshold_min:.0f})" if age is not None \
            else "Not reporting"
        return f"{name} is offline", body
    return f"{name} is back online", "Reporting again"


# ───────────────────────── threshold rules ─────────────────────────
# Field keys match the iOS AlertRule / observation JSON keys.
# The air-monitor pair (2.2, Doren: "a variable for air monitoring
# alerts?") reads the columns the AirGradient and Govee pollers already
# store; a station without them is skipped by the None check below, so
# an "any device" CO2 rule only ever fires on a monitor.
THRESHOLD_FIELDS = {
    "tempf", "feelsLike", "humidity", "dewPoint", "windspeedmph",
    "windgustmph", "dailyrainin", "hourlyrainin", "baromrelin", "uv",
    "co2", "pm25",
}
AIR_FIELDS = {"co2", "pm25"}
THRESHOLD_COMPARATORS = {"above", "below", "equalTo"}
_FIELD_LABELS = {
    "tempf": "Temperature", "feelsLike": "Feels Like", "humidity": "Humidity",
    "dewPoint": "Dew Point", "windspeedmph": "Wind Speed", "windgustmph": "Wind Gust",
    # `hourlyrainin` is the rain that fell in the TRAILING 60 MINUTES, in
    # inches (AmbientWeather's field; Davis sends rainfall_last_60_min_in,
    # Tempest the same idea). Numerically that is in/hr, so "Rain Rate" is
    # the honest user label, but it is an accumulation: it lags the onset
    # and stays wet for an hour after the last tip. Every module reads it
    # that way (day_rain, nowcast, the mower rule copy). One meaning.
    "dailyrainin": "Rain Today", "hourlyrainin": "Rain Rate",
    "baromrelin": "Pressure", "uv": "UV Index",
    "co2": "CO2", "pm25": "PM2.5",
}
_FIELD_UNITS = {
    "tempf": "°F", "feelsLike": "°F", "dewPoint": "°F", "humidity": "%",
    "windspeedmph": " mph", "windgustmph": " mph", "dailyrainin": " in",
    "hourlyrainin": " in/hr", "baromrelin": " inHg", "uv": "",
    "co2": " ppm", "pm25": " µg/m³",
}
_COMPARATOR_SYM = {"above": ">", "below": "<", "equalTo": "="}

# Oldest a stored storm-counter baseline may be and still count as a
# tick-to-tick delta (see _check_storm_summaries). Generous next to the
# ~minute tick cadence, small next to the disabled-for-weeks gaps that
# fabricated back-dated storms.
_STORM_BASELINE_MAX_AGE_MS = 6 * 3_600_000
# How far before the first bucket tip the storm summary looks for its top
# gust. Storms lead with their wind: Doren's 23.81 mph front hit 18 minutes
# before the rain opened the window, and the summary's "17 mph" — true for
# the rain window — read as a wrong variable (2026-08-23).
_STORM_GUST_LEAD_MS = 30 * 60_000
# 2.8.1: a storm summary that cannot be delivered used to retry every
# minute forever (Mesa Arts, 11-07: a relay that refused the batch kept
# one storm retrying for days). This long after the storm became
# reportable (rain stopped + the quiet window) the push is old news: close the storm, keep its record and its report page,
# and stop.
_STORM_DELIVERY_GIVE_UP_MS = 6 * 3_600_000


# Half-window for an `equalTo` rule per field, API-native units, the
# app's AlertField.equalityTolerance mirrored (CodeRabbit, PR #37): one
# fixed ±0.5 served every field, so "pressure equals 29.92" fired nearly
# always and "CO2 equals 1000" could only fire between 999.5 and 1000.5.
EQUALITY_TOLERANCE: dict[str, float] = {
    "tempf": 0.5, "feelsLike": 0.5, "dewPoint": 0.5,    # °F
    "humidity": 0.5,                                     # %
    "windspeedmph": 1.0, "windgustmph": 1.0,             # mph
    "dailyrainin": 0.01, "hourlyrainin": 0.01,           # in
    "baromrelin": 0.005,                                 # inHg
    "uv": 0.5,
    "co2": 25.0,                                         # ppm
    "pm25": 1.0,                                         # µg/m³
}
_DEFAULT_EQUALITY_TOLERANCE = 0.5


def rule_triggered(comparator: str, threshold: float, value: float,
                   tolerance: float = _DEFAULT_EQUALITY_TOLERANCE) -> bool:
    if comparator == "above":
        return value > threshold
    if comparator == "below":
        return value < threshold
    return abs(value - threshold) < tolerance   # equalTo — noisy sensors


def collapse_ladder(fired: list[dict]) -> tuple[list[dict], list[dict]]:
    """(speak, quiet) for the rules that fired on ONE station's reading.

    2.8 (Doren 10-17: a gust jumping from 6.7 to 20.7 mph fired his 10,
    15 and 20 mph rules in one go): rules on the same field and the same
    direction that cross together are one event, told once by the most
    extreme of them, the highest "above" threshold or the lowest "below"
    one, with the more severe rule winning a tie. "equalTo" rules each
    speak for themselves. Pure, so the choice is testable on its own."""
    groups: dict[tuple[str, str], list[dict]] = {}
    speak: list[dict] = []
    for r in fired:
        if r.get("comparator") in ("above", "below"):
            groups.setdefault((r["field"], r["comparator"]), []).append(r)
        else:
            speak.append(r)
    quiet: list[dict] = []
    rank = {s: i for i, s in enumerate(("minor", "standard", "major", "urgent"))}
    for (_field, comp), rs in groups.items():
        sign = 1 if comp == "above" else -1
        best = max(rs, key=lambda r: (sign * float(r["threshold"]),
                                      rank.get(r.get("severity") or "minor", 0)))
        speak.append(best)
        quiet.extend(r for r in rs if r is not best)
    return speak, quiet


def ladder_severity(rule: dict, quiet: list[dict]) -> str:
    """The loudest severity among `rule` and the rules folded into it
    (same field and direction). The extreme threshold names the alert;
    its loudness is the loudest rung's, so an urgent 10 mph rule folded
    under a minor 20 mph one still gets through quiet hours (CodeRabbit,
    PR #131)."""
    rank = {s: i for i, s in enumerate(RULE_SEVERITIES)}
    group = [rule] + [q for q in quiet
                      if (q["field"], q["comparator"])
                      == (rule["field"], rule["comparator"])]
    return max((r.get("severity") or "minor" for r in group),
               key=lambda s: rank.get(s, 0))


def evaluate_rule(comparator: str, threshold: float, value: float,
                  prev_triggered: int,
                  tolerance: float = _DEFAULT_EQUALITY_TOLERANCE) -> tuple[bool, bool]:
    """(now_triggered, fire). Edge-triggered: fire only on clear→triggered."""
    now = rule_triggered(comparator, threshold, value, tolerance)
    return now, (now and not prev_triggered)


# Re-arm deadband per field, in the stored API-native units (°F, mph, inHg,
# inches — see CLAUDE.md; a margin sized for a display unit would be a bug).
# Without hysteresis a sensor oscillating on the boundary (35.01 → 34.99 →
# 35.01°F against a 35° rule at a 16–60s cadence) re-armed on every dip and
# re-fired a push/email on every rise — dozens of alerts in one boundary night.
_REARM_MARGIN: dict[str, float] = {
    "tempf": 1.0, "feelsLike": 1.0, "dewPoint": 1.0,   # °F
    "humidity": 2.0,                                    # %
    "windspeedmph": 2.0, "windgustmph": 2.0,            # mph
    "dailyrainin": 0.02, "hourlyrainin": 0.02,          # in
    "baromrelin": 0.02,                                 # inHg
    "uv": 0.5,
    # Air: a CO2 sensor drifts tens of ppm between reads and Govee's
    # cloud repeats values for minutes, so a 1000 ppm rule needs a real
    # deadband; PM2.5 is noisy at the low end where a 12 µg/m³ rule sits.
    "co2": 50.0,                                        # ppm
    "pm25": 3.0,                                        # µg/m³
}


# Where a sensor's scale ends. A deadband cannot reach past the end of
# the scale: the "Rain starting" preset is Rain Rate above 0.00 and the
# rain margin is 0.02, so re-arm demanded a rate of -0.02 in/hr and the
# rule fired ONCE, ever (Doren, 2026-09-13, asking what Value to type).
# At the floor the gauge reading zero IS the all-clear.
_SENSOR_FLOOR: dict[str, float] = {
    "windspeedmph": 0.0, "windgustmph": 0.0,
    "dailyrainin": 0.0, "hourlyrainin": 0.0,
    "uv": 0.0, "humidity": 0.0, "co2": 0.0, "pm25": 0.0,
}
_SENSOR_CEILING: dict[str, float] = {"humidity": 100.0}


def rule_cleared(comparator: str, threshold: float, value: float,
                 margin: float, floor: float | None = None,
                 ceiling: float | None = None) -> bool:
    """Re-arm test: the value must clear the threshold by at least `margin`
    (a deadband) before the rule may fire again, except that the deadband
    is clamped to the sensor's scale (`floor`/`ceiling`) so a rule sitting
    at the end of the scale can still re-arm. Pure — unit-testable."""
    if comparator == "above":
        target = threshold - margin
        if floor is not None:
            target = max(target, floor)
        return value <= target
    if comparator == "below":
        target = threshold + margin
        if ceiling is not None:
            target = min(target, ceiling)
        return value >= target
    # equalTo triggers within ±0.5; require leaving that band by the margin.
    return abs(value - threshold) >= 0.5 + margin


# The deadband alone couldn't hold against wind: instantaneous samples swing
# 2→10 mph within a single minute (Doren's station, verified in his
# observations 2026-08-23), so a ">10 mph" rule fired, re-armed through the
# 2 mph margin one tick later, and fired again on the next poke above 10 —
# an alert every ~8 minutes all afternoon, reported as "duplicate
# notifications". Value says WHERE the reading is; only time says the event
# is OVER. Re-arm now additionally requires the value to stay clear for this
# long, continuously — one breezy afternoon is one alert.
_REARM_DWELL_MS = 15 * 60_000
# How far past its clock time the morning report may still go out.
MORNING_GRACE_MIN = 6 * 60
# And a half that went out partly (one of email/phone) stops retrying the
# rest after the same span (2.6.1, Doren 10-11: his banner landed at 8 PM
# after a day of refused pushes). Same limit as a first send, so a retry
# can never land later than a first send could.
MORNING_RETRY_MAX_MIN = MORNING_GRACE_MIN


def rearm_transition(cleared: bool, clear_since_ms: int | None, now_ms: int,
                     dwell_ms: int = _REARM_DWELL_MS) -> tuple[bool, int | None]:
    """(rearm_now, new_clear_since_ms) for a currently-triggered rule.
    Clearance must be CONTINUOUS: any tick that isn't clear (re-triggered or
    merely back inside the deadband) resets the clock to none. Pure."""
    if not cleared:
        return False, None
    if clear_since_ms is None:
        return False, now_ms
    if now_ms - clear_since_ms >= dwell_ms:
        return True, None
    return False, clear_since_ms


RULE_NOTE_MAX = 120


def clean_rule_note(note: Any) -> str | None:
    """The owner's note as stored: one line, control characters gone,
    at most RULE_NOTE_MAX characters, None when nothing is left."""
    if note is None:
        return None
    text = " ".join(str(note).split())
    text = "".join(c for c in text if ord(c) >= 32)[:RULE_NOTE_MAX].strip()
    return text or None


def build_threshold_message(device_name: str, field: str, value: float,
                            comparator: str, threshold: float,
                            note: str | None = None) -> tuple[str, str]:
    """(title, body) for a tripped threshold rule. Pure — unit-testable.
    2.3: the rule's note rides after the reading ("Park the 115H")."""
    device_name = _clean_name(device_name)
    label = _FIELD_LABELS.get(field, field)
    unit = _FIELD_UNITS.get(field, "")
    sym = _COMPARATOR_SYM.get(comparator, comparator)
    def fmt(v: float) -> str: return f"{v:g}{unit}"
    body = f"{label} is {fmt(value)} ({sym} {fmt(threshold)})"
    note = clean_rule_note(note)
    if note:
        body += ". " + note
    return f"{device_name}: {label} alert", body


# ───────────────────────── smart (derived) alerts ─────────────────────────
# Built-in weather-intelligent alerts that need no per-metric threshold: frost
# risk, dangerous heat, and a rapid pressure drop. Edge-triggered like the
# threshold rules (fire once on clear→triggered, re-arm when the condition
# clears). Pure — the monitor supplies already-computed values.
# 1.8 additions: the rate-of-change family (temp_drop / wind_ramp join
# pressure_drop), a duration alert (pipe_freeze), and single-station
# outflow detection. "front" is not in this list — it is the GROUPED
# delivery when several rate alerts fire on the same tick (see
# _check_smart_alerts), never an independently-evaluated condition.
# ── severity tiers (1.8, Pillar A; 'major' added 1.9) ───────────────────
# The ops-world lesson applied to weather: the CHANNEL is part of the
# signal. 'warning' = act now (breaks through quiet hours AND arrives
# Time Sensitive on iOS, punching Focus modes); 'major' = the 1.9 middle
# ground — delivered during quiet hours but as a NORMAL notification, so
# the phone's own Focus rules still apply (Volney: "for people that want
# to know during quiet hours but not always time sensitive related");
# 'watch' = worth a normal push, muted overnight; 'info' = after-the-fact
# color that a digest can carry. Unknown kinds default to watch — new
# alerts should have to EARN silence, not legibility.
ALERT_SEVERITY: dict[str, str] = {
    "lightning": "warning",
    # 2.5 (C2): water on the floor does not wait for morning.
    "leak": "warning",
    "leak_cleared": "info",
    "outflow": "warning",
    "pipe_freeze": "warning",
    # 2.8: the crawlspace forecast notice is a heads-up at sunset; the
    # sensor's 32 °F level passes severity="warning" explicitly.
    "crawlspace": "watch",
    # 2.9: a seasonal heads-up is a chore a week out, never urgent.
    "headsup": "watch",
    "nws": "warning",
    "lightning_clear": "info",
    "first_frost": "info",
    "digest": "info",
    # 2.3 (R23): the evening outlook goes through _deliver like the sky
    # note, so it lands in the history and reaches webhooks.
    "outlook": "info",
    "sensor_recovered": "info",
    # 2.2 source watchdog: the recovery is good news.
    "source_recovered": "info",
    # 2.2 sky notes: sunset, the moon, and the scope's verdict.
    "sky": "info",
    # 2.8 good-sunset heads-up: a watch, so quiet hours hold it.
    "sunset": "watch",
    "device_recovered": "info",
    "battery_recovered": "info",
    "disk_recovered": "info",
}


def _sunset_threshold(v) -> int:
    """The stored threshold, 1..100, or the default 70 when unset/garbled."""
    if isinstance(v, bool):
        return 70
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 70
    return n if 1 <= n <= 100 else 70


async def night_low_offset(provider: str | None) -> float | None:
    """2.8: the forecast station's measured lead-1 low bias for
    `provider`, the correction the frost lines read, or None."""
    from . import forecast_skill
    from . import forecast_snapshots as fs
    sky = fs.coords_device(await db.list_devices())
    return await forecast_skill.low_offset_f(sky["mac"] if sky else None,
                                             provider)


async def _morning_outlook(coords, local):
    """Today's forecast for the morning report, from the owner's outlook
    source (TWC with its narrative, or Open-Meteo; a TWC call without a
    key or that fails falls back to Open-Meteo, as the evening outlook
    does)."""
    from . import digest as dg
    from . import outlook as ol
    cfg = await effective_config()
    source = cfg.outlook_source if cfg.outlook_source in ol.SOURCES else ol.SOURCE_OPEN_METEO
    wu_key = None
    if source == ol.SOURCE_TWC:
        wu_key = await integrations.effective_wu_key()
    daily, narrative, used, fallback = await ol.fetch_daily(
        coords[0], coords[1], source=source, wu_key=wu_key,
        tz_name=settings.timezone)
    r = ol.build(daily, narrative=narrative, when="today", now_local=local,
                 source=used, fallback_from=fallback,
                 low_offset_f=await night_low_offset(used))
    out = dg.Outlook(hi_f=r.hi_f, lo_f=r.lo_f, precip_pct=r.precip_pct,
                     sky=r.sky, narrative=r.narrative, source=r.source,
                     frost_line=r.frost_line)
    return None if out.is_empty else out


async def build_morning_report(devices, now_ms: int, window_start: int,
                               tz, local):
    """Gather the morning report: yesterday's rollup row per weather
    station, the alerts since `window_start`, and a best-effort peek at
    today. Returns `(report, stations, alert_rows)`, or `(None, [], [])`
    when there is nothing at all to say.

    Module-level and side-effect-free (beyond the forecast fetch) BECAUSE
    two callers need the identical object: the 7am job that sends it, and
    `/api/reports/morning/preview` that renders it on demand. "Run it now"
    has to produce the same report the mail did, or the Reports pane is
    lying (2.1).
    """
    from . import digest as dg
    from .climate import _rollup_rows
    from .day_rain import day_rain_in

    rows = await db.alerts_since(window_start)
    # The two scheduled reports log themselves (the morning push and the
    # evening outlook, R23); a report is not an alert the next report
    # should list.
    rows = [r for r in rows if r["kind"] not in ("digest", "outlook")]
    alert_lines = [
        dg.AlertLine(
            when=datetime.fromtimestamp(r["ts_ms"] / 1000, tz)
                .strftime("%a %H:%M"),
            title=r["title"],
            severity=r.get("severity") or severity_of(r["kind"]))
        for r in rows]

    # Yesterday, per WEATHER station, off the daily rollups — the same
    # rows the year charts and climate reports trust.
    yday = (local.date() - timedelta(days=1)).isoformat()
    stations: list = []
    primary_coords: tuple[float, float] | None = None
    for d in devices:
        if db.is_air_monitor_device(d):
            continue
        rrows = await _rollup_rows(d["mac"], yday, yday)
        if primary_coords is None:
            c = (((d.get("info") or {}).get("coords") or {})
                 .get("coords") or {})
            if isinstance(c.get("lat"), (int, float)) \
                    and isinstance(c.get("lon"), (int, float)):
                primary_coords = (float(c["lat"]), float(c["lon"]))
        if not rrows:
            continue
        r = rrows[0]
        stations.append(dg.StationDay(
            name=d.get("name") or d["mac"],
            tmax_f=r["tempf_max"], tmin_f=r["tempf_min"],
            # 2.1 (Doren): the rollup has carried feels_like_max since
            # 1.9; the report just never read it.
            feels_max_f=_row_get(r, "feels_like_max"),
            # The one rain rule (day_rain.py): a yearly-counter station's
            # day is the counter's rise, and a gauge-less day is None, not
            # 0.00 — this reader fed the morning report, the digest and
            # the Live Activity raw (round-two review BE-N1).
            rain_in=day_rain_in(r), gust_mph=r["windgustmph_max"],
            humidity_lo=r["humidity_min"], humidity_hi=r["humidity_max"],
            uv_max=r["uv_max"]))

    # Nothing to say at all (no alerts, no rollups — INSIGHTS off on a
    # quiet day).
    if not rows and not stations:
        return None, [], []

    # Today's outlook, best-effort, the report stands without it. The
    # evening outlook's own path (outlook.fetch_daily + outlook.build) with
    # the owner's outlook source, so the morning report reads the same
    # forecast and, on TWC, the same written words; before 2.6 this block
    # asked Open-Meteo whatever the source said (Doren, 10-06).
    outlook = None
    if primary_coords is None and settings.forecast_lat is not None \
            and settings.forecast_lon is not None:
        primary_coords = (settings.forecast_lat, settings.forecast_lon)
    if primary_coords is not None:
        try:
            outlook = await asyncio.wait_for(
                _morning_outlook(primary_coords, local), timeout=20)
        except Exception:
            outlook = None

    # 2.8 (Doren 10-17): today's sunset outlook, best-effort like the
    # forecast above. None when there is no cloud forecast to judge by.
    sunset_outlook = None
    if primary_coords is not None:
        sunset_outlook = await _sunset_outlook_for(primary_coords, local.date(), tz)

    report = dg.Report(
        date_label=local.strftime("%A, %B %-d"),
        stations=stations, alerts=alert_lines, outlook=outlook,
        sunset_outlook=sunset_outlook)
    return report, stations, rows


async def _sunset_outlook_for(coords, day, tz) -> dict | None:
    """The sunset outlook for `day` at `coords`, or None on any failure:
    it is a line in a report, never a reason the report fails."""
    from . import sunset as ss
    try:
        return await asyncio.wait_for(
            ss.outlook_for(coords[0], coords[1], day, tz, settings.timezone),
            timeout=20)
    except Exception:
        log.warning("sunset outlook unavailable for %s", day)
        return None


# 2.1 Reports shipped with an empty list on day one: storm summaries
# only became report rows when a storm closed on 2.1 code, though
# storm_history had kept every episode since 1.8. This turns that history
# into rows, once, in the background at boot. Idempotent twice over: each
# row is keyed by the same dedupe key the live path uses, and inserted
# ONLY if absent, so a storm the live path already reported keeps its own
# row; and a kv flag records completion so later boots do nothing.
_STORM_BACKFILL_KV_KEY = "reports_storm_backfill_done"


async def backfill_storm_reports() -> int:
    """Rows added. Skips work already marked done."""
    from . import reports as rp
    if await db.get_kv(_STORM_BACKFILL_KV_KEY):
        return 0
    names = {d["mac"]: (d.get("name") or d["mac"])
             for d in await db.list_devices()}
    pending: list[dict] = []
    for row in await db.all_storm_history():
        try:
            summary = storm.StormSummary(
                started_ms=int(row["started_ms"]),
                ended_ms=int(row["ended_ms"]),
                total_in=float(row["total_in"]),
                peak_rate_in_hr=row.get("peak_rate_in_hr"),
                min_tempf=row.get("min_tempf"),
                max_tempf=row.get("max_tempf"),
                max_gust_mph=row.get("max_gust_mph"))
        except (TypeError, ValueError):
            continue
        mac = row["mac"]
        dname = names.get(mac, mac)
        title, _body = storm.build_storm_message(dname, summary,
                                                 settings.timezone)
        capture = {c: row.get(c) for c in db._STORM_CAPTURE_COLS}
        payload = rp.storm_payload(dname, summary, capture)
        pending.append(dict(
            kind=rp.KIND_STORM, mac=mac, ts_ms=summary.ended_ms,
            for_date=_local_date_iso(summary.ended_ms), title=title,
            summary=rp.storm_summary_line(payload), payload=payload,
            dedupe=rp.storm_key(mac, summary.started_ms)))
    # One connection for the whole batch (2.1 pre-release review BE-10).
    added = await db.insert_reports_if_absent(pending)
    eff = await db.effective_report_retention()
    await db.prune_reports(eff["max_rows"])
    await db.set_kv(_STORM_BACKFILL_KV_KEY, str(int(time.time() * 1000)))
    return added


def _local_date_iso(ms: int) -> str:
    """The local calendar day a timestamp fell on, for the report's
    `for_date`. Falls back to UTC exactly like the digest does, so a bad
    TIMEZONE never takes a report write down with it."""
    tz = settings.tz
    return datetime.fromtimestamp(ms / 1000, tz).date().isoformat()


def _row_get(row, key: str):
    """A column that older databases may not carry yet. sqlite3.Row raises
    IndexError on an unknown key rather than returning None, and a server
    whose daily_rollups predates the feels_* columns must still get its
    morning report."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def severity_of(kind: str) -> str:
    return ALERT_SEVERITY.get(kind, "watch")


# Per-rule urgency (1.8, Volney: "high wind urgent, temp over 100 minor";
# 'major' added 1.9). User-facing levels map onto the delivery tiers:
# urgent breaks quiet hours AND arrives Time Sensitive (punches Focus);
# major breaks quiet hours as a normal notification; standard is a normal
# push; minor pushes by day, is MUTED overnight (not queued — history and
# the morning digest carry it), and rides the digest. Default MINOR — new
# and existing rules start at the quiet end and get promoted deliberately.
RULE_SEVERITIES = ("minor", "standard", "major", "urgent")
_RULE_TIER = {"minor": "info", "standard": "watch",
              "major": "major", "urgent": "warning"}

# Tiers that the quiet-hours gate lets through. 'warning' additionally
# rides Time Sensitive — see _deliver.
_QUIET_HOURS_EXEMPT = ("warning", "major")


def rule_tier(severity: str | None) -> str:
    return _RULE_TIER.get(severity or "minor", "info")


def in_quiet_hours(now_ms: int, tz_name: str,
                   start_min: int | None, end_min: int | None) -> bool:
    """Local-time quiet window, minutes-of-day, wrap-around aware
    (22:00→07:00 is the normal shape). None = no quiet hours. Pure."""
    if start_min is None or end_min is None or start_min == end_min:
        return False
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = None
    local = datetime.fromtimestamp(now_ms / 1000, tz)
    m = local.hour * 60 + local.minute
    if start_min < end_min:
        return start_min <= m < end_min
    return m >= start_min or m < end_min


SMART_KINDS = ("frost", "heat", "pressure_drop", "temp_drop", "wind_ramp",
               "pipe_freeze", "outflow")
# The words the apps show beside each kind's switch (2.8). The server owns
# them so iPhone, Mac and Android cannot spell a kind three ways.
SMART_LABELS = {
    "frost": "Frost",
    "heat": "Heat",
    "pressure_drop": "Pressure falling fast",
    "temp_drop": "Temperature dropping fast",
    "wind_ramp": "Wind picking up fast",
    "pipe_freeze": "Hard freeze (pipe risk)",
    "outflow": "Storm outflow",
}
# Which channels a scheduled report may use (2.8), the storm summary's set.
CHANNELS = ("push", "email", "both")

# The rate family groups: several of these newly firing on one tick at one
# place is one weather event, a front (see _deliver_smart_place).
_FRONT_FAMILY = ("pressure_drop", "temp_drop", "wind_ramp", "outflow")
_FRONT_LABEL = {"pressure_drop": "pressure falling fast",
                "temp_drop": "temperature dropping",
                "wind_ramp": "wind ramping up",
                "outflow": "a pressure-jump outflow"}


@dataclass
class _SmartEval:
    """One station's smart-alert tick: what it reads and which edges it
    newly crossed. Built in _check_smart_alerts, spoken per place."""
    mac: str
    name: str
    fresh_data: bool
    msg: dict[str, Any]
    conds: dict[str, bool] = field(default_factory=dict)
    fresh: list[str] = field(default_factory=list)


def smart_condition(kind: str, *, tempf: float | None = None,
                    feels: float | None = None,
                    pressure_delta_3h: float | None = None,
                    frost_f: float, heat_f: float, drop_inhg: float,
                    dew_point: float | None = None,
                    wind: float | None = None,
                    gust: float | None = None,
                    temp_delta_1h: float | None = None,
                    wind_delta_1h: float | None = None,
                    temp_1h_ago: float | None = None,
                    pressure_delta_10m: float | None = None,
                    temp_delta_10m: float | None = None,
                    temp_drop_f: float = 12.0,
                    wind_ramp_mph: float = 12.0,
                    pipe_freeze_f: float = 20.0) -> bool:
    if kind == "frost":
        # 1.8 science refinement (Pillar A): radiative frost needs moist-
        # enough air depositing on a calm night — the published best signal
        # is cold + dew point near/below freezing + light wind. A windy or
        # bone-dry cold snap is real cold but not FROST; suppressors only
        # apply when the reading exists (absent is not a suppressor).
        if tempf is None or tempf > frost_f:
            return False
        if dew_point is not None and dew_point > 37.0:
            return False
        if wind is not None and wind > 8.0:
            return False
        return True
    if kind == "heat":
        return feels is not None and feels >= heat_f
    if kind == "pressure_drop":
        return (pressure_delta_3h is not None
                and pressure_delta_3h <= -abs(drop_inhg))
    if kind == "temp_drop":
        return (temp_delta_1h is not None
                and temp_delta_1h <= -abs(temp_drop_f))
    if kind == "wind_ramp":
        return (wind is not None and wind_delta_1h is not None
                and wind >= 15.0 and wind_delta_1h >= abs(wind_ramp_mph))
    if kind == "pipe_freeze":
        # Sustained, not instantaneous: both ends of the trailing hour at
        # or below the burst threshold reads as an hour of hard freeze.
        return (tempf is not None and temp_1h_ago is not None
                and tempf <= pipe_freeze_f and temp_1h_ago <= pipe_freeze_f)
    if kind == "outflow":
        # Single-station gust-front signature: an abrupt pressure JUMP
        # with a temperature break and strong gusts, all inside ~10
        # minutes. Detection of what just hit, never a forecast.
        return (pressure_delta_10m is not None and temp_delta_10m is not None
                and gust is not None
                and pressure_delta_10m >= 0.015      # ≈0.5 hPa jump
                and temp_delta_10m <= -3.0
                and gust >= 20.0)
    return False


# Smart-alert re-arm deadbands, API-native units (°F / inHg) — same rationale
# as _REARM_MARGIN: a temp hovering at exactly smart_alert_frost_f must not
# re-fire the frost alert on every 0.1° wobble.
_SMART_REARM_MARGIN_F = 1.0
_SMART_REARM_MARGIN_INHG = 0.01


def smart_cleared(kind: str, *, tempf: float | None = None,
                  feels: float | None = None,
                  pressure_delta_3h: float | None = None,
                  frost_f: float, heat_f: float, drop_inhg: float,
                  wind: float | None = None,
                  temp_delta_1h: float | None = None,
                  pressure_delta_10m: float | None = None,
                  temp_drop_f: float = 12.0,
                  pipe_freeze_f: float = 20.0,
                  **_ignore) -> bool:
    """Re-arm test for a smart alert: the condition must clear by a deadband
    (None = no data = not cleared). Pure — unit-testable."""
    if kind == "frost":
        return tempf is not None and tempf > frost_f + _SMART_REARM_MARGIN_F
    if kind == "heat":
        return feels is not None and feels < heat_f - _SMART_REARM_MARGIN_F
    if kind == "temp_drop":
        return (temp_delta_1h is not None
                and temp_delta_1h > -abs(temp_drop_f) / 2)
    if kind == "wind_ramp":
        return wind is not None and wind < 12.0
    if kind == "pipe_freeze":
        return (tempf is not None
                and tempf > pipe_freeze_f + 4.0)
    if kind == "outflow":
        return (pressure_delta_10m is not None
                and pressure_delta_10m < 0.005)
    if kind == "pressure_drop":
        return (pressure_delta_3h is not None
                and pressure_delta_3h > -abs(drop_inhg) + _SMART_REARM_MARGIN_INHG)
    return False


def build_smart_message(kind: str, device_name: str, *,
                        tempf: float | None = None, feels: float | None = None,
                        pressure_delta_3h: float | None = None,
                        **extra) -> tuple[str, str]:
    """(title, body) for a smart alert. Pure — unit-testable."""
    device_name = _clean_name(device_name)
    if kind == "frost":
        return (f"{device_name}: Frost/freeze risk",
                f"Temperature is {tempf:g}°F — frost or freeze possible. "
                f"Protect sensitive plants.")
    if kind == "heat":
        return (f"{device_name}: Dangerous heat",
                f"Feels like {feels:g}°F — heat is dangerous. Limit time "
                f"outdoors and stay hydrated.")
    if kind == "pressure_drop":
        drop = abs(pressure_delta_3h) if pressure_delta_3h is not None else 0.0
        return (f"{device_name}: Pressure falling fast",
                f"Pressure fell {drop:.2f} inHg in 3h — a storm may be "
                f"approaching.")
    if kind == "temp_drop":
        drop = abs(extra.get("temp_delta_1h") or 0.0)
        return (f"{device_name}: Temperature dropping fast",
                f"Down {drop:.0f}°F in the last hour — a front or outflow "
                f"is moving through.")
    if kind == "wind_ramp":
        return (f"{device_name}: Wind picking up fast",
                f"Sustained wind jumped to {extra.get('wind') or 0:.0f} mph "
                f"within the hour.")
    if kind == "pipe_freeze":
        return (f"{device_name}: Hard freeze — pipe risk",
                f"At or below {extra.get('pipe_freeze_f') or 20:.0f}°F for "
                f"a sustained stretch. Drip vulnerable faucets and check "
                f"exposed pipes.")
    if kind == "outflow":
        return (f"{device_name}: Storm outflow just hit",
                f"Pressure jumped and the temperature broke with gusts to "
                f"{extra.get('gust') or 0:.0f} mph — strong winds likely "
                f"in the next few minutes.")
    if kind == "front":
        parts = extra.get("front_parts") or []
        return (f"{device_name}: Front passage",
                "Several things moved at once — " + ", ".join(parts) + ". "
                "One notification instead of a pile.")
    return (f"{device_name}: alert", "")


# ───────────────────────── effective config ─────────────────────────
@dataclass
class EffectiveAlertConfig:
    enabled: bool                 # transport + recipients + not turned off
    transport_configured: bool    # an SMTP host is set (DB or env)
    recipients: list[str]         # DB prefs override env
    default_threshold_min: float  # DB prefs override env
    repeat_hours: float           # DB prefs override env
    # Resolved SMTP transport (app-managed DB value over env secret).
    smtp_host: str | None
    smtp_port: int
    smtp_username: str | None
    smtp_password: str | None
    smtp_from: str | None
    smtp_tls: bool
    smtp_ssl: bool
    # 'all' | 'device_down' — which alert kinds may EMAIL. Push is always
    # unscoped. Defaulted so positional construction elsewhere stays valid.
    email_scope: str = "all"
    # Storm summary, resolved DB-over-env like everything above. Defaulted so
    # existing positional construction (and tests) keep working.
    storm_summary: bool = True
    storm_quiet_minutes: float = 30.0
    storm_min_total_in: float = 0.05
    # Rain-start nowcast (1.7), resolved the same way.
    rain_start: bool = False
    # 1.7: 'push' | 'email' | 'both' — which channels carry storm summaries.
    # None = legacy (push always, email iff email_scope='all'), so existing
    # installs keep their exact delivery until the user picks.
    storm_channels: str | None = None
    # 1.8 heat-day Live Activity: opt-in, with its trigger threshold (°F,
    # API-native like every stored constant).
    heat_day: bool = False
    heat_day_threshold_f: float = 100.0
    # 1.8 quiet hours (minutes of local day; None = off) + daily digest
    # hour (local hour to send; None = off).
    quiet_start_min: int | None = None
    quiet_end_min: int | None = None
    digest_hour: int | None = None
    # 2.0: minute past the hour (0..59; absent = :00). "An email that is
    # sent at 7:29 will likely be seen before one at 7am" (Volney): the
    # on-the-hour report lands in the same minute as everyone else's.
    digest_minute: int | None = None
    # 2.2 outlook report (Doren): local hour/minute to send (None = off)
    # and the forecast source, "open-meteo" (default) or "twc".
    outlook_hour: int | None = None
    outlook_minute: int | None = None
    outlook_source: str | None = None
    # 2.6 (Doren): a second time for the same outlook, so tomorrow's can
    # arrive in the evening and today's on its own in the morning.
    outlook2_hour: int | None = None
    outlook2_minute: int | None = None
    # 2.2 sky notes (Doren): a note around sunset with the sun, the moon
    # and a stargazing verdict; `sky_good_only` sends it on good nights only.
    sky_notes: bool = False
    sky_good_only: bool = False
    # 2.8 (Doren 10-17): the "good sunset" heads-up ~45 minutes before
    # sunset when the sunset outlook scores at or above the threshold.
    sunset_alert: bool = False
    sunset_threshold: int = 70
    # 2.3 (Doren, 09-11: "I turned off but I'm still getting
    # notifications"): the NWS relay had no switch; the app's toggle was
    # phone-local. NULL in the row keeps the 1.8 behaviour (on).
    nws_push: bool = True
    nws_warnings_only: bool = False
    # 2.4 item 1 (Doren, 09-19: a Flood Watch lit the widget's triangle
    # and pushed like a tornado): the families that are muted. Empty is
    # the pre-2.4 behaviour — every family reaches every surface.
    nws_muted_families: list[str] = field(default_factory=list)
    # 2.4 item 11: light | dark | sky | device for the report emails.
    report_theme: str = "dark"
    # 2.3 (Volney, 09-14): the Storm Watch Live Activity gets its own
    # switch, separate from the summary's CHANNELS (storm_channels) but
    # not from the summary itself: the Live Activity rides the storm
    # tracker's episodes, and storm_summary off stops the tracker, so it
    # stops the Live Activity too (R23, documented rather than changed).
    # NULL = on.
    storm_live_activity: bool = True
    # 2.3 item 5: three more server-started Live Activities (lightning,
    # wind ramp, freeze night), each with its own switch (NULL = on), plus
    # the two trigger thresholds, stored API-native (miles, mph) like
    # heat_day_threshold_f.
    lightning_live_activity: bool = True
    wind_live_activity: bool = True
    freeze_live_activity: bool = True
    lightning_live_mi: float = 10.0
    wind_live_mph: float = 35.0
    # 2.4: the derived-alert pillar's master switch (lightning proximity
    # and its 30 minute all clear, frost, heat, rapid pressure drop,
    # first frost of the season, battery and sensor-quiet). It was env
    # only until now, the env defaults to off, and nothing in any app
    # could set it — so none of that had ever fired for anyone. NULL in
    # the row still means "whatever SMART_ALERTS says", so an operator
    # who set the env keeps what they configured.
    smart_alerts: bool = False
    # 2.6: the lightning alert (lightning_watch), its own switch since it
    # was buried in the watches above, and how near a strike has to be.
    # Effective: the switch follows smart_alerts until the owner sets it;
    # lightning_alert_mi None = any strike the detector hears (~25 mi).
    lightning_alert: bool = False
    lightning_alert_mi: float | None = None
    # 2.8 (Doren 10-18): each scheduled report's channels, 'push' |
    # 'email' | 'both'; None = the delivery it always had.
    digest_channels: str | None = None
    outlook_channels: str | None = None
    sky_channels: str | None = None
    # 2.8 (Doren 10-29): smart kinds muted one at a time; the master switch
    # above still turns the whole pillar off.
    smart_muted: list[str] = field(default_factory=list)


def _parse_recipients(raw: str | None) -> list[str]:
    return [e.strip() for e in (raw or "").split(",") if e.strip()]


def _pick(dbv, envv):
    """DB value wins unless it's NULL/empty, then fall back to env."""
    return dbv if dbv not in (None, "") else envv


async def effective_config() -> EffectiveAlertConfig:
    """Merge app-managed DB prefs over env defaults. DB value wins when set;
    NULL falls back to env — including the SMTP transport, so the app can
    configure mail end-to-end without touching server env/secrets."""
    p = await db.get_alert_prefs()
    smtp_host = _pick(p["smtp_host"], settings.smtp_host)
    smtp_port = int(p["smtp_port"]) if p["smtp_port"] is not None else settings.smtp_port
    smtp_username = _pick(p["smtp_username"], settings.smtp_username)
    smtp_password = _pick(p["smtp_password"], settings.smtp_password)
    smtp_from = _pick(p["smtp_from"], settings.alert_email_from)
    smtp_tls = bool(p["smtp_tls"]) if p["smtp_tls"] is not None else settings.smtp_tls
    smtp_ssl = bool(p["smtp_ssl"]) if p["smtp_ssl"] is not None else settings.smtp_ssl
    transport = bool(smtp_host)
    recipients = (_parse_recipients(p["recipients"]) if p["recipients"]
                  else settings.alert_recipients)
    default_thr = (p["default_threshold_min"] if p["default_threshold_min"] is not None
                   else settings.alert_stale_minutes)
    repeat = (p["repeat_hours"] if p["repeat_hours"] is not None
              else settings.alert_repeat_hours)
    enabled = transport and bool(recipients) and (p["enabled"] != 0)
    scope = p.get("email_scope")
    email_scope = scope if scope in ("all", "device_down") else "all"
    storm_on = (bool(p["storm_summary"]) if p["storm_summary"] is not None
                else settings.storm_summary)
    storm_quiet = (p["storm_quiet_minutes"] if p["storm_quiet_minutes"] is not None
                   else settings.storm_summary_quiet_minutes)
    storm_min = (p["storm_min_total_in"] if p["storm_min_total_in"] is not None
                 else settings.storm_summary_min_total_in)
    rain_on = (bool(p["rain_start"]) if p.get("rain_start") is not None
               else settings.rain_start_alerts)
    chan = p.get("storm_channels")
    storm_channels = chan if chan in ("push", "email", "both") else None
    heat_on = bool(p["heat_day"]) if p.get("heat_day") is not None else False
    try:
        heat_thr = float(p.get("heat_day_threshold_f") or 100.0)
    except (TypeError, ValueError):
        heat_thr = 100.0
    def _int_or_none(v):
        try:
            return int(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    smart = (bool(p["smart_alerts"]) if p.get("smart_alerts") is not None
             else settings.smart_alerts)
    # Out of range or garbled reads as "any distance": a stored value the
    # API would refuse must not silently narrow the alert.
    lt_mi = _float_or(p.get("lightning_alert_mi"), 0.0)
    if not 1.0 <= lt_mi <= 40.0:
        lt_mi = None
    return EffectiveAlertConfig(
        enabled, transport, recipients, float(default_thr), float(repeat),
        smtp_host, smtp_port, smtp_username, smtp_password, smtp_from,
        smtp_tls, smtp_ssl, email_scope,
        storm_on, float(storm_quiet), float(storm_min), rain_on,
        storm_channels=storm_channels,
        heat_day=heat_on, heat_day_threshold_f=heat_thr,
        quiet_start_min=_int_or_none(p.get("quiet_start_min")),
        quiet_end_min=_int_or_none(p.get("quiet_end_min")),
        digest_hour=_int_or_none(p.get("digest_hour")),
        digest_minute=_int_or_none(p.get("digest_minute")),
        outlook_hour=_int_or_none(p.get("outlook_hour")),
        outlook_minute=_int_or_none(p.get("outlook_minute")),
        outlook2_hour=_int_or_none(p.get("outlook2_hour")),
        outlook2_minute=_int_or_none(p.get("outlook2_minute")),
        outlook_source=(str(p["outlook_source"]) if p.get("outlook_source") else None),
        sky_notes=bool(p.get("sky_notes")),
        sky_good_only=bool(p.get("sky_good_only")),
        sunset_alert=bool(p.get("sunset_alert")),
        sunset_threshold=_sunset_threshold(p.get("sunset_threshold")),
        nws_push=(p.get("nws_push") is None or bool(p.get("nws_push"))),
        storm_live_activity=(p.get("storm_live_activity") is None
                             or bool(p.get("storm_live_activity"))),
        lightning_live_activity=(p.get("lightning_live_activity") is None
                                 or bool(p.get("lightning_live_activity"))),
        wind_live_activity=(p.get("wind_live_activity") is None
                            or bool(p.get("wind_live_activity"))),
        freeze_live_activity=(p.get("freeze_live_activity") is None
                              or bool(p.get("freeze_live_activity"))),
        lightning_live_mi=_float_or(p.get("lightning_live_mi"), 10.0),
        wind_live_mph=_float_or(p.get("wind_live_mph"), 35.0),
        nws_warnings_only=bool(p.get("nws_warnings_only")),
        nws_muted_families=_muted_families(p.get("nws_families")),
        report_theme=_report_theme(p.get("report_theme")),
        smart_alerts=smart,
        digest_channels=_channels(p.get("digest_channels")),
        outlook_channels=_channels(p.get("outlook_channels")),
        sky_channels=_channels(p.get("sky_channels")),
        smart_muted=_smart_muted(p.get("smart_muted")),
        lightning_alert=(bool(p["lightning_alert"])
                         if p.get("lightning_alert") is not None else smart),
        lightning_alert_mi=lt_mi)


async def report_theme_now(cfg, devices: list[dict[str, Any]] | None = None
                           ) -> str:
    """The palette to send in, right now (2.4 item 11).

    "Follow the sky" is resolved HERE, at send time, against the
    station's own sunset rather than the server's clock or the reader's:
    the whole idea is that the email matches the sky the station is
    under. Without coordinates it stays dark, which is what these emails
    have always been.
    """
    from . import email_card
    theme = getattr(cfg, "report_theme", "dark")
    if theme != "sky":
        return email_card.resolve_theme(theme, after_dark=None)
    after_dark = None
    try:
        from datetime import datetime as _dt
        from . import almanac
        from .config import settings as _settings
        rows = devices if devices is not None else await db.list_devices()
        coords = None
        for d in rows:
            c = (((d.get("info") or {}).get("coords") or {}).get("coords")
                 or {})
            if c.get("lat") is not None and c.get("lon") is not None:
                coords = (float(c["lat"]), float(c["lon"]))
                break
        if coords is not None:
            tz = _settings.tz
            now_local = _dt.now(tz)
            sunrise = almanac.sun_event_local(coords[0], coords[1],
                                              now_local.date(), rising=True,
                                              tz=tz)
            sunset = almanac.sun_event_local(coords[0], coords[1],
                                             now_local.date(), rising=False,
                                             tz=tz)
            if sunrise is not None and sunset is not None:
                after_dark = now_local < sunrise or now_local >= sunset
    except Exception:
        log.exception("report theme: could not read the station's sky")
    return email_card.resolve_theme("sky", after_dark=after_dark)


def _report_theme(raw: Any) -> str:
    from . import email_card
    return raw if raw in email_card.THEMES else "dark"


def _channels(raw: Any) -> str | None:
    """A stored channel choice, or None (the legacy delivery) for NULL or
    anything outside the closed set."""
    return raw if raw in CHANNELS else None


def normalise_smart_muted(raw: Any) -> list[str]:
    """Known smart kinds only, each once, in SMART_KINDS order: a typo or a
    kind a later release removed is dropped rather than stored."""
    if not isinstance(raw, (list, tuple)):
        return []
    wanted = {k for k in raw if isinstance(k, str)}
    return [k for k in SMART_KINDS if k in wanted]


def _smart_muted(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        return normalise_smart_muted(json.loads(raw))
    except (ValueError, TypeError):
        return []


def channel_flags(choice: str | None, *, email_default: bool,
                  push_default: bool = True) -> tuple[bool, bool]:
    """(email_ok, push_ok) for a channel choice; None keeps the defaults
    the caller always used."""
    if choice is None:
        return email_default, push_default
    return choice in ("email", "both"), choice in ("push", "both")


def _muted_families(raw: Any) -> list[str]:
    """The stored JSON list, cleaned through nws_families.normalise_muted
    so a hand-edited row cannot silence a family the UI cannot show."""
    from . import nws_families
    if not raw:
        return []
    try:
        return nws_families.normalise_muted(json.loads(raw))
    except (ValueError, TypeError):
        return []


def _float_or(v, default: float) -> float:
    """A stored threshold, or its default when the column is NULL, empty,
    or not a positive finite number."""
    try:
        f = float(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) and f > 0 else default


# ───────────────────────── SMTP delivery ─────────────────────────
def _send_sync(subject: str, body: str, to_list: list[str],
               cfg: EffectiveAlertConfig, html: str | None = None) -> None:
    """Blocking SMTP send — run via asyncio.to_thread. Uses the resolved
    transport (DB over env). STARTTLS (587), implicit SSL (465), or plain.
    `html` (1.9, the weather-report digest) rides as a multipart
    alternative: text stays the fallback for clients that refuse HTML."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.smtp_from or cfg.smtp_username or "zasder-weather@localhost"
    msg["To"] = ", ".join(to_list)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")

    host, port = cfg.smtp_host, cfg.smtp_port
    user, pw = cfg.smtp_username, cfg.smtp_password
    if cfg.smtp_ssl:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(),
                              timeout=30) as s:
            if user:
                s.login(user, pw or "")
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.ehlo()
            if cfg.smtp_tls:
                s.starttls(context=ssl.create_default_context())
                s.ehlo()
            if user:
                s.login(user, pw or "")
            s.send_message(msg)


# ───────────────────────── delivery ─────────────────────────
# Strong refs for in-flight webhook dispatch tasks (fire-and-forget).
_WEBHOOK_TASKS: set = set()


def _reap_webhook_task(task) -> None:
    """Discard AND consume the exception — an unretrieved task exception
    logs asyncio noise at GC time (R8 S7)."""
    _WEBHOOK_TASKS.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.warning("webhook dispatch task failed: %s", exc)


async def _deliver(cfg: EffectiveAlertConfig, subject: str, body: str,
                   push_title: str, push_body: str,
                   email_ok: bool = True, *,
                   push_ok: bool = True,
                   kind: str = "alert", mac: str | None = None,
                   severity: str | None = None,
                   html: str | None = None,
                   route: str | None = None,
                   quiet_hours_exempt: bool = False,
                   outcome: dict[str, Any] | None = None,
                   delivered_by_caller: bool = False,
                   hold_unless_delivered: bool = False) -> bool:
    """Send an alert through every configured channel (email + push). Returns
    True when the alert is HANDLED: at least one channel delivered, or no
    channel had anything to attempt. Shared by device-down + threshold.

    `quiet_hours_exempt` (2.3, R23) is for the owner-SCHEDULED pushes —
    the morning report and the evening outlook — whose hour the owner
    chose; quiet hours must not hold them. `outcome`, when given, is
    filled with `delivered` and `attempted` so a caller that keeps its
    own sent-marker (those two) can tell "nothing to send to" from "the
    send failed" the way it did before it routed through here.

    `email_ok` scopes the EMAIL channel only (cfg.email_scope='device_down'
    keeps rule/smart alerts out of the inbox); `push_ok` scopes push the
    same way (1.7 storm_channels='email' — every other caller leaves it on).

    "Nothing to deliver" must NOT read as a transient failure: with
    email_scope='device_down' and push unconfigured (or push configured but
    zero registered tokens matching a live channel), a fired threshold/smart
    rule used to come back False every tick — state never persisted, a
    retry-WARNING logged every tick forever, and the long-past crossing
    fired as fresh if push was enabled weeks later. Muted is handled, not
    failed; only an ATTEMPTED channel that failed should trigger the
    caller's retry-next-tick path."""
    # 1.8 quiet hours (+ 'major' 1.9): below-major pushes hold their
    # tongue at night; major and warning go through. Email is inherently
    # quiet and unaffected; the alert still lands in history, so the
    # Recently Triggered list carries the overnight story.
    eff_severity = severity or severity_of(kind)
    if (push_ok and not quiet_hours_exempt
            and eff_severity not in _QUIET_HOURS_EXEMPT
            and in_quiet_hours(int(time.time() * 1000), settings.timezone,
                               getattr(cfg, "quiet_start_min", None),
                               getattr(cfg, "quiet_end_min", None))):
        push_ok = False
    # A channel the caller sent itself (the outlook's HTML email) counts
    # here, so the history row says the alert went out.
    delivered = delivered_by_caller
    attempted = delivered_by_caller
    if cfg.enabled and email_ok:
        attempted = True
        try:
            await asyncio.to_thread(_send_sync, subject, body, cfg.recipients, cfg,
                                    html)
            delivered = True
        except Exception as e:
            log.exception("alert email send failed: %s", e)
    if push_ok and await apns.push_configured():
        try:
            # Urgent (warning tier) rides Time Sensitive (1.9): the server
            # already refuses to hold it back; this makes the PHONE treat
            # it the same way (breaks Focus, needs the app entitlement).
            # 'major' deliberately does not — it bypasses quiet hours only.
            level = ("time-sensitive" if eff_severity == "warning"
                     else None)
            # `route` only when there is one: the 2.1 callers and their
            # test doubles never saw the kwarg.
            extra = {"route": route} if route else {}
            # 2.4 item 1: the tier also picks WHICH of the app's two tones
            # plays, so a warning and a watch are told apart before the
            # phone leaves a pocket. Always passed, unlike `route`: every
            # delivery has a tier, and a double that cannot take it is a
            # double that has stopped describing this call.
            res = await apns.send_to_all(push_title, push_body,
                                         interruption_level=level,
                                         tier=eff_severity, **extra)
            if res.get("sent"):
                delivered = True
            elif res.get("failed"):
                # There were recipients and the send failed — retriable.
                attempted = True
            # sent == 0 with nothing failed: no registered token matched a
            # live channel ({"sent": 0, "skipped": ...} / {"total": 0}) —
            # nothing to deliver on this channel, not a failure.
        except Exception as e:
            attempted = True
            log.exception("alert push send failed: %s", e)
    # 1.8 webhooks are their own channel: with enabled hooks registered,
    # scheduling the dispatch counts as delivery — otherwise a failing SMTP
    # server made the tick retry forever and the perfectly healthy webhook
    # never heard about the alert at all (CodeRabbit, PR #32 round 2).
    webhook_channel = False
    try:
        webhook_channel = bool(await db.list_webhooks(enabled_only=True))
    except Exception:
        pass
    if hold_unless_delivered and not delivered:
        # The caller retries this next tick (the outlook after a failed
        # email, CodeRabbit PR #131): without email or push through, no
        # history row and no webhook yet, and a webhook alone does not
        # count as delivery, or the email would never be retried.
        if outcome is not None:
            outcome["delivered"] = False
            outcome["attempted"] = True
        return False
    if webhook_channel:
        delivered = True
    if outcome is not None:
        outcome["delivered"] = delivered
        outcome["attempted"] = attempted
    if not attempted and not delivered:
        log.info("alert had no willing channel (muted by scope / no "
                 "recipients) — treating as handled: %s", push_title)
    handled = delivered or not attempted
    if handled:
        # History rides the HANDLED outcome, not the delivered one: callers
        # retry unhandled alerts next tick (logging those would duplicate),
        # while a muted alert still happened — it lands with delivered=0 and
        # the app's Recent list becomes the only place it's visible at all.
        ts_ms = int(time.time() * 1000)
        try:
            rule_id = None
            if kind == "rule" and route and route.startswith("rule/"):
                try:
                    rule_id = int(route.split("/", 1)[1])
                except ValueError:
                    rule_id = None
            # 2.7 (F27-07): the report the push opens rides its row, from
            # the same route the push carries, so the app opens that
            # report rather than the nearest one by time. None when the
            # report could not be stored (the route is None then too).
            report_id = None
            if route and route.startswith("report/"):
                try:
                    report_id = int(route.split("/", 1)[1])
                except ValueError:
                    report_id = None
            await db.log_alert(ts_ms, kind, mac,
                               push_title, push_body, delivered,
                               severity=eff_severity, rule_id=rule_id,
                               report_id=report_id)
        except Exception as e:
            log.exception("alert history write failed: %s", e)
        # 1.8 webhooks (Pillar B): every HANDLED alert fans out to the
        # registered endpoints — muted-by-scope alerts included, because
        # the automation a webhook feeds is its own delivery channel.
        try:
            from . import webhooks
            # Fire-and-forget (R7): the two-attempt HTTP delivery can take
            # ~22s and was blocking the 60s monitor tick. Strong ref so the
            # task isn't GC'd mid-flight; errors land on the hook's row.
            task = asyncio.create_task(
                webhooks.dispatch_alert(kind, mac, push_title,
                                        push_body, ts_ms,
                                        severity=eff_severity))
            _WEBHOOK_TASKS.add(task)
            task.add_done_callback(_reap_webhook_task)
        except Exception as e:
            log.exception("webhook dispatch failed: %s", e)
    return handled


# ───────────────────────── monitor task ─────────────────────────
class AlertMonitor:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="alert-monitor")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task

    async def _run(self) -> None:
        interval = max(15, settings.alert_check_interval_seconds)
        log.info("alert monitor running every %ds (transport configured=%s)",
                 interval, settings.transport_configured)
        while not self._stop.is_set():
            # Sleep FIRST: a tick at t=0 raced every short-lived process —
            # at boot no data has arrived yet, and in tests the startup
            # tick ran on a loop that died mid-flight, orphaning its
            # aiosqlite threads (the suite's exit hang) and racing
            # monkeypatches. Nothing time-critical lives in the first 60s.
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            try:
                await self._tick()
            except Exception as e:
                log.exception("alert tick failed: %s", e)

    async def _tick(self) -> None:
        # Persist guest-token last-used stamps every tick, not only when the
        # owner opens the share list: memory-only stamps die with the process,
        # and a deploy between someone's use and the owner's look read as
        # "never used" (Volney's work-phone test, 2026-08-23). No-op when
        # nothing is pending; never allowed to break alerting.
        try:
            await db.flush_guest_last_used()
        except Exception as e:
            log.warning("guest last-used flush failed: %s", e)
        # Same deal for the per-device ingest tokens — a board posts every
        # few seconds, so unflushed stamps pile up fast and a restart would
        # eat them.
        try:
            await db.flush_ingest_last_used()
        except Exception as e:
            log.warning("ingest last-used flush failed: %s", e)
        # Write-share audit rows (1.9): same buffered-sync-dep shape as the
        # stamps above, same per-tick persistence so a restart loses at
        # most one minute of attribution.
        try:
            await db.flush_write_audit()
        except Exception as e:
            log.warning("write-audit flush failed: %s", e)
        # 2.5 (C4): the plausibility bands' refusal counts.
        try:
            await db.flush_qc_rejections()
        except Exception as e:
            log.warning("sensor-check flush failed: %s", e)
        cfg = await effective_config()
        now_ms = int(time.time() * 1000)
        devices = await db.list_devices()
        # Gate decided HERE, applied after the egress block below — the
        # decision must not drift from the tick's start (a background tick
        # racing a test's monkeypatch found the widened window).
        alerts_open = (cfg.enabled or await apns.push_configured()
                       or bool(await db.list_webhooks(enabled_only=True)))
        # The 24 hour health record and the server watch are a record,
        # not a delivery: written whether or not any channel is open.
        from . import health_watch as _hw_rec
        await _hw_rec.record_sources(now_ms)
        # ── Pillar B egress + widget nudges run FIRST, independent of the
        # alert-transport gate below (R7 R1): community uploads, forecast
        # snapshots and widget refreshes are their own delivery surfaces —
        # a PWSWeather-only setup with email and push unconfigured used to
        # get zero uploads, silently. Each is try/except-bounded so a bad
        # one can't take alerting down with it.
        from . import widget_push
        try:
            await widget_push.check(devices, now_ms)
        except Exception:
            log.exception("widget push failed")
        from . import forecast_snapshots
        try:
            await forecast_snapshots.check(devices, now_ms)
        except Exception:
            log.exception("forecast snapshot failed")
        # The Zambretti daily ledger (2.0): one slide-rule call per station
        # per local day, filed at the first tick after 09:00 local. Same
        # rule as the snapshots above — its own delivery surface, bounded
        # so it can never take the tick down.
        from . import zambretti_ledger
        try:
            await zambretti_ledger.check(devices, now_ms)
        except Exception:
            log.exception("zambretti ledger failed")
        from . import share_targets
        try:
            await share_targets.check(devices, now_ms)
        except Exception:
            log.exception("share fan-out failed")
        # 2.5 (C6): the morning watering call, to webhooks only.
        from . import watering
        try:
            await watering.send_if_due(devices, now_ms)
        except Exception:
            log.exception("watering call failed")
        # 2.3 shared station map: the opt-in beacon, on the same best-
        # effort footing as the network uploads.
        from . import map_beacon
        try:
            await map_beacon.publish_if_due(devices, now_ms)
        except Exception:
            log.exception("map beacon failed")
        # The outlook report is a stored report first and a delivery second:
        # with every channel off it must still land in Reports and stamp
        # its day, so it runs BEFORE the channel gate (CodeRabbit, PR #37).
        try:
            await self._maybe_send_outlook(cfg, devices, now_ms)
        except Exception:
            log.exception("outlook report failed")
        # Run the ALERT sections when any alert channel can deliver: email,
        # push, or an enabled webhook (1.8 — webhooks carry every handled
        # alert, so they count as a channel; _deliver treats muted email+push
        # as handled and the dispatch still fans out).
        if not alerts_open:
            return
        # ── 2.8: the crawlspace freeze watch (opt-in; Doren). First after
        # the gate, ahead of the unguarded checks below, so an exception in
        # one of them cannot skip a freeze night (CodeRabbit, PR #130).
        from . import crawlspace_watch
        try:
            await crawlspace_watch.check(cfg, devices, now_ms, _deliver)
        except Exception:
            log.exception("crawlspace watch failed")
        # ── 2.9: seasonal heads-ups (opt-in; Doren's Automower). Reads the
        # 16-day forecast every six hours; a no-op on every other tick.
        from . import seasonal_headsup
        try:
            await seasonal_headsup.check(cfg, devices, now_ms, _deliver)
        except Exception:
            log.exception("seasonal heads-up failed")
        repeat_ms = int(cfg.repeat_hours * 3600 * 1000)
        states = await db.get_alert_states()
        dev_prefs = await db.get_device_alert_prefs()
        for d in devices:
            mac = d["mac"]
            name = d.get("name") or mac
            thr_min = _device_threshold(mac, dev_prefs, cfg.default_threshold_min)
            if thr_min is None or thr_min <= 0:    # monitoring disabled for device
                continue
            threshold_ms = int(thr_min * 60 * 1000)
            prior = states.get(mac)
            last_seen = d.get("lastSeen")
            dec = decide(prior, last_seen, now_ms, threshold_ms, repeat_ms)

            notified_ms = (prior or {}).get("notified_ms")
            if dec.event:
                subject, bodytext = build_alert(
                    dec.event, name, mac, last_seen, now_ms, thr_min, settings.timezone)
                ptitle, pbody = build_push(dec.event, name, last_seen, now_ms, thr_min)
                delivered = await _deliver(cfg, subject, bodytext, ptitle, pbody,
                                           kind=f"device_{dec.event}", mac=mac)
                if delivered:
                    notified_ms = now_ms     # advance re-notify clock only on delivery
                elif prior is not None and dec.state != prior["state"]:
                    # Same treatment the threshold rules got (Reviewer P2): if
                    # the INITIAL stale/recovered event fails on every channel,
                    # do NOT persist the new state — decide() only fires on a
                    # state change (repeat is off by default), so persisting
                    # here would drop the most important alert forever. Keep
                    # the prior state so the next tick re-detects the
                    # transition and retries the send. ('repeat' events keep
                    # their existing retry: notified_ms simply doesn't
                    # advance.) No duplicate risk: a successful delivery
                    # persists the new state and re-fires nothing.
                    log.warning("device-down alert %s delivery failed for %s; "
                                "will retry next tick", dec.event, mac)
                    continue
                log.info("device-down alert %s for %s (%s)", dec.event, name, mac)

            if prior is None or dec.state != prior["state"] or dec.event:
                await db.upsert_alert_state(
                    mac, dec.state, last_seen, dec.changed_ms, notified_ms)

        # ── threshold rules: fire when a device's latest reading crosses a rule
        await self._check_threshold_rules(cfg, devices, now_ms)
        # ── smart (derived) alerts: frost / heat / rapid pressure drop
        #
        # cfg, not settings: 2.4 gave this an app switch. The env is
        # still the fallback for a box whose owner set it there.
        # 1.8 lightning proximity + the NWS 30-minute all-clear. Its own
        # switch since 2.6 (it follows smart_alerts until the owner sets
        # it). Guarded like nws_watch below: an exception here must not
        # abort the digest/storm/nowcast half of the tick.
        if cfg.lightning_alert:
            from . import lightning_watch
            try:
                await lightning_watch.check(cfg, devices, now_ms, _deliver)
            except Exception:
                log.exception("lightning watch failed")
        if cfg.smart_alerts:
            await self._check_smart_alerts(cfg, devices, now_ms)
            # 1.8 seasonal one-shots (first frost of the season).
            await self._check_seasonal_events(cfg, devices, now_ms)
            # 1.8 station health: battery flags, sensors gone quiet,
            # flatlined readings (Pillar D).
            from . import health_watch
            try:
                await health_watch.check(cfg, devices, now_ms, _deliver)
            except Exception:
                log.exception("health watch failed")
        else:
            # A fired edge must not outlive the switch. Off, nothing
            # records a clearance, so a triggered row would still be
            # there at re-enable and the next crossing would read as
            # already fired until the condition cleared and crossed
            # again. Rebaselined while off, the switch coming back sees
            # the yard as it is (CodeRabbit, PR #40).
            if await db.get_smart_alert_states():
                await db.clear_smart_alert_states()
        # 2.5 (C2) leak detectors: a sensor bought to be told, so not
        # behind the smart-alerts switch (see app/leak_watch.py).
        from . import leak_watch
        try:
            await leak_watch.check(cfg, devices, now_ms, _deliver)
        except Exception:
            log.exception("leak watch failed")
        # 2.2 source watchdog: a cloud poller failing for an hour is an
        # outage, so it runs whether or not the smart alerts are on.
        from . import health_watch as _hw
        try:
            await _hw.check_sources(cfg, now_ms, _deliver)
        except Exception:
            log.exception("source watchdog failed")
        # ── NWS relay (1.8): severe weather through OUR channels, not
        # just the foregrounded app. Warning tier — breaks quiet hours.
        from . import nws_watch
        try:
            await nws_watch.check(cfg, devices, now_ms, _deliver)
        except Exception:
            log.exception("nws watch failed")
        # ── disk space (1.9): server-level, not per-device, and not gated
        # on smart_alerts — a filling volume is an operational fact, not a
        # derived-weather opinion. It IS behind the alerts_open gate above
        # (R11), deliberately: with zero channels the tier must NOT latch
        # silently, or the operator who configures email next week never
        # hears the edge that already fired. Edge-triggered inside, so
        # every-tick is one cheap statvfs, not a nag.
        from . import disk_watch
        try:
            await disk_watch.check(cfg, now_ms, _deliver)
        except Exception:
            log.exception("disk watch failed")
        # ── daily digest (1.8; 1.9 turned it into the morning WEATHER
        # REPORT — yesterday's numbers per station + outlook + alert log).
        # Guarded like every sibling watch (R14): the rollup gathering +
        # forecast fetch grew the failure surface, and an exception here
        # was aborting storm summaries and the nowcast for the tick.
        try:
            await self._maybe_send_digest(cfg, devices, now_ms)
        except Exception:
            log.exception("morning report failed")
        try:
            await self._maybe_send_sky(cfg, devices, now_ms)
        except Exception:
            log.exception("sky note failed")
        # Its own try: a sky-note failure recurring every tick must not
        # starve the heads-up's 45-minute window (CodeRabbit, PR #136).
        try:
            await self._maybe_send_sunset(cfg, devices, now_ms)
        except Exception:
            log.exception("sunset heads-up failed")
        # ── storm summary: one report per event, after the rain stops. Not
        # gated on smart_alerts — it is a different kind of thing, and the
        # rain counter it watches needs no derived inputs.
        await self._check_storm_summaries(cfg, devices, now_ms, dev_prefs)
        # ── rain-start nowcast (1.7): the leading edge to the storm
        # summary's trailing one. Internally throttled + opt-in; passing
        # _deliver keeps nowcast.py import-cycle-free. The partial stamps the
        # history kind — nowcast's callback signature stays five-positional.
        from . import nowcast
        await nowcast.check(cfg, devices, now_ms,
                            functools.partial(_deliver, kind="rain_start"))
        # ── heat-day Live Activity (1.8): all-day island presence on hot
        # days. Opt-in, internally throttled, best-effort like the storm
        # watch — a push failure never touches the alert pipeline.
        from . import heat_watch
        await heat_watch.check(cfg, devices, now_ms)
        # ── 2.3 item 5: the lightning, wind-ramp and freeze-night cards on
        # the same rails. Each is wrapped like lightning_watch above so one
        # failing never stops the other two (or anything after them).
        from . import freeze_live, lightning_live, wind_live
        for mod, label in ((lightning_live, "lightning"),
                           (wind_live, "wind"), (freeze_live, "freeze")):
            try:
                await mod.check(cfg, devices, now_ms)
            except Exception:
                log.exception("%s live activity failed", label)

    async def _check_threshold_rules(self, cfg, devices, now_ms: int) -> None:
        rules = await db.list_alert_rules(enabled_only=True)
        if not rules:
            return
        rstates = await db.get_rule_states_full()
        # 2.9: a rule outside its season is not judged at all. Whatever
        # trigger state it carried is cleared, so the first crossing of
        # the next season speaks instead of meeting a stale triggered=1.
        # Judged at THIS tick's clock, not the list's, so the verdict and
        # the reading it gates share one instant.
        from . import rule_season
        resting = {r["id"] for r in rules if not rule_season.in_season(
            now_ms, settings.timezone, r.get("season_start"), r.get("season_end"))}
        if resting:
            for rid in sorted({k[0] for k in rstates} & resting):
                await db.clear_rule_state(rid)
            rstates = {k: v for k, v in rstates.items() if k[0] not in resting}
            rules = [r for r in rules if r["id"] not in resting]
            if not rules:
                return
        # A trigger recorded before the current season opened belongs to
        # the last one. The cleanup above never ran for a rule that was
        # paused, or on a server that was stopped, all off-season, so the
        # state is dated against the season instead (CodeRabbit, PR #173).
        # A trigger from THIS season stays: a restart does not repeat it.
        reopened = False
        for r in rules:
            opened = rule_season.season_opened_ms(
                now_ms, settings.timezone,
                r.get("season_start"), r.get("season_end"))
            if opened is not None and any(k[0] == r["id"] for k in rstates):
                if await db.clear_rule_state_before(r["id"], opened):
                    reopened = True
        if reopened:
            rstates = await db.get_rule_states_full()
        for d in devices:
            last = d.get("lastData") or {}
            # Pass 1: every rule's verdict on this reading. Pass 2 delivers,
            # so a ladder of rules on one field that a single reading
            # crosses at once can speak once (2.8, see collapse_ladder).
            verdicts: list[tuple[dict, float, int, Any, bool, bool]] = []
            for rule in rules:
                if rule["target_mac"] and rule["target_mac"] != d["mac"]:
                    continue
                raw = last.get(rule["field"])
                if raw is None:
                    continue
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    continue
                prev, clear_since = rstates.get((rule["id"], d["mac"]), (0, None))
                now_trig, fire = evaluate_rule(
                    rule["comparator"], rule["threshold"], val, prev,
                    EQUALITY_TOLERANCE.get(rule["field"], _DEFAULT_EQUALITY_TOLERANCE))
                verdicts.append((rule, val, prev, clear_since, now_trig, fire))
            speak, quiet = collapse_ladder(
                [v[0] for v in verdicts if v[5]])
            quiet_ids = {r["id"] for r in quiet}
            for rule, val, prev, clear_since, now_trig, fire in verdicts:
                if fire and rule["id"] in quiet_ids:
                    # Crossed on the same reading as a more extreme rule on
                    # the same field, which carries the alert. Marked
                    # triggered like a delivered rule once that one is out,
                    # so it does not speak next tick; it re-arms on its own
                    # threshold exactly as before.
                    continue
                if fire:
                    # Reviewer P2: only persist triggered=1 AFTER delivery succeeds.
                    # If SMTP/APNs/relay fails, leave state at 0 so the next tick
                    # retries — the alternative (mark first, deliver second) silently
                    # drops the alert until the reading clears and re-crosses.
                    dname = d.get("name") or d["mac"]
                    title, body = build_threshold_message(
                        dname, rule["field"], val, rule["comparator"],
                        rule["threshold"], note=rule.get("note"))
                    # 2.3: the push names the rule so the tap can open
                    # whatever the phone keeps for it (an app link stays
                    # on the phone; the push never carries a URL).
                    delivered = await _deliver(
                        cfg, f"[Zasder Weather] {title}", body, title, body,
                        email_ok=cfg.email_scope == "all",
                        kind="rule", mac=d["mac"],
                        severity=rule_tier(ladder_severity(rule, quiet)),
                        route=f"rule/{rule['id']}")
                    if delivered:
                        await db.upsert_rule_state(rule["id"], d["mac"], 1, now_ms)
                        log.info("threshold alert fired: rule %s (%s) on %s value=%.3f",
                                 rule["id"], rule["field"], dname, val)
                        for q in quiet:
                            if (q["field"], q["comparator"]) == (rule["field"], rule["comparator"]):
                                await db.upsert_rule_state(q["id"], d["mac"], 1, now_ms)
                                log.info("threshold rule %s folded into rule %s on %s",
                                         q["id"], rule["id"], dname)
                    else:
                        log.warning(
                            "threshold alert delivery failed for rule %s on %s; "
                            "will retry next tick", rule["id"], d["mac"])
                elif prev:
                    # Triggered and not (re)firing: decide whether to re-arm.
                    # Two gates, both required — the value must clear the
                    # threshold by the field's deadband (_REARM_MARGIN) AND
                    # stay clear for the whole dwell window (_REARM_DWELL_MS).
                    # A re-triggered or deadband tick breaks the clearance
                    # and the clock starts over.
                    margin = _REARM_MARGIN.get(rule["field"], 0.0)
                    cleared = (not now_trig) and rule_cleared(
                        rule["comparator"], rule["threshold"], val, margin,
                        floor=_SENSOR_FLOOR.get(rule["field"]),
                        ceiling=_SENSOR_CEILING.get(rule["field"]))
                    rearm, new_since = rearm_transition(cleared, clear_since, now_ms)
                    if rearm:
                        await db.upsert_rule_state(rule["id"], d["mac"], 0, now_ms)
                    elif new_since != clear_since:
                        await db.set_rule_clear_since(rule["id"], d["mac"], new_since)

    async def _check_storm_summaries(self, cfg, devices, now_ms: int,
                                     dev_prefs: dict | None = None) -> None:
        """One summary per storm, delivered once the rain has stopped.

        Unlike every other alert here this is trailing-edge and stateful, so
        the tracker keeps only enough to know an event is open — the numbers
        come from stored history when it closes (see storm.py).
        """
        if not cfg.storm_summary:
            return
        if dev_prefs is None:            # direct callers (tests) skip _tick
            dev_prefs = await db.get_device_alert_prefs()
        # 1.7 channel choice for summaries. None = legacy delivery, so
        # nobody's setup changes until they pick in the app.
        if cfg.storm_channels is not None:
            email_ok = cfg.storm_channels in ("email", "both")
            push_ok = cfg.storm_channels in ("push", "both")
        else:
            email_ok = cfg.email_scope == "all"
            push_ok = True
        for d in devices:
            mac = d["mac"]
            # Per-station mute (1.7, Doren: haptic Tempest feet from the
            # Davis reported every storm twice). Skipping the TRACKER too is
            # deliberate: the stale-baseline rebaseline below handles the
            # gap if the station is ever unmuted mid-storm.
            if (dev_prefs.get(mac) or {}).get("storm_summary") is False:
                continue
            last = d.get("lastData") or {}
            reading = storm.counter_value(last)
            state = await db.get_storm_state(mac) or {}
            started = state.get("started_ms")
            last_rain = state.get("last_rain_ms")
            prev_field = state.get("counter_field")
            prev_value = state.get("counter_value")

            prev_ms = state.get("counter_ms")
            obs_ms = last.get("dateutc")
            obs_ms = int(obs_ms) if isinstance(obs_ms, (int, float)) else now_ms

            field, value = reading if reading else (prev_field, prev_value)
            # `counter_value` holds the running PEAK, not merely the last
            # reading — some sources revise the day's total downward and then
            # climb back over the same ground, which comparing consecutive
            # readings counts twice. See storm.counter_progress.
            #
            # Only compare like with like: yearly and daily are different
            # scales, so a source that switched fields between ticks would
            # otherwise fabricate an enormous increment and open a storm.
            if reading and prev_field == field:
                # A baseline this old is history, not a tick-to-tick delta.
                # The checker stamps counter_ms every tick, so a large gap
                # means it was OFF (toggle disabled, no alert channel, or
                # downtime) — and the counter's rise across that gap is
                # accumulated weather, not a storm. Counting it opened a
                # "storm" back-dated weeks whose summary spanned the whole
                # gap (2026-08-20 review). Rebaseline silently; a real storm
                # in progress loses only its opening increment.
                if (prev_ms is not None
                        and now_ms - prev_ms > _STORM_BASELINE_MAX_AGE_MS):
                    increment = 0.0
                else:
                    increment, value = storm.counter_progress(prev_value, value)
            else:
                increment = 0.0

            if increment > 0:
                if started is None:
                    # Back-date to the PREVIOUS reading. The counter rises one
                    # reading after the rain began, so starting at "now" would
                    # drop the very increment that opened the storm from both
                    # the total and the temperature range.
                    started = prev_ms if prev_ms is not None else obs_ms
                    log.info("storm opened on %s", d.get("name") or mac)
                last_rain = obs_ms

            if started is not None and storm.should_close(
                    last_rain, now_ms, cfg.storm_quiet_minutes):
                stats = await db.storm_window_stats(
                    mac, started, last_rain or started, field or "yearlyrainin")
                # Gusts lead the rain: widen the GUST window (only) to the
                # half hour before the first tip, so the summary reports the
                # storm's headline wind rather than just the wind-while-wet.
                lead = await db.max_windgust_in_window(
                    mac, started - _STORM_GUST_LEAD_MS, started)
                if lead is not None and (stats.get("max_gust_mph") is None
                                         or lead > stats["max_gust_mph"]):
                    stats["max_gust_mph"] = lead
                summary = storm.StormSummary(
                    started_ms=started, ended_ms=last_rain or started, **stats)
                if storm.worth_reporting(summary, cfg.storm_min_total_in):
                    dname = d.get("name") or mac
                    title, body = storm.build_storm_message(
                        dname, summary, settings.timezone)
                    # 2.0 storm-close capture: the before/after readings
                    # ride the report and the history row, and THIS is
                    # the only moment they can be taken. History thinning
                    # ages the minute-by-minute rows either side of the
                    # storm down to one per bucket, so the pair that makes
                    # "108°F before, 84°F after" a story is gone within
                    # days of the storm. Measured now or never measured —
                    # see db._storm_close_capture for the windows and why
                    # they are permanent. The capture is enrichment: a
                    # capture that raises must not take the total, peak
                    # rate and gust down with it (CodeRabbit, PR #35).
                    capture: dict = {}
                    try:
                        capture = await db.storm_close_capture(
                            mac, summary.started_ms, summary.ended_ms,
                            now_ms)
                    except Exception:
                        log.exception("storm close capture failed; "
                                      "recording the storm without it")
                    # 2.3 (Doren, 09-13): the Storm Report is filed BEFORE
                    # the summary goes out, so the push can name the page
                    # it lands on. The dedupe key is the storm's start, so
                    # a delivery retried next tick updates the same row and
                    # the push that already went out still points at it.
                    report_id: int | None = None
                    try:
                        from . import reports as rp
                        rpayload = rp.storm_payload(dname, summary, capture)
                        report_id = await db.insert_report(
                            kind=rp.KIND_STORM, mac=mac, ts_ms=now_ms,
                            for_date=_local_date_iso(summary.ended_ms or now_ms),
                            title=title,
                            summary=rp.storm_summary_line(rpayload),
                            payload=rpayload,
                            dedupe=rp.storm_key(mac, summary.started_ms))
                    except Exception:
                        log.exception("storm report write failed; "
                                      "sending the summary without a page")
                    # 2.8.1: past the give-up age the push is old news, so
                    # it is never attempted again: the storm is recorded
                    # (once, whatever restarts in between) and only then
                    # closed, so a failed write retries the close next tick.
                    # Measured from the moment the storm could first be
                    # reported (rain stopped + the quiet window), so a long
                    # quiet window still gets its delivery attempts
                    # (CodeRabbit, PR #148).
                    if now_ms - (last_rain or started) > (
                            int(cfg.storm_quiet_minutes) * 60_000
                            + _STORM_DELIVERY_GIVE_UP_MS):
                        try:
                            if not await db.storm_recorded(mac, summary.started_ms):
                                await db.record_storm(mac, {
                                    "started_ms": summary.started_ms,
                                    "ended_ms": summary.ended_ms,
                                    "total_in": summary.total_in,
                                    "peak_rate_in_hr": summary.peak_rate_in_hr,
                                    "max_gust_mph": summary.max_gust_mph,
                                    "min_tempf": summary.min_tempf,
                                    "max_tempf": summary.max_tempf,
                                    **capture})
                        except Exception:
                            log.exception("storm history write failed; the "
                                          "close retries next tick")
                            continue
                        log.warning("storm summary for %s still undelivered "
                                    "%.1f h after the rain stopped; closing "
                                    "it without a push", mac,
                                    (now_ms - (last_rain or started)) / 3_600_000)
                        await db.upsert_storm_state(mac, None, None, field,
                                                    value, obs_ms)
                        await storm_watch.on_closed(
                            cfg, d, started, last_rain, now_ms, field,
                            reported=False)
                        continue
                    # Clear state only after delivery, same as the other
                    # alerts, so a transport failure retries next tick rather
                    # than losing the storm entirely.
                    if await _deliver(cfg, f"[Zasder Weather] {title}", body,
                                      title, body,
                                      email_ok=email_ok, push_ok=push_ok,
                                      kind="storm", mac=mac,
                                      html=storm.build_storm_html(
                                          dname, summary, settings.timezone,
                                          await report_theme_now(cfg)),
                                      route=(f"report/{report_id}"
                                             if report_id else None)):
                        await db.upsert_storm_state(mac, None, None, field,
                                                    value, obs_ms)
                        # 1.9 Storm Report card: keep the structured stats
                        # this summary was built from. Best-effort — a
                        # failed history write must never unsend a summary.
                        try:
                            await db.record_storm(mac, {
                                "started_ms": summary.started_ms,
                                "ended_ms": summary.ended_ms,
                                "total_in": summary.total_in,
                                "peak_rate_in_hr": summary.peak_rate_in_hr,
                                "max_gust_mph": summary.max_gust_mph,
                                "min_tempf": summary.min_tempf,
                                "max_tempf": summary.max_tempf,
                                **capture})
                        except Exception:
                            log.exception("storm history write failed")
                        log.info("storm summary sent for %s: %.2fin over %.1fh",
                                 dname, summary.total_in, summary.duration_hours)
                        # 1.8 Storm Watch: final Activity beat, silent —
                        # the summary notification just rang.
                        await storm_watch.on_closed(
                            cfg, d, started, last_rain, now_ms, field,
                            reported=True)
                    else:
                        log.warning("storm summary delivery failed for %s; "
                                    "will retry next tick", mac)
                    continue
                # Not worth reporting: close it silently so a drizzle does
                # not leave an event open forever.
                await db.upsert_storm_state(mac, None, None, field, value, obs_ms)
                await storm_watch.on_closed(cfg, d, started, last_rain,
                                            now_ms, field, reported=False)
                continue

            # R6: with storm_summary default-on this unconditional upsert
            # committed one write per device per minute forever — storm or
            # no storm, pure WAL churn on a 256MB machine. Skip when this
            # tick changed nothing (the freshly-read `state` is the
            # baseline; any real transition differs in at least one field).
            if (started, last_rain, field, value, obs_ms) != (
                    state.get("started_ms"), state.get("last_rain_ms"),
                    state.get("counter_field"), state.get("counter_value"),
                    state.get("counter_ms")):
                await db.upsert_storm_state(mac, started, last_rain, field,
                                            value, obs_ms)
            # 1.8 Storm Watch: an open episode drives the Live Activity
            # (start once per episode, then throttled updates). Runs after
            # the close paths above, so a closing tick never re-opens it.
            if started is not None:
                await storm_watch.on_open_tick(cfg, d, started, now_ms, field)

    async def _maybe_send_digest(self, cfg, devices, now_ms: int) -> None:
        """Daily digest (1.8; rebuilt 1.9 as the morning WEATHER REPORT —
        Volney: "like a weather report you see on the nightly news").
        One email per local day at/after the configured hour: an anchor's
        headline, yesterday's hi/lo/rain/gust per station off the rollups,
        today's outlook (best-effort Open-Meteo), and the alert log —
        which now includes the quiet days, because "nothing fired" is a
        good report too. HTML in the share-card aesthetic with a plain
        alternative; both built by app/digest.py."""
        # digest_hour is the only hard gate now (1.9): a push-only install
        # (no SMTP) still gets the phone half of the morning report. The
        # email piece keeps its own transport guard below.
        if cfg.digest_hour is None:
            return
        # 2.8 channels: a half the owner switched off is a half that is done.
        email_on, phone_on = channel_flags(
            getattr(cfg, "digest_channels", None), email_default=True)
        email_ready = bool(cfg.enabled and cfg.recipients) and email_on
        tz = settings.tz
        local = datetime.fromtimestamp(now_ms / 1000, tz)
        # Hour AND minute (2.0): the report goes on the first tick at or
        # after the chosen clock time. getattr: test fixtures and 1.9 rows
        # predate the minute and mean :00.
        minute = int(getattr(cfg, "digest_minute", 0) or 0)
        if local.hour * 60 + local.minute < int(cfg.digest_hour) * 60 + minute:
            return
        raw = await db.get_kv("alerts.digest.last_ms")
        try:
            last = int(raw) if raw else 0
        except ValueError:
            last = 0
        email_done = False
        if last:
            last_local = datetime.fromtimestamp(last / 1000, tz)
            email_done = last_local.date() >= local.date()
        # A day the email was given up on (2.6.1) is done for the email,
        # without moving last_ms: last_ms is also where tomorrow's report
        # starts its alert window, and it must stay at the last email that
        # actually went (CodeRabbit, PR #89).
        if (await db.get_kv("alerts.digest.email_abandoned_day")
                == local.date().isoformat()):
            email_done = True
        # Each half retries on its OWN stamp (R15): the email stamp alone
        # gated everything here, so a transient APNs outage during the
        # phone send could never retry — the email's success stamped the
        # whole day closed.
        phone_done = (await db.get_kv("alerts.digest.phone_day")
                      == local.date().isoformat())
        # Email only (2.8): the phone half is owed nothing, so it never
        # holds the day open. The grace decision below still reads the real
        # stamp, so an email-only report switched on after its window waits
        # for tomorrow as before rather than being given up on.
        if email_done and (phone_done or not phone_on):
            return                            # both halves delivered today
        # A report switched on or rescheduled after its hour, or a box
        # that was down all morning, must not say "Good morning" at 8 PM
        # (Doren, 2026-09-13, 8:04 PM ET with the time set to 10:00 AM).
        # If neither half went out today and the hour is more than
        # MORNING_GRACE_MIN behind, the day is over for the report; the
        # first one goes tomorrow. A half that already ran today keeps
        # retrying: it is unfinished, not late.
        late = ((local.hour * 60 + local.minute)
                - (int(cfg.digest_hour) * 60 + minute))
        if not (email_done or phone_done):
            if late > MORNING_GRACE_MIN:
                return
        elif late > MORNING_RETRY_MAX_MIN:
            # 2.6.1 (Doren 10-11): a half that kept failing retried until the
            # end of the day, and the morning report's banner landed at
            # 8 PM. A late paper is still that day's paper for a few hours,
            # not for twelve. Close the day for the half still owed.
            if not email_done:
                await db.set_kv("alerts.digest.email_abandoned_day",
                                local.date().isoformat())
            if not phone_done:
                await db.set_kv("alerts.digest.phone_day",
                                local.date().isoformat())
            log.warning("morning report: %s half still undelivered %d min "
                        "after its time; giving up for today",
                        "email" if not email_done else "phone", late)
            return
        if not phone_on and not phone_done:
            # Done without sending: no card, no banner.
            await db.set_kv("alerts.digest.phone_day", local.date().isoformat())
            phone_done = True

        from . import digest as dg

        # On a phone-retry tick the email stamp has already moved to this
        # morning (R16): windowing from it would give the retried banner a
        # different alert count than the email it accompanies. Use the
        # same trailing day the original report described.
        window_start = (now_ms - 86_400_000) if email_done \
            else (last or (now_ms - 86_400_000))
        report, stations, rows = await build_morning_report(
            devices, now_ms, window_start, tz, local)
        if report is None:
            # Both stamps: with per-half retry gating (R15) an unstamped
            # phone half would re-enter — and re-gather rollups — every
            # tick for the rest of the day.
            await db.set_kv("alerts.digest.last_ms", str(now_ms))
            await db.set_kv("alerts.digest.phone_day",
                            local.date().isoformat())
            return
        yday = (local.date() - timedelta(days=1)).isoformat()

        # ── the durable record (2.1). Written BEFORE either half goes
        # out, from the very object they are both rendered from, so the
        # Reports page can never disagree with the email — and so the
        # push and the Live Activity have a report id to deep-link to.
        # Idempotent on the day key: the phone half retries on its own
        # stamp (R15) and must not leave a second row behind.
        # Best-effort: a storage failure must not cost the reader their
        # morning report, it only costs the deep link.
        report_id = None
        try:
            from . import reports as rp
            payload = rp.morning_payload(report)
            report_id = await db.insert_report(
                kind=rp.KIND_MORNING, mac=None, ts_ms=now_ms,
                for_date=yday, title="Morning report · " + report.date_label,
                summary=rp.morning_summary(payload), payload=payload,
                dedupe=rp.morning_key(local.date().isoformat()))
        except Exception:
            log.exception("morning report not stored; sending it anyway")

        # ── the phone half (1.9, Volney: "a daily digest for your phone
        # first thing in the morning... like what we do with the storm").
        # Its OWN daily stamp, separate from the email's: a failed email
        # retries next tick, and re-sending the Live Activity + push each
        # retry would stack morning cards on the lock screen.
        await self._send_morning_phone(cfg, report, stations, local, now_ms,
                                       report_id)

        if email_done:
            return                  # only the phone half needed a retry
        if not email_ready:
            # No SMTP: the phone half above was the whole delivery. Stamp
            # so the day is done.
            await db.set_kv("alerts.digest.last_ms", str(now_ms))
            return
        subject = ("[Zasder Weather] Morning report · "
                   + local.strftime("%a %b %-d")
                   + (f" · {len(rows)} alert{'s' if len(rows) != 1 else ''}"
                      if rows else ""))
        try:
            theme = await report_theme_now(cfg, devices)
            await asyncio.to_thread(_send_sync, subject,
                                    dg.build_text(report),
                                    cfg.recipients, cfg,
                                    dg.build_html(report, theme))
            await db.set_kv("alerts.digest.last_ms", str(now_ms))
            log.info("morning report sent: %d station(s), %d alert(s)",
                     len(stations), len(rows))
        except Exception:
            log.exception("digest send failed; will retry next tick")

    async def _maybe_send_outlook(self, cfg, devices, now_ms: int) -> None:
        """Each outlook time the owner set, once per local day. The second
        time (2.6, Doren) is the same report from the same source; which
        day it describes follows its own hour (before noon today, from
        noon tomorrow), and two times on the same side of noon send the
        one report once (the delivery marker is per day described)."""
        # The first time is the switch (R26-03, the 2.6 detailed review):
        # a second time left set under an outlook that is off, by an older
        # app's "off" or a restore, never sends on its own.
        if cfg.outlook_hour is None:
            return
        slots = ((cfg.outlook_hour, cfg.outlook_minute, "alerts.outlook.day"),
                 (cfg.outlook2_hour, cfg.outlook2_minute, "alerts.outlook2.day"))
        for hour, minute, day_key in slots:
            if hour is None:
                continue
            await self._send_outlook_slot(cfg, devices, now_ms, int(hour),
                                          int(minute or 0), day_key)

    async def _send_outlook_slot(self, cfg, devices, now_ms: int, hour: int,
                                 minute: int, day_key: str) -> None:
        """2.2 (Doren): the forecast at a chosen time. Once per local day
        at/after outlook_hour: tomorrow's forecast when the hour is noon
        or later, today's before; from the owner's source; stored as a
        report, pushed with its deep link, and emailed to the digest's
        recipients. Stamped only when something was delivered (or there
        was nobody to deliver to), so a transient failure retries next
        tick, the morning report's rule."""
        tz = settings.tz
        local = datetime.fromtimestamp(now_ms / 1000, tz)
        if local.hour * 60 + local.minute < hour * 60 + minute:
            return
        if await db.get_kv(day_key) == local.date().isoformat():
            return
        from . import forecast_snapshots as fs
        from . import outlook as ol
        from . import reports as rp
        coords = fs.coords(devices)
        if coords is None:
            log.info("outlook report skipped: no station coordinates")
            await db.set_kv(day_key, local.date().isoformat())
            return
        source = cfg.outlook_source if cfg.outlook_source in ol.SOURCES else ol.SOURCE_OPEN_METEO
        wu_key = None
        if source == ol.SOURCE_TWC:
            wu_key = await integrations.effective_wu_key()
        daily, narrative, used, fallback = await self._fetch_outlook(
            coords, source, wu_key, settings.timezone)
        # The day the SLOT describes, from its configured hour, not the
        # hour the tick happens to run: a server back at 13:00 with an
        # 08:00 slot still owes today's forecast, and sending tomorrow's
        # there would also mark the evening slot's report delivered
        # (CodeRabbit, PR #82).
        report = ol.build(daily, narrative=narrative, when=ol.slot_for(hour),
                          now_local=local, source=used, fallback_from=fallback,
                          low_offset_f=await night_low_offset(used))
        # 2.8: the sunset of the day the outlook describes.
        try:
            for_day = datetime.strptime(report.for_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            for_day = None
        if for_day is not None:
            sunset_outlook = await _sunset_outlook_for(coords, for_day, tz)
            if sunset_outlook is not None:
                import dataclasses as _dc
                report = _dc.replace(report, sunset_outlook=sunset_outlook)
        # Three facts, kept apart (2.2 release review R22-09): the archive
        # row, the delivery, and the day. The day is stamped only when
        # the row exists AND the channels are done; a stored row with a
        # failed send retries the send, a failed row with a done send
        # retries the row without sending twice (the delivery marker).
        report_id = None
        try:
            payload = rp.outlook_payload(report)
            report_id = await db.insert_report(
                kind=rp.KIND_OUTLOOK, mac=None, ts_ms=now_ms,
                for_date=report.for_date, title=ol.title(report),
                summary=rp.outlook_summary(payload), payload=payload,
                dedupe=rp.outlook_key(report.for_date, report.when))
        except Exception:
            log.exception("outlook report not stored; will retry next tick")
        sent_key = f"alerts.outlook.sent:{report.for_date}:{report.when}"
        already_sent = bool(await db.get_kv(sent_key))
        # 2.8 (Doren 10-18, "push only for outlooks").
        email_on, push_on = channel_flags(
            getattr(cfg, "outlook_channels", None), email_default=True)
        sent_any = False
        had_targets = False
        if not already_sent:
            title, body = ol.push_text(report)
            # Email first (CodeRabbit, PR #131): with email the only
            # channel, a failed send used to leave _deliver's history row
            # and webhooks behind on every retry. The email carries the
            # full text and its HTML twin, which _deliver's plain body
            # would not, so it is sent here and its outcome handed over.
            email_sent = None
            if email_on and cfg.enabled and cfg.recipients:
                had_targets = True
                try:
                    theme = await report_theme_now(cfg, devices)
                    await asyncio.to_thread(_send_sync, "[Zasder Weather] " + title,
                                            ol.text(report), cfg.recipients, cfg,
                                            ol.build_html(report, theme))
                    sent_any = True
                    email_sent = True
                except Exception:
                    email_sent = False
                    log.exception("outlook email failed; will retry next tick")
            # Through _deliver (R23): the outlook lands in the alert
            # history and reaches webhooks, like the sky note. Quiet hours
            # do not apply to an hour the owner chose. After a failed
            # email, it records the outlook only if push gets it through;
            # otherwise the retry does.
            out: dict[str, Any] = {}
            try:
                await _deliver(cfg, "[Zasder Weather] " + title, ol.text(report),
                               title, body, email_ok=False, push_ok=push_on,
                               kind="outlook", severity="info",
                               route=(f"report/{report_id}" if report_id else None),
                               quiet_hours_exempt=True, outcome=out,
                               delivered_by_caller=bool(email_sent),
                               hold_unless_delivered=email_sent is False)
                sent_any = sent_any or bool(out.get("delivered"))
                had_targets = had_targets or bool(out.get("attempted") or out.get("delivered"))
            except Exception:
                had_targets = True
                log.exception("outlook push failed")
            if sent_any or not had_targets:
                await db.set_kv(sent_key, "1")
                already_sent = True
        if report_id is not None and already_sent:
            await db.set_kv(day_key, local.date().isoformat())
            log.info("outlook report done (%s, %s): stored %s, delivered %s",
                     report.when, report.source, report_id, sent_any)

    async def _maybe_send_sky(self, cfg, devices, now_ms: int) -> None:
        """2.2 sky notes: from 45 minutes before sunset, once per local
        day. Tonight's clouds from the forecast, the rest from the
        station's own reading and the almanac. On `sky_good_only` a fair
        or poor night is stamped and never sent."""
        if not cfg.sky_notes:
            return
        tz = settings.tz
        local = datetime.fromtimestamp(now_ms / 1000, tz)
        day_key = local.date().isoformat()
        if await db.get_kv("alerts.sky.day") == day_key:
            return
        from . import almanac, sky
        from . import forecast_snapshots as fs
        coords = fs.coords(devices)
        if coords is None:
            await db.set_kv("alerts.sky.day", day_key)
            return
        lat, lon = coords
        sunset = almanac.sunset(lat, lon, local.date(), tz)
        if sunset is None:
            await db.set_kv("alerts.sky.day", day_key)
            return
        if local < sunset - timedelta(minutes=45):
            return
        # The station's reading: the first weather station with a temperature.
        last: dict = {}
        for d in devices:
            ld = d.get("lastData") or {}
            if not isinstance(ld, dict) or ld.get("tempf") is None or db.is_air_monitor_device(d):
                continue
            # Fresh only, the seasonal alerts' 30-minute rule: a station
            # that stopped hours ago must not score tonight (CodeRabbit).
            obs_ms = ld.get("dateutc")
            if not isinstance(obs_ms, (int, float)) or abs(now_ms - obs_ms) > 30 * 60_000:
                continue
            last = ld
            break
        tempf, dew = last.get("tempf"), last.get("dewPoint")
        spread = (float(tempf) - float(dew)) if (tempf is not None and dew is not None) else None
        evening = local.replace(hour=22, minute=0, second=0, microsecond=0)
        illum = almanac.moon_illumination(evening)
        moon_up = almanac.moon_altitude_deg(lat, lon, evening) > 0
        clouds = await self._fetch_clouds(lat, lon, settings.timezone, local)
        inputs = sky.SkyInputs(
            cloud_pct=clouds,
            humidity_pct=float(last["humidity"]) if last.get("humidity") is not None else None,
            dew_spread_f=spread,
            wind_mph=float(last["windspeedmph"]) if last.get("windspeedmph") is not None else None,
            moon_illumination=illum, moon_up=moon_up)
        sunrise_next = almanac.sunrise(lat, lon, local.date() + timedelta(days=1), tz)
        # The almanac returns UTC-aware instants (right for the comparison
        # above); the note prints a clock, so convert first. 2.2 printed
        # "Sunset 11:35 PM" in Pennsylvania (Doren, 09-11).
        title, body, v = sky.note(sunset_local=sunset.astimezone(tz),
                                  sunrise_next_local=(sunrise_next.astimezone(tz)
                                                      if sunrise_next else None),
                                  moon_phase=almanac.moon_phase_name(evening),
                                  moon_illumination=illum, inputs=inputs)
        if cfg.sky_good_only and v != sky.GOOD:
            # An unknown night is not held for the day: the station or the
            # forecast may answer on a later tick before the window closes.
            if v != sky.UNKNOWN or local >= sunset + timedelta(hours=2):
                await db.set_kv("alerts.sky.day", day_key)
            log.info("sky note held: %s night", v)
            return
        # 2.3 (Doren, 09-13): the note is filed as a report BEFORE it goes
        # out, so the push can name the page it lands on. Idempotent on
        # the day, so a retried delivery updates the same row.
        report_id: int | None = None
        try:
            from . import reports as rp
            tz_fmt = lambda d: d.astimezone(tz).strftime("%H:%M") if d else None  # noqa: E731
            sky_score, sky_reasons = sky.score(inputs)
            payload = rp.sky_payload(
                headline=title, body=body, verdict=v,
                score=sky_score, reasons=sky_reasons,
                sunset=tz_fmt(sunset), sunrise_next=tz_fmt(sunrise_next),
                moon_phase=almanac.moon_phase_name(evening),
                moon_illumination=illum, moon_up=moon_up, inputs=inputs)
            report_id = await db.insert_report(
                kind=rp.KIND_SKY, mac=None, ts_ms=now_ms, for_date=day_key,
                title=title, summary=rp.sky_summary_line(payload),
                payload=payload, dedupe=rp.sky_key(day_key))
        except Exception:
            log.exception("sky note report not stored; sending without a page")
        email_on, push_on = channel_flags(
            getattr(cfg, "sky_channels", None),
            email_default=cfg.email_scope == "all")
        delivered = await _deliver(cfg, f"[Zasder Weather] {title}", body, title, body,
                                   email_ok=email_on, push_ok=push_on,
                                   kind="sky", severity="info",
                                   route=(f"report/{report_id}" if report_id else None))
        if delivered:
            await db.set_kv("alerts.sky.day", day_key)
            log.info("sky note sent: %s night", v)

    async def _maybe_send_sunset(self, cfg, devices, now_ms: int) -> None:
        """2.8 (Doren 10-17): "a good sunset tonight" from 45 minutes
        before sunset until sunset, once per place per local day, when the
        sunset outlook scores at or above the owner's threshold. A place
        (stations within a kilometre, places.group) gets one heads-up, read
        at its lead station's coordinates; a night below the threshold
        stamps the day and stays quiet, and a night with no cloud forecast
        is retried on later ticks inside the window. Watch tier: quiet
        hours hold it, and a held heads-up is not sent late: the window is
        read against the NEXT sunset, so once one passes the next is a day
        away. The stamp is that sunset's own local minute, so each sunset is
        decided once whatever the server's zone."""
        if not cfg.sunset_alert:
            return
        tz = settings.tz
        local = datetime.fromtimestamp(now_ms / 1000, tz)
        from . import places, sunset as ss
        weather = [d for d in devices if not db.is_air_monitor_device(d)]
        groups = places.group(weather)
        for members in groups:
            lead = members[0]
            coords = places.device_coords(lead)
            if coords is None:
                continue
            sunset = ss.next_sunset(coords[0], coords[1], local, tz)
            if sunset is None or local < sunset - timedelta(minutes=45):
                continue
            key = f"alerts.sunset.day:{lead['mac']}"
            day = sunset.astimezone(tz).strftime("%Y-%m-%dT%H:%M")
            if await db.get_kv(key) == day:
                continue
            out = await self._fetch_sunset(coords, sunset, tz)
            if not out or not isinstance(out.get("pct"), int):
                continue
            if out["pct"] < cfg.sunset_threshold:
                await db.set_kv(key, day)
                log.info("sunset heads-up held: %s%% below %s%%", out["pct"],
                         cfg.sunset_threshold)
                continue
            name = (lead.get("name") or lead["mac"]) if len(groups) > 1 else None
            title = "Good sunset tonight" + (f" at {name}" if name else "")
            body = out["line"] + "."
            delivered = await _deliver(cfg, f"[Zasder Weather] {title}", body, title, body,
                                       email_ok=cfg.email_scope == "all",
                                       kind="sunset", mac=lead["mac"], severity="watch")
            if delivered:
                await db.set_kv(key, day)
                log.info("sunset heads-up sent: %s%%", out["pct"])

    async def _fetch_sunset(self, coords, sunset_at, tz):
        """Seam for tests: the outlook for one sunset, nothing else."""
        from . import sunset as ss
        try:
            return await asyncio.wait_for(
                ss.outlook_at(coords[0], coords[1], sunset_at, tz, settings.timezone),
                timeout=20)
        except Exception:
            return None

    async def _fetch_clouds(self, lat, lon, tz_name, now_local):
        """Seam for tests: tonight's mean cloud cover, nothing else."""
        from . import sky
        return await sky.tonight_cloud_pct(lat, lon, tz_name, now_local)

    async def _fetch_outlook(self, coords, source, wu_key, tz_name):
        """Seam for tests: the provider call, nothing else."""
        from . import outlook as ol
        return await ol.fetch_daily(coords[0], coords[1], source=source,
                                    wu_key=wu_key, tz_name=tz_name)

    async def _send_morning_phone(self, cfg, report, stations, local,
                                  now_ms: int,
                                  report_id: int | None = None) -> None:
        """The morning report's lock-screen half: a push-to-start Live
        Activity (yesterday's numbers + today's outlook, self-dismissing
        by mid-morning — a newspaper, not a ticker) plus a compact push
        banner. Best-effort and once per local day; the email is the
        durable record."""
        from . import apns, digest as dg
        stamp = await db.get_kv("alerts.digest.phone_day")
        today_key = local.date().isoformat()
        if stamp == today_key:
            return
        lead = stations[0] if stations else None
        # lead None (R15): an alerts-only day (station down overnight but
        # the log has entries) still gets the compact push — push_text
        # renders the no-station form — just no Live Activity card, which
        # needs a station's numbers to draw.
        title, body = dg.push_text(report)
        sent_any = False
        had_targets = False
        if lead is not None:
            try:
                state = {"dateMs": now_ms,
                         # 2.1: the card's tap target. None on a server
                         # that could not store the report, and the card
                         # then opens the dashboard as it did in 2.0.
                         "reportId": report_id,
                         "hiF": lead.tmax_f, "loF": lead.tmin_f,
                         "rainIn": lead.rain_in, "gustMph": lead.gust_mph,
                         "todayHiF": report.outlook.hi_f
                         if report.outlook else None,
                         "todayLoF": report.outlook.lo_f
                         if report.outlook else None,
                         "precipPct": report.outlook.precip_pct
                         if report.outlook else None}
                # stale/dismiss ride the SEND time, not the digest hour
                # (R16, deliberate): a report recovered at 14:00 still
                # earns its few hours on the lock screen — a late paper
                # is still that day's paper.
                payload = apns.build_live_activity_start(
                    "MorningReportActivityAttributes",
                    {"stationName": lead.name}, state, title, body,
                    now_s=now_ms // 1000,
                    stale_s=(now_ms + 3 * 3_600_000) // 1000,
                    dismiss_s=(now_ms + 5 * 3_600_000) // 1000)
                res = await apns.send_live_activity_start(
                    payload, title, body, activity="morning")
                sent_any = bool(res.get("sent"))
                had_targets = bool(res.get("sent") or res.get("failed")
                                   or res.get("dead"))
            except Exception:
                had_targets = True     # the attempt itself died — retry
                log.exception("morning live activity failed")
        # The compact push goes through _deliver (R23): a history row and
        # the webhooks, which the direct apns call skipped. The Live
        # Activity above is not an alert and stays as it is. The owner
        # chose this hour, so quiet hours do not hold it. Email is the
        # digest's own half (_maybe_send_digest), never sent from here.
        out: dict[str, Any] = {}
        try:
            await _deliver(cfg, "[Zasder Weather] " + title, body, title, body,
                           email_ok=False, kind="digest", severity="info",
                           route=(f"report/{report_id}" if report_id else None),
                           quiet_hours_exempt=True, outcome=out)
            sent_any = sent_any or bool(out.get("delivered"))
            had_targets = had_targets or bool(out.get("attempted") or out.get("delivered"))
        except Exception:
            had_targets = True
            log.exception("morning push failed")
        # Stamp when something was DELIVERED, or when there was nothing to
        # deliver to (no tokens — a token-less server must not retry the
        # same no-op every tick all morning). A total delivery failure
        # leaves the stamp unset so the next tick retries, matching the
        # email half and the storm-watch sibling (R15: the old
        # unconditional stamp lost the whole morning to one transient
        # APNs outage).
        if sent_any or not had_targets:
            await db.set_kv("alerts.digest.phone_day", today_key)
        if sent_any:
            log.info("morning phone report sent (%s)",
                     lead.name if lead else "alerts only")

    async def _check_seasonal_events(self, cfg, devices, now_ms: int) -> None:
        """One-shot seasonal markers (1.8, Pillar A): the first freezing
        reading after August 1 fires exactly once per station per season —
        trivially cheap, and the gardeners' favorite. Season key rolls on
        Aug 1 so a January frost belongs to the season that began the
        previous fall.

        Per place since 2.7: stations at one place share one first frost.
        The first of them to freeze speaks (naming any that froze on the
        same tick); a station whose place has already had its first frost
        this season files its own key silently when it freezes."""
        from . import places
        tz = settings.tz
        local = datetime.fromtimestamp(now_ms / 1000, tz)
        season = local.year if local.month >= 8 else local.year - 1
        devices = [d for d in devices if not db.is_air_monitor_device(d)]

        def _key(mac: str) -> str:
            return f"seasonal.first_frost.{mac}.{season}"

        def _freezing(d) -> float | None:
            last = d.get("lastData") or {}
            # Freshness gate (the health-watcher rule): a station that died
            # on a cold night keeps a freezing lastData forever, and firing
            # off it days later would also burn the once-per-season key.
            obs_ms = last.get("dateutc")
            # Inverted guard on purpose: a blob with NO numeric timestamp is
            # unverifiable and must also skip — otherwise arbitrarily old
            # data fires and burns the once-per-season key (R7 finding 3).
            # abs(): a FUTURE timestamp (broken device clock that slipped
            # past ingest's skew clamp via a poller path) must not read as
            # "fresh" — it would fire and burn the seasonal key early.
            if (not isinstance(obs_ms, (int, float))
                    or abs(now_ms - obs_ms) > 30 * 60_000):
                return None
            try:
                tempf = float(last.get("tempf"))
            except (TypeError, ValueError):
                return None
            return tempf if tempf <= 32.5 else None

        for members in places.group(devices):
            units = ([members] if "first_frost" in places.GROUPED_KINDS
                     else [[m] for m in members])
            for unit in units:
                burned = {d["mac"] for d in unit
                          if await db.get_kv(_key(d["mac"]))}
                freezing = [(d, t) for d in unit
                            if d["mac"] not in burned
                            and (t := _freezing(d)) is not None]
                if not freezing:
                    continue
                if burned:
                    # The place's first frost already went out (from a
                    # sibling, this tick or earlier): file this station's
                    # key without a second notice.
                    for d, _t in freezing:
                        await db.set_kv(_key(d["mac"]), str(now_ms))
                    continue
                lead, tempf = freezing[0]
                mac = lead["mac"]
                dname = _clean_name(lead.get("name") or mac)
                title = f"{dname}: First frost of the season"
                body = (f"{tempf:g}°F — the season's first freezing reading. "
                        f"Tender plants and hoses, this is your notice.")
                body += places.also_line(
                    "seen", [_clean_name(d.get("name") or d["mac"])
                             for d, _t in freezing[1:]])
                if await _deliver(cfg, f"[Zasder Weather] {title}", body,
                                  title, body,
                                  email_ok=cfg.email_scope == "all",
                                  kind="first_frost", mac=mac):
                    for d, _t in freezing:
                        await db.set_kv(_key(d["mac"]), str(now_ms))
                    log.info("first frost of season %s on %s", season,
                             "+".join(_clean_name(d.get("name") or d["mac"])
                                      for d, _t in freezing))

    async def _check_smart_alerts(self, cfg, devices, now_ms: int) -> None:
        """Frost / heat / rapid-pressure-drop alerts, edge-triggered per
        device, delivered per PLACE (2.7): stations at one place that agree
        send one alert (see app/places.py)."""
        from . import places
        full = await db.get_smart_alert_states_full()
        # Weather smart alerts skip air monitors: the outdoor AirGradient
        # reports a real tempf, and without this every frost/heat/front
        # would fire twice for the same yard.
        devices = [d for d in devices if not db.is_air_monitor_device(d)]
        cutoff_ms = now_ms - 3 * 3600 * 1000   # 3h ago, for pressure tendency

        def _f(v) -> float | None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        # Phase 1, per station: compute every condition, re-arm what has
        # cleared, and collect the fresh edges. Nothing is delivered here,
        # so phase 2 can see the whole place before anyone speaks.
        evaluated: dict[str, _SmartEval] = {}
        muted = set(getattr(cfg, "smart_muted", None) or ())
        for d in devices:
            mac = d["mac"]
            last = d.get("lastData") or {}
            tempf = _f(last.get("tempf"))
            feels = _f(last.get("feelsLike"))
            dew = _f(last.get("dewPoint"))
            wind = _f(last.get("windspeedmph"))
            gust = _f(last.get("windgustmph"))
            cur_p = _f(last.get("baromrelin"))
            # Pressure change over the last 3h (needs a historical reading).
            delta = None
            if cur_p is not None:
                # max_age 2× the window (R7 R4): after a station outage the
                # anchor would otherwise be days old and the "3h" delta a lie.
                past_p = await db.value_at_or_before(
                    mac, "baromrelin", cutoff_ms, max_age_ms=3 * 3_600_000)
                if past_p is not None:
                    delta = cur_p - past_p
            # 1.8 rate windows: 1h for fronts, 10min for outflow signatures.
            h1 = now_ms - 3_600_000
            m10 = now_ms - 600_000
            temp_1h_ago = await db.value_at_or_before(
                mac, "tempf", h1, max_age_ms=3_600_000) \
                if tempf is not None else None
            temp_delta_1h = (tempf - temp_1h_ago
                             if tempf is not None and temp_1h_ago is not None
                             else None)
            wind_1h_ago = await db.value_at_or_before(
                mac, "windspeedmph", h1, max_age_ms=3_600_000) \
                if wind is not None else None
            wind_delta_1h = (wind - wind_1h_ago
                             if wind is not None and wind_1h_ago is not None
                             else None)
            p_10m_ago = await db.value_at_or_before(
                mac, "baromrelin", m10, max_age_ms=1_200_000) \
                if cur_p is not None else None
            pressure_delta_10m = (cur_p - p_10m_ago
                                  if cur_p is not None and p_10m_ago is not None
                                  else None)
            t_10m_ago = await db.value_at_or_before(
                mac, "tempf", m10, max_age_ms=1_200_000) \
                if tempf is not None else None
            temp_delta_10m = (tempf - t_10m_ago
                              if tempf is not None and t_10m_ago is not None
                              else None)

            kw = dict(
                tempf=tempf, feels=feels, pressure_delta_3h=delta,
                frost_f=settings.smart_alert_frost_f,
                heat_f=settings.smart_alert_heat_f,
                drop_inhg=settings.smart_alert_pressure_drop_inhg,
                dew_point=dew, wind=wind, gust=gust,
                temp_delta_1h=temp_delta_1h, wind_delta_1h=wind_delta_1h,
                temp_1h_ago=temp_1h_ago,
                pressure_delta_10m=pressure_delta_10m,
                temp_delta_10m=temp_delta_10m,
                temp_drop_f=settings.smart_alert_temp_drop_f,
                wind_ramp_mph=settings.smart_alert_wind_ramp_mph,
                pipe_freeze_f=settings.smart_alert_pipe_freeze_f)

            ev = _SmartEval(
                mac=mac, name=_clean_name(d.get("name") or mac),
                fresh_data=places.is_fresh(d, now_ms),
                msg=dict(tempf=tempf, feels=feels, pressure_delta_3h=delta,
                         temp_delta_1h=temp_delta_1h, wind=wind, gust=gust,
                         pipe_freeze_f=settings.smart_alert_pipe_freeze_f))
            for kind in SMART_KINDS:
                cond = smart_condition(kind, **kw)
                ev.conds[kind] = cond
                prev = full.get((mac, kind), (0, None))[0]
                if cond and not prev and kind in muted:
                    # Muted (2.8): the crossing is recorded without a word,
                    # so unmuting later does not announce an old one; it
                    # re-arms on the deadband like any other.
                    await db.upsert_smart_alert_state(mac, kind, 1, now_ms)
                    full[(mac, kind)] = (1, now_ms)
                elif cond and not prev:
                    ev.fresh.append(kind)
                elif not cond and prev and smart_cleared(kind, **kw):
                    # Re-arm only once the condition clears by a deadband, so
                    # a value wobbling on the boundary can't re-fire per tick.
                    await db.upsert_smart_alert_state(mac, kind, 0, now_ms)
                    full[(mac, kind)] = (0, now_ms)
            evaluated[mac] = ev

        # Phase 2, per place.
        for members in places.group(devices):
            ents = [evaluated[m["mac"]] for m in members]
            await self._deliver_smart_place(cfg, ents, full, now_ms)

    async def _deliver_smart_place(self, cfg, ents: list["_SmartEval"],
                                   full: dict, now_ms: int) -> None:
        """One place's fresh smart-alert edges, delivered once per kind.

        A station alone is its own place and gets exactly the pre-2.7
        behaviour. With company: an edge a sibling already announced (its
        edge fired inside PLACE_WINDOW_MS, or it is still over the line on
        fresh data) joins that alert silently; edges several stations cross
        on the same tick go out as one alert from the first of them, naming
        the others. Every station that took part is marked triggered, so
        none of them fires the same alert on its next evaluation, and each
        re-arms on its own reading as before."""
        from . import places
        grouped = places.GROUPED_KINDS

        def covered(ev: _SmartEval, kind: str) -> bool:
            if kind not in grouped:
                return False
            for sib in ents:
                if sib is ev:
                    continue
                trig, changed = full.get((sib.mac, kind), (0, None))
                if not trig:
                    continue
                if (changed is not None
                        and now_ms - changed <= places.PLACE_WINDOW_MS):
                    return True
                if sib.fresh_data and sib.conds.get(kind):
                    return True
            return False

        for ev in ents:
            keep: list[str] = []
            for kind in ev.fresh:
                if covered(ev, kind):
                    # Persisted, not just skipped: left at 0 this station
                    # would read the next tick as a fresh edge again.
                    await db.upsert_smart_alert_state(ev.mac, kind, 1, now_ms)
                    full[(ev.mac, kind)] = (1, now_ms)
                    log.info("smart alert %s on %s joins its place's alert",
                             kind, ev.name)
                else:
                    keep.append(kind)
            ev.fresh = keep

        # The rate family groups: when several of these newly fire on the
        # SAME tick at the SAME place, that is one weather event (a front)
        # and one notification, not a pile (Pillar A; per place since 2.7,
        # so a Davis's pressure fall and a Tempest's temperature break in
        # one yard are the same front).
        front_units = [ents] if "front" in grouped else [[e] for e in ents]
        for unit in front_units:
            kinds = {k for e in unit for k in e.fresh if k in _FRONT_FAMILY}
            if len(kinds) < 2:
                continue
            front = [k for k in SMART_KINDS if k in kinds]
            who = [e for e in unit if any(k in kinds for k in e.fresh)]
            lead = who[0]
            title, body = build_smart_message(
                "front", lead.name,
                front_parts=[_FRONT_LABEL[k] for k in front])
            body += places.also_line("seen", [e.name for e in who[1:]])
            # The group inherits its LOUDEST member's tier: outflow is
            # warning ("strong winds in minutes") and grouping it with
            # a watch-tier sibling must not demote it below the
            # quiet-hours line (R7 R5).
            tier = ("warning" if any(severity_of(k) == "warning"
                                     for k in front) else None)
            if await _deliver(cfg, f"[Zasder Weather] {title}", body,
                              title, body,
                              email_ok=cfg.email_scope == "all",
                              kind="front", mac=lead.mac,
                              severity=tier):
                for e in who:
                    for k in e.fresh:
                        if k in kinds:
                            await db.upsert_smart_alert_state(
                                e.mac, k, 1, now_ms)
                            full[(e.mac, k)] = (1, now_ms)
                log.info("front passage (%s) on %s", "+".join(front),
                         "+".join(e.name for e in who))
            for e in unit:
                e.fresh = [k for k in e.fresh if k not in kinds]

        for kind in SMART_KINDS:
            speakers = [e for e in ents if kind in e.fresh]
            if not speakers:
                continue
            units = [speakers] if kind in grouped else [[e] for e in speakers]
            for unit in units:
                lead = unit[0]
                title, body = build_smart_message(kind, lead.name, **lead.msg)
                body += places.also_line("seen", [e.name for e in unit[1:]])
                # Persist triggered=1 only after delivery (same as threshold
                # rules) so a transport failure retries next tick.
                if await _deliver(cfg, f"[Zasder Weather] {title}", body,
                                  title, body,
                                  email_ok=cfg.email_scope == "all",
                                  kind=kind, mac=lead.mac):
                    for e in unit:
                        await db.upsert_smart_alert_state(
                            e.mac, kind, 1, now_ms)
                        full[(e.mac, kind)] = (1, now_ms)
                    log.info("smart alert fired: %s on %s", kind,
                             "+".join(e.name for e in unit))
                else:
                    log.warning("smart alert %s delivery failed for %s; "
                                "will retry next tick", kind,
                                "+".join(e.mac for e in unit))


def _device_threshold(mac: str, dev_prefs: dict, default_min: float) -> float | None:
    """Effective stale-threshold (minutes) for a device, or None if it's
    explicitly not monitored. Precedence: app per-device pref > env per-MAC
    override > global default."""
    dp = dev_prefs.get(mac)
    if dp is not None:
        if not dp.get("monitor", True):
            return None
        if dp.get("threshold_min") is not None:
            return float(dp["threshold_min"])
    return float(settings.alert_stale_minutes_by_mac.get(mac, default_min))


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    _WEBHOOK_TASKS.clear()
