"""Custom-source ingest endpoint.

Accepts a normalized observation from any external source (the acurite-relay
container, a custom SDR pipeline, an Ecowitt receiver, etc.). The shape is
the one acurite-relay's `parse_observation` produces:

  {
    "device": {
      "id": "24C86E0A66F5",   # MAC, raw or colonized
      "model": "Atlas",
      "sensor_id": "00000711",
      "rssi": 4,
      "battery_outdoor": "normal",
      "battery_hub": "low"
    },
    "timestamp_utc": "2026-05-14T01:09:47",
    "outdoor": { "tempf": 98.3, "humidity": 8, "feels_like": 94, ... },
    "wind": { "speed_mph": 7, "gust_mph": 7, "direction": 224, ... },
    "rain": { "hourly_in": 0, "daily_in": 0, ... },
    "pressure": { "relative_inhg": 29.9 },
    "lightning": { ... },
    "source": "acurite-atlas",
    "received_iso": "..."
  }

We flatten it into the existing observations table columns the iOS app
already reads, plus persist the full normalized record as data_json so we
don't lose source-specific bonus fields (lightning, hub battery, etc).
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import math
import secrets as _secrets
import time
import weakref
from collections import deque
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request

from . import calibration, db
from . import day_rain as _day_rain
from . import device_probation
from . import source_status
from . import wu_upload
from .macs import format_mac
from .config import settings, tokens_match

log = logging.getLogger("ingest")

router = APIRouter()

# Timestamp sanity bounds (see _flatten). 15 min of forward skew tolerates a
# sloppy source clock; 400 days back is generous for any live sensor while
# still keeping garbage out of the records/aggregate windows.
_FUTURE_SKEW_MS = 15 * 60 * 1000
_PAST_HORIZON_MS = 400 * 24 * 3600 * 1000


def _finite(v: Any) -> Any:
    """Return v if it's a finite number, None if it's NaN/inf, pass-through
    for anything that isn't a number. Stops upstream decoders from poisoning
    stored observations with non-finite floats that crash JSONResponse on
    the read path (`/api/devices/{mac}/current` raises ValueError otherwise)."""
    if isinstance(v, bool):  # bools are int subclass — leave alone
        return v
    if isinstance(v, (int, float)):
        try:
            return v if math.isfinite(v) else None
        except (TypeError, ValueError):
            return None
    return v


def _scrub_numbers(block: Any) -> dict[str, Any]:
    """Filter all numeric values in a sub-block (outdoor/wind/etc.) through
    _finite so non-finite values never reach the DB.

    Non-dict blocks are dropped rather than trusted: a buggy encoder posting
    `"outdoor": [1, 2]` used to raise AttributeError here, i.e. a 500 on every
    reading from that source instead of a 400 it could act on."""
    if not isinstance(block, dict):
        return {}
    return {k: _finite(v) for k, v in block.items()}


def _coerce_num(v: Any) -> Any:
    """Final numeric coercion for the flat metric fields. Real numbers pass
    through (already scrubbed by _scrub_numbers); a numeric STRING coerces
    ("75.5" → 75.5, a buggy decoder's stringified reading); anything else —
    including "1e999", which float()s to inf — becomes None. Without this,
    an overflow string bound into a REAL column is coerced to Inf by
    SQLite's affinity rules at insert, and AVG()/MIN()/MAX() over it 500
    /records, /summary and bucketed /history permanently (JSONResponse
    serializes with allow_nan=False). Same bug class the yearly_in path
    fixed for itself; this closes it for every metric field."""
    if v is None or isinstance(v, (int, float)):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _battery_flag(v: Any) -> int | None:
    """Relay battery state → AWN's battout/battin convention (1 = ok,
    0 = low). Anything unrecognized stays None rather than guessing."""
    if v == "normal":
        return 1
    if v == "low":
        return 0
    return None


# Stored-field names the `batteries`/`extra` passthrough blocks are allowed
# to set (R11): exactly the channel/battery families those blocks exist for.
# Every OTHER stored field is owned by a structured block above and must not
# be reachable through the passthrough — presence-based shadow checks let a
# poster plant any core metric the source happened to omit.
_PASSTHROUGH_FAMILY = frozenset(
    [f"temp{i}f" for i in range(1, 5)]
    + [f"humidity{i}" for i in range(1, 5)]
    + [f"soilhum{i}" for i in range(1, 9)]
    + [f"soiltemp{i}f" for i in range(1, 9)]
    + [f"leak{i}" for i in range(1, 5)]
    + [f"leafwetness{i}" for i in range(1, 3)]
    + [f"batt{i}" for i in range(1, 9)]
    + ["batt_25", "batt_co2", "batt_lightning", "battin", "battout"])
_STORED_FIELDS = frozenset(db._FIELD_MAP.values())


def _flatten(normalized: dict[str, Any]) -> dict[str, Any] | None:
    """Map a normalized observation → the flat-field shape db.insert_observations
    expects (same keys as AmbientWeather's REST response)."""
    dev = _dev_block(normalized)
    # Filter NaN/inf out of every numeric sub-block at the boundary so non-
    # finite values never reach the DB or downstream JSON serialization.
    out = _scrub_numbers(normalized.get("outdoor"))
    ind = _scrub_numbers(normalized.get("indoor"))
    wind = _scrub_numbers(normalized.get("wind"))
    rain = _scrub_numbers(normalized.get("rain"))
    press = _scrub_numbers(normalized.get("pressure"))
    # Solar comes in two shapes: LilyGO/cloud pollers put solar_wm2 + uv
    # inside `outdoor`; the WLL local poller posts a dedicated `solar`
    # block ({radiation_wm2, uv}). Accept both — the block was silently
    # dropped before, so WLL-sourced devices never stored solar at all.
    solar = _scrub_numbers(normalized.get("solar"))
    # Lightning: Tempest reports it, AcuRite Atlas can too. This block was
    # being DROPPED — the same silent loss the `solar` note above records,
    # and the module docstring's claim that bonus fields survive in data_json
    # was false, because data_json stores this flattened dict rather than the
    # original payload. Carried through as flat lightning_* keys so it lands
    # in data_json today; dedicated columns can follow.
    lightning = _scrub_numbers(normalized.get("lightning"))
    # Air quality (1.8): the AirGradient poller posts an `air` block
    # (pm1/pm25/pm10 µg/m³, co2 ppm, tvoc_index/nox_index).
    air = _scrub_numbers(normalized.get("air"))
    # Per-sensor batteries (1.9, Ecowitt): a `batteries` block of
    # ALREADY-NORMALIZED flags (1 = ok, 0 = low — the stored convention)
    # keyed by the names health_watch's battery watcher reads (batt1-8,
    # batt_lightning, …). Passed through into the flat row; keys that
    # match a typed column persist as columns, the rest ride data_json.
    batteries = _scrub_numbers(normalized.get("batteries"))
    # Channel sensors (1.9 field survey): extra T/H channels, soil
    # moisture/temperature, leak detectors, leaf wetness — AWN-native key
    # names (temp1f, soilhum1, leak1, leafwetness1 …). Same passthrough
    # rule as batteries.
    extra = _scrub_numbers(normalized.get("extra"))

    ts_iso = normalized.get("timestamp_utc")
    # A non-string timestamp (an epoch int, a dict) hit .endswith() below and
    # raised AttributeError, which the except clause didn't catch — a 500
    # instead of the 400 the caller needs.
    if not ts_iso or not isinstance(ts_iso, str):
        return None
    # "2026-05-14T01:09:47" or "2026-05-14T01:09:47Z" → epoch ms
    try:
        from datetime import datetime, timezone
        t = datetime.fromisoformat(ts_iso[:-1] if ts_iso.endswith("Z") else ts_iso)
        # An offset-bearing timestamp ("...+02:00") parses AWARE, and
        # .replace(tzinfo=utc) would re-LABEL the wall clock instead of
        # converting it — a silent multi-hour error stored as fact.
        t = t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)
        dateutc_ms = int(t.timestamp() * 1000)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    # Sanity-bound the timestamp. A far-FUTURE value would be stored as fact:
    # devices.last_seen_ms jumps ahead (silencing the staleness monitor) and
    # the write-throttle then rejects every real reading until that moment
    # arrives. Clamp to server time (>15 min skew is a broken clock, not data)
    # so the reading itself survives. A far-PAST value (>~400 days) pollutes
    # records/aggregate windows and can't be a live reading — reject it.
    now_ms = int(time.time() * 1000)
    raw_dateutc_ms = dateutc_ms      # pre-clamp, for rejection-confirmation identity
    if dateutc_ms > now_ms + _FUTURE_SKEW_MS:
        log.warning("timestamp %s is %.1f min in the future — clamping to "
                    "server time", ts_iso, (dateutc_ms - now_ms) / 60000)
        dateutc_ms = now_ms
    elif dateutc_ms < now_ms - _PAST_HORIZON_MS:
        return None

    # Indoor block is optional — historically the AcuRite hub-relay never
    # had access to indoor data (the hub sensor was elsewhere). The SDR path
    # using a paired indoor sensor (Fineoffset-WH32B, etc.) sends it here.
    # Pressure is unusual — it physically comes from indoors (the console)
    # but is logically reported as "outdoor barometric"; accept it from
    # either place.
    rel_inhg = press.get("relative_inhg") or ind.get("pressure_inhg")
    # Sources that report BOTH pressures (Ecowitt sends baromrelin AND
    # baromabsin) keep the real absolute reading; the rel-for-both stand-in
    # below is only for sources that never split them (CodeRabbit, PR #33).
    abs_inhg = press.get("absolute_inhg")

    # Per-MAC yearly-rain calibration. Cumulative sensor counters (Atlas
    # rain_in, Fineoffset rain_mm) report lifetime totals, so we subtract
    # an operator-configured offset to get actual YTD inches. Clamp to
    # zero so a decoder glitch posting below the offset doesn't yield
    # a negative stored value. Non-numeric input (e.g. decoder posted
    # the literal string "abc") coerces to None — same defensive pattern
    # as _scrub_numbers; never 500 the request.
    yearly_in = rain.get("yearly_in")
    if yearly_in is not None:
        try:
            yearly_in = float(yearly_in)
        except (TypeError, ValueError):
            yearly_in = None
        else:
            # _scrub_numbers only filters values that arrive AS numbers — a
            # STRING like "1e999" passes through and float() here turns it
            # into inf, which then 500s every JSON response containing the
            # row (JSONResponse serializes with allow_nan=False). Re-check
            # finiteness after the coercion.
            if not math.isfinite(yearly_in):
                yearly_in = None
    # Yearly-rain offsets REMOVED (2026-08-11). The per-MAC calibration
    # subtracted an operator-set constant so lifetime counters read as YTD —
    # but it broke more than it fixed in production: applied to Davis (whose
    # yearly is already true YTD) it clamped the real total to 0.0, and for
    # offset sensors every reading stored before the offset was configured
    # used the unshifted scale, so year-over-history deltas (records,
    # rollups) went negative and the yearly rain records vanished. Raw
    # values now pass through untouched; INGEST_YEARLY_RAIN_OFFSETS is inert.

    # Feels-like: pass through the source's own value if present (AWN +
    # Davis provide it); otherwise derive it so SDR/custom sources that only
    # post raw temp/humidity still get the tile. Matches AWN's method.
    tempf = out.get("tempf")
    feels_like = out.get("feels_like")
    feels_derived = False
    if feels_like is None:
        feels_like = _compute_feels_like(tempf, out.get("humidity"),
                                         wind.get("speed_mph"))
        feels_derived = feels_like is not None

    flat = {
        "dateutc":        dateutc_ms,
        # Popped by _do_ingest before storage. The clamp above rewrites a
        # future dateutc to server "now", so each RETRY of the same broken-
        # clock packet got a fresh, later timestamp — and the second retry
        # "confirmed" the first's rejected spike. Confirmation ordering must
        # use the device's own claimed time, which a retry repeats verbatim.
        "_raw_dateutc":   raw_dateutc_ms,
        # Popped by _do_ingest (never stored): marks feelsLike as backend-
        # derived, so the plausibility bands can null it when they null the
        # inputs it was computed from.
        "_feels_derived": feels_derived,
        "tempf":          tempf,
        "feelsLike":      feels_like,
        "dewPoint":       out.get("dew_point_f"),
        "humidity":       out.get("humidity"),
        "tempinf":        ind.get("tempf"),
        "humidityin":     ind.get("humidity"),
        # Mirrors the outdoor "dewPoint" mapping: a console that measures
        # its own indoor dew point sends it here; _do_ingest derives one
        # only when this stays empty.
        "dewPointin":     ind.get("dew_point_f"),
        "baromrelin":     rel_inhg,
        "baromabsin":     abs_inhg if abs_inhg is not None else rel_inhg,
        "windspeedmph":   wind.get("speed_mph"),
        "windgustmph":    wind.get("gust_mph"),
        # A source that tracks the true daily peak (Ecowitt's maxdailygust)
        # posts it as max_daily_gust_mph; the current-gust stand-in is only
        # for relays that don't (R11).
        "maxdailygust":   wind.get("max_daily_gust_mph")
                          if wind.get("max_daily_gust_mph") is not None
                          else wind.get("gust_mph"),
        # Accept both key shapes: docs/AGENTS say "direction", but the WLL
        # poller has always posted "dir_deg" — reading only one silently
        # dropped Davis wind direction. Explicit None check so 0° (north)
        # survives.
        "winddir":        wind.get("direction") if wind.get("direction") is not None
                          else wind.get("dir_deg"),
        "hourlyrainin":   rain.get("hourly_in"),
        "eventrainin":    rain.get("event_in"),
        "dailyrainin":    rain.get("daily_in"),
        "weeklyrainin":   rain.get("weekly_in"),
        "monthlyrainin":  rain.get("monthly_in"),
        "yearlyrainin":   yearly_in,
        # Explicit None checks, not `or` — 0 is a legitimate reading
        # (UV/solar at night) and must not fall through.
        "uv":             out.get("uv") if out.get("uv") is not None
                          else solar.get("uv"),
        "solarradiation": out.get("solar_wm2") if out.get("solar_wm2") is not None
                          else solar.get("radiation_wm2"),
        # Relay battery state (sdr-relay posts device.battery_outdoor, davis-
        # relay maps battery_low → battery_outdoor, the AcuRite hub path sent
        # battery_hub). Mapped to the battout/battin keys the iOS Observation
        # decodes — without this the relay-side battery reporting was inert
        # end to end (no header battery icon, battery-low notable never fired).
        "battout":        _battery_flag(dev.get("battery_outdoor")),
        "battin":         _battery_flag(dev.get("battery_hub")),
    }
    # Air quality fields carry their own names straight through.
    for key in ("pm1", "pm25", "pm10", "co2", "tvoc_index", "nox_index"):
        v = air.get(key)
        if v is not None:
            flat[key] = v
    # Only the per-interval count is safe to accumulate; the trailing windows
    # keep their names so nothing mistakes them for additive.
    for src, dest in (("strike_count", "lightningcount"),
                      ("strike_count_last_1hr", "lightning_last_1hr"),
                      ("strike_count_last_3hr", "lightning_last_3hr"),
                      ("last_distance_mi", "lightning_distance_mi"),
                      ("last_strike_ms", "lightning_last_strike_ms")):
        v = lightning.get(src)
        if v is not None:
            flat[dest] = v
    # Battery flags + channel sensors ride under their own (bounded)
    # names. The old `k not in flat` guard only blocked keys the source
    # sent IN THIS ROW — a poster could still use `extra` to plant a core
    # metric the source omitted (co2, tempf …) into its typed column
    # (R11). Name-based now: a key that IS a stored field may pass only if
    # it belongs to the channel/battery family these blocks own; unknown
    # names still ride data_json as before.
    # A slot the row holds as None is still open to its own family:
    # `battin` is always present (None without device.battery_hub), and
    # `k not in flat` kept the relay's batteries.battin out for good.
    for block in (batteries, extra):
        for k, v in block.items():
            if (v is not None and flat.get(k) is None and isinstance(k, str)
                    and len(k) <= 24 and k.replace("_", "").isalnum()
                    and (k in _PASSTHROUGH_FAMILY
                         or k not in _STORED_FIELDS)):
                flat[k] = v
    # One choke point for every metric field (timestamps excluded — they were
    # validated above and must stay ints).
    for k, v in flat.items():
        if k not in ("dateutc", "_raw_dateutc", "lightning_last_strike_ms"):
            flat[k] = _coerce_num(v)
    return flat


def _compute_feels_like(tempf: Any, humidity: Any, wind_mph: Any) -> float | None:
    """NWS 'feels like', matching what AmbientWeather reports: the Rothfusz
    heat-index regression at ≥80°F (which legitimately dips below air temp in
    dry heat — e.g. 99.3°F/15% → 95.09°F), wind chill at ≤50°F with wind
    >3 mph, else the air temp. Returns None only when temperature is unknown.
    Fallback for sources (SDR/custom) that don't post their own feels_like."""
    try:
        t = float(tempf)
    except (TypeError, ValueError):
        return None
    # Same string-bypass as yearly_in: a STRING "1e999" sails past
    # _scrub_numbers, float()s to inf here, and the arithmetic below would
    # store a non-finite feels-like that breaks JSON serialization.
    if not math.isfinite(t):
        return None
    try:
        rh = float(humidity)
    except (TypeError, ValueError):
        rh = None
    if rh is not None and not math.isfinite(rh):
        rh = None
    if rh is not None and t >= 80.0:
        hi = (-42.379 + 2.04901523 * t + 10.14333127 * rh
              - 0.22475541 * t * rh - 6.83783e-3 * t * t
              - 5.481717e-2 * rh * rh + 1.22874e-3 * t * t * rh
              + 8.5282e-4 * t * rh * rh - 1.99e-6 * t * t * rh * rh)
        return round(hi, 2)
    try:
        v = float(wind_mph)
    except (TypeError, ValueError):
        v = None
    if v is not None and not math.isfinite(v):
        v = None
    if v is not None and t <= 50.0 and v > 3.0:
        wc = 35.74 + 0.6215 * t - 35.75 * v**0.16 + 0.4275 * t * v**0.16
        return round(wc, 2)
    return round(t, 2)


# Absolute plausibility bands (records QC): min/max per metric field, set
# BEYOND world-record extremes so they can never clip a real reading — they
# exist for decode garbage (bit-flips like 3276.7 °F, negative rain, 3000 mph
# wind), which otherwise lands in records, rollups and alert evaluation as
# fact. Units are API-native (°F, mph, inHg, inches) — the storage convention.
# For reference: world temp extremes −128.6/134.1 °F; strongest measured
# surface gust 253 mph; sea-level pressure extremes 25.69/32.06 inHg (the
# absolute-pressure floor is lower for high-elevation stations); 24 h rain
# record ~71 in; hourly ~12 in; yearly ~1,042 in (Meghalaya).
#
# The wind ceiling is 254, NOT a round 260, and the exact number matters.
# 255 is 0xFF — the single-byte "no reading" sentinel — and Weather
# Underground serves it as a literal wind speed when a station's anemometer
# drops out. At a 260 ceiling those sentinels sail through and become
# all-time records (found 2026-08-15 on an imported archive: ~1,200 rows of
# 255 mph, against a real peak gust of 51). 254 still sits above the 253 mph
# world record, so the "never clip a real reading" property holds exactly.
_PLAUSIBLE_BANDS: dict[str, tuple[float, float]] = {
    "tempf":          (-90.0, 140.0),
    "feelsLike":      (-110.0, 160.0),
    "dewPoint":       (-90.0, 100.0),
    "dewPointin":     (-90.0, 100.0),   # R17 #6: console-sent garbage
    "humidity":       (0.0, 100.0),
    "tempinf":        (-40.0, 150.0),
    "humidityin":     (0.0, 100.0),
    "baromrelin":     (24.0, 33.0),
    "baromabsin":     (15.0, 33.0),
    "windspeedmph":   (0.0, 254.0),
    "windgustmph":    (0.0, 254.0),
    "maxdailygust":   (0.0, 254.0),
    "winddir":        (0.0, 360.0),
    # A RATE (in/hr), not an accumulation: ecowitt.py and the WeeWX bridge
    # fill this slot with the station's instantaneous rate, and a
    # cloudburst reads 20-40 in/hr for minutes at a time. The 15 in ceiling
    # was sized for the hourly-accumulation record and nulled exactly the
    # peak the storm report exists to quote (2.1 pre-release review BE-7).
    # 60 in/hr sits above any credible momentary rate and still catches
    # decode garbage (a 3276.7 bit-flip).
    "hourlyrainin":   (0.0, 60.0),
    "eventrainin":    (0.0, 100.0),
    "dailyrainin":    (0.0, 80.0),
    "weeklyrainin":   (0.0, 150.0),
    "monthlyrainin":  (0.0, 400.0),
    "yearlyrainin":   (0.0, 1500.0),
    "uv":             (0.0, 20.0),
    # Air quality (1.8). Upper bounds sit above any plausible real event
    # (Sensirion indexes top out at 500; hazardous-wildfire PM peaks ~1000;
    # 40k ppm CO₂ is IDLH) so a real reading is never clipped.
    "pm1":            (0.0, 1500.0),
    "pm25":           (0.0, 1500.0),
    "pm10":           (0.0, 3000.0),
    "co2":            (200.0, 40000.0),
    "tvoc_index":     (0.0, 500.0),
    "nox_index":      (0.0, 500.0),
    "solarradiation": (0.0, 1800.0),
    # Lightning. Local detectors (Tempest's AS3935-class sensor) top out in
    # the low thousands of strikes/hr even inside a violent storm — the live
    # 2026-08-19 monsoon cell peaked at ~1,200 — so these ceilings only ever
    # catch decode garbage. Distance: the sensor's own range limit is ~25 mi
    # (40 km); 100 keeps the never-clip property with a wide margin.
    "lightningcount":        (0.0, 5000.0),
    "lightning_last_1hr":    (0.0, 20000.0),
    "lightning_last_3hr":    (0.0, 60000.0),
    "lightning_distance_mi": (0.0, 100.0),
}


# The anemometer's speed channels. They come from ONE sensor, so a band
# rejection on any of them condemns the others on that same reading — see
# _apply_plausibility_bands. winddir is deliberately excluded: it is a
# separate vane channel and every value it can report is in-band anyway.
_ANEMOMETER_FIELDS = ("windspeedmph", "windgustmph", "maxdailygust")


def _apply_plausibility_bands(flat: dict[str, Any]) -> list[str]:
    """Null every metric field whose value falls outside its physical band.
    Field-level on purpose: one garbage field must not cost the reading's
    good fields. Returns the names of the fields dropped (for the log)."""
    dropped: list[str] = []
    for k, (lo, hi) in _PLAUSIBLE_BANDS.items():
        v = flat.get(k)
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if v < lo or v > hi:
            flat[k] = None
            dropped.append(f"{k}={v:g}")

    # A banded wind value means the anemometer was faulting at this instant,
    # and the sibling speed channels from that same sensor are not evidence of
    # anything either. Dropping only the out-of-band one leaves an orphan that
    # the bands cannot catch on a later pass, because it is physically
    # in-range: the 2026-08-15 archive left 89.7-213.3 mph "sustained" winds
    # sitting on rows whose 255 mph gust had just been nulled, on a station
    # whose 99.9th percentile wind is 13.9. Same reasoning as the derived
    # feelsLike rule at the call site.
    if any(d.split("=")[0] in _ANEMOMETER_FIELDS for d in dropped):
        for k in _ANEMOMETER_FIELDS:
            v = flat.get(k)
            if v is None or not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            flat[k] = None
            dropped.append(f"{k}={v:g}(anemometer)")

    dropped.extend(_apply_wind_consistency(flat))
    return dropped


# Internal-consistency (relational) check on the anemometer. The bands above
# are a *plausible value* check — they only see one field at a time, so garbage
# that lands inside every band walks straight through. Standard station QC
# pairs that with an internal-consistency check, and the canonical one for wind
# is the gust/speed relation (Doren, 2026-08-16: "it's impossible to have a
# steady wind be more powerful than a gust, right?" — correct, and it is true
# by definition, because the gust is the peak INSIDE the window the sustained
# average is taken over, and an average cannot exceed its own largest sample).
#
# The tolerance is deliberately loose, because a violation is only *definitely*
# impossible when both numbers describe the same window, and live stations
# often do not report them that way — an instantaneous speed can legitimately
# sit above a gust field that is a stale 10-minute maximum. Sized against the
# real archive that started this: 863 of Doren's 1.09 M readings have sustained
# above gust, every one by ≤6.4 mph, and they are overwhelmingly a gust channel
# pinned at 2.0 mph while the sustained value varies (harmless, and nulling
# them would throw away good data). Requiring BOTH a 25% overshoot and a 5 mph
# absolute gap cuts those 863 down to 6 flagged readings in eleven years — the
# handful where the gust channel is so far under the sustained wind that one of
# the two is certainly wrong.
_WIND_CONSISTENCY_RATIO = 1.25
_WIND_CONSISTENCY_ABS_MPH = 5.0


def _apply_wind_consistency(flat: dict[str, Any]) -> list[str]:
    """Condemn the anemometer set when sustained wind contradicts the gust on
    the same reading. Returns the names of the fields dropped (for the log).

    Whole-set, not just the offending field, for the reason the band sibling
    rule gives: these channels come from one sensor, and when it contradicts
    itself there is no way to tell which half is lying — the 8.4 mph sustained
    /2.0 mph gust pattern blames the gust, a dropout blames both."""
    def _num(key: str) -> float | None:
        v = flat.get(key)
        if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v) if math.isfinite(v) else None

    speed = _num("windspeedmph")
    # maxdailygust is a running daily peak, so sustained legitimately sits
    # under it all day and above it early — only the instantaneous gust is a
    # same-window comparison.
    gust = _num("windgustmph")
    if speed is None or gust is None:
        return []
    if speed <= gust * _WIND_CONSISTENCY_RATIO:
        return []
    if speed - gust <= _WIND_CONSISTENCY_ABS_MPH:
        return []

    dropped: list[str] = []
    for k in _ANEMOMETER_FIELDS:
        v = _num(k)
        if v is None:
            continue
        flat[k] = None
        dropped.append(f"{k}={v:g}(wind-inconsistent)")
    return dropped


def _is_rain_glitch(jump_in: float, elapsed_h: float,
                    max_rate_in_per_hr: float) -> bool:
    """True if a positive jump in cumulative yearly rain is implausible for the
    elapsed time (an SDR decode glitch). Allowance = max-rate × hours + a 0.25"
    floor for tip-counter jitter. Only positive spikes are flagged (counter
    resets / negative deltas are handled by the offset/clamp path)."""
    if max_rate_in_per_hr <= 0 or jump_in <= 0:
        return False
    allowance = (max_rate_in_per_hr * max(elapsed_h, 1.0 / 3600.0)
                 + _day_rain.RATE_SLACK_IN)
    return jump_in > allowance


# Pending level-shift rejections, keyed by mac (the original yearly-rain
# guard) or "mac|field" (the 1.5 daily-rain and temperature guards) ->
# (rejected_value, dateutc_ms).
# A true decode glitch is one-shot — the next reading returns to the old level.
# A LEVEL SHIFT (counter swap, calibration change, the 2026-08-11 removal of
# the yearly-rain offsets) persists: every subsequent reading agrees with the
# "glitch". Without this, the guard nulls rain forever after a shift, because
# rejected rows store NULL and the comparison baseline never advances — the
# exact lockout that re-broke Crestview. One confirming reading at the new
# level rebaselines. Process-global like main.py's caches; single event loop,
# lost on restart (costs one extra confirming reading — fine).
_rain_reject: dict[str, tuple[float, float]] = {}
# Bounded like main.py's limiter maps: every rejected reading adds a MAC entry
# and entries are only removed when that MAC later takes a non-glitch path, so
# an ingest-token holder spraying synthetic device ids grows it without limit.
_RAIN_REJECT_MAX = 512
# A confirming reading must be at least this much later than the rejection it
# corroborates. rtl_433 frequently decodes the SAME radio transmission two or
# three times within a few seconds, and a burst of identical decodes is one
# observation, not two: in production a neighboring sensor on a colliding ID
# (constant 20.22 counter vs Crestview's 17.12) got its duplicate decode
# accepted as "confirmation" of itself.
#
# 300s for RAIN, not the original 90s. The 90s figure was calibrated against
# the ~60s STORAGE cadence — but this guard runs before the write-throttle,
# so it evaluates every ~16s relay POST, and the relay serves rain from a
# per-field cache. On 2026-08-19 the colliding neighbor monopolized that
# cache for ~2-3 minutes (twice in one day): a throttled post primed the
# pending rejection and a post 90s+ later "confirmed" it, storing the
# neighbor's 20.27 counter as fact on a station at 17.16. Each episode ran
# well under 5 minutes, so requiring the new level to hold for 300s of
# posts rejects them outright. A genuine level shift never reverts, so the
# only cost is ~5 minutes of nulled rain rows before a real shift confirms
# — and a steady climb never enters this path at all (in-allowance jumps
# aren't rejected in the first place).
_RAIN_CONFIRM_MIN_GAP_MS = 300_000
# Temperature keeps the shorter gap: temp jitters 0.1-0.3°F between posts,
# its guard uses a ±5°F same-level tolerance, and a swapped sensor should
# rebaseline quickly (R4-02 pinned 108s-after-first-rejection confirming).
# The rain failure mode above doesn't apply — a colliding temp reading is
# re-nulled each episode rather than permanently corrupting a counter that
# feeds rollups.
_TEMP_CONFIRM_MIN_GAP_MS = 90_000

# Levels that PROVED to be glitches. When a pending level-shift candidate is
# followed by a reading back at the old baseline, the candidate "fell back" —
# something a real level shift never does — so that value is remembered here
# (key -> (value_in, last_seen_ms)) and refused as a confirmation while
# fresh. This is what ends the RECURRING colliding-neighbor pattern: its
# counter barely moves between episodes, so after the first fall-back the
# same 20.27 can reappear all day (or monopolize the relay cache for any
# length of time) and never rebaseline the station. TTL runs from CREATION
# and is deliberately NOT refreshed by blocked confirmations — refreshing
# would let one stale reading during a genuine level shift shadow the new
# level forever (the full reasoning sits at the check in
# _confirms_rejected_level). Expiry means a station whose counter genuinely
# reaches that level someday isn't shadowed beyond 24h. Process-global like
# _rain_reject: lost on restart, costing one rejection/fall-back cycle —
# worst case a repeat colliding-neighbor episode within the restart's 300 s
# confirmation gap rebaselines once more (R5-26: accepted; persisting guard
# state to disk isn't worth the coupling for a once-per-restart cost).
_rain_tombstone: dict[str, tuple[float, float]] = {}
_RAIN_TOMBSTONE_TTL_MS = 24 * 3_600_000
_RAIN_TOMBSTONE_MAX = 512


def _record_rain_rejection(mac: str, value_in: float, ts_ms: float,
                           same_tol: float = 0.05) -> None:
    """Register a rejected reading as a pending level-shift candidate,
    evicting the oldest entry at the cap (losing one pending confirmation
    costs that device a single extra confirming reading).

    `same_tol` is the per-guard "same level" tolerance: 0.05 in for rain
    counters (stable between tips), ~5 °F for temperature — which jitters
    0.1–0.3 °F between posts, so the rain tolerance would advance the
    pending timestamp on EVERY reading and a sensor posting faster than the
    90 s gap could never rebaseline (temp nulled forever after a swap)."""
    prev = _rain_reject.get(mac)
    if prev is not None and ts_ms <= prev[1]:
        # An out-of-order (or replayed) packet must not roll the pending
        # rejection's timestamp backwards: lowering rej_ts would let a replay
        # of the NEWER original packet pass the strictly-later check and
        # self-confirm the spike it belongs to.
        return
    if prev is not None and abs(value_in - prev[0]) <= same_tol:
        # Same level seen again but not yet confirmable (e.g. within the
        # burst-dedup gap): keep the FIRST-SEEN timestamp. Advancing it on
        # every repeat would push the confirmation window ahead of a sensor
        # whose cadence is shorter than the gap, so a real level shift could
        # never confirm.
        return
    if len(_rain_reject) >= _RAIN_REJECT_MAX and mac not in _rain_reject:
        oldest = min(_rain_reject, key=lambda k: _rain_reject[k][1])
        del _rain_reject[oldest]
    _rain_reject[mac] = (value_in, ts_ms)


def _note_rain_fallback(key: str, ts_ms: float) -> None:
    """A reading back at the old baseline arrived while a level-shift
    candidate was pending: the candidate fell back, which a real level shift
    never does, so it was a glitch — remember its value so it can't confirm
    a later pending candidate (the recurring colliding-neighbor pattern).
    Call in place of the bare `_rain_reject.pop(key)` on the non-glitch
    path."""
    prev = _rain_reject.pop(key, None)
    if prev is None:
        return
    if len(_rain_tombstone) >= _RAIN_TOMBSTONE_MAX and key not in _rain_tombstone:
        oldest = min(_rain_tombstone, key=lambda k: _rain_tombstone[k][1])
        del _rain_tombstone[oldest]
    _rain_tombstone[key] = (prev[0], ts_ms)


def _confirms_rejected_level(mac: str, value_in: float, ts_ms: float,
                             max_rate_in_per_hr: float) -> bool:
    """True when `value_in` corroborates the previously REJECTED reading for
    this mac: at or above that level, the increment since the rejection is
    itself plausible rain for the elapsed time, and the level has not already
    proven itself a glitch by falling back (see _rain_tombstone). A one-shot
    spike fails this (the next reading falls back below the rejected level)."""
    tomb = _rain_tombstone.get(mac)
    if tomb is not None:
        tomb_val, tomb_ts = tomb
        if ts_ms - tomb_ts >= _RAIN_TOMBSTONE_TTL_MS:
            del _rain_tombstone[mac]
        elif abs(value_in - tomb_val) <= 0.05:
            # Fixed TTL from CREATION — deliberately not refreshed on
            # sightings. Refreshing looked attractive (the shadow would
            # outlive a neighbor that keeps transmitting) but inverts the
            # failure: one stale old-baseline reading arriving during a
            # GENUINE level shift tombstones the new level, and since every
            # subsequent real reading sits at that level, a refreshed
            # tombstone never expires — months of nulled rain in a dry
            # season (2026-08-20 review). Bounded at 24h, the worst case
            # either way is one day; a recurring neighbor beyond the TTL
            # still has to re-earn a rejection AND hold the cache for the
            # full 300s confirmation gap.
            return False
    prev = _rain_reject.get(mac)
    if prev is None:
        return False
    rej_val, rej_ts = prev
    # Strictly LATER observation required: a sender retrying the identical
    # rejected packet (same dateutc) has an increment of zero, which trivially
    # passes the plausibility check — the duplicate would confirm itself.
    # Corroboration means a NEW reading at the new level, not the same one
    # delivered twice.
    if ts_ms <= rej_ts:
        return False
    if ts_ms - rej_ts < _RAIN_CONFIRM_MIN_GAP_MS:
        # Too soon to be a distinct observation: duplicate decodes of one
        # radio transmission arrive seconds apart and must not corroborate
        # each other (see _RAIN_CONFIRM_MIN_GAP_MS).
        return False
    if value_in < rej_val - 0.05:          # fell back — it WAS a glitch
        return False
    elapsed_h = max((ts_ms - rej_ts) / 3_600_000.0, 1.0 / 3600.0)
    # The same allowance the rollup fold gives one step (day_rain.py):
    # a step accepted HERE as a level shift is one the fold refuses to
    # credit as rain (R23, the manual-counter-set finding).
    return (value_in - rej_val) <= (max_rate_in_per_hr * elapsed_h
                                    + _day_rain.RATE_SLACK_IN)


def _confirms_temp_level(key: str, value_f: float, ts_ms: float,
                         tolerance_f: float = 5.0) -> bool:
    """Temperature flavor of `_confirms_rejected_level`: a strictly-later,
    distinct (past the burst-dedup gap) reading within ±tolerance of the
    rejected value means the new level is real — a swapped/colliding sensor,
    not a one-shot decode glitch — and should rebaseline."""
    prev = _rain_reject.get(key)
    if prev is None:
        return False
    rej_val, rej_ts = prev
    if ts_ms <= rej_ts or ts_ms - rej_ts < _TEMP_CONFIRM_MIN_GAP_MS:
        return False
    return abs(value_f - rej_val) <= tolerance_f


def _dev_block(normalized: dict[str, Any]) -> dict[str, Any]:
    """The `device` block, or {} when a source sent something that isn't an
    object. Every caller here does .get() on it, so a bare string or list used
    to raise AttributeError → 500 instead of a 400."""
    dev = normalized.get("device")
    return dev if isinstance(dev, dict) else {}


def _device_label(normalized: dict[str, Any]) -> tuple[str | None, str | None]:
    """Pick a friendly name + location for the devices table.

    Returns (name, location) where `name` is:
      - the operator-supplied `device.name` if present (explicit POST field), OR
      - None — meaning "I have no explicit name; preserve whatever the row
        already has, and only fall back to an auto-derived name on first INSERT".

    The auto-derived fallback ("AcuRite Atlas" etc.) is built in upsert_device
    when row is brand new, NOT here, so a secondary source posting to an
    existing row (e.g. LilyGO posting to a row the Pi already named
    "AcuRite Atlas (SDR)") doesn't flip the name on every UPSERT."""
    dev = _dev_block(normalized)
    explicit_name = dev.get("name")
    # The same rule the rename route and the config restore apply: one
    # line, bounded, no control characters. A name that fails it is
    # DROPPED, never a refused reading: a `\r` posted with an ingest token
    # used to malform /metrics and make every alert email for that station
    # fail silently (2.1 pre-release review SEC-9).
    try:
        explicit_name = db.clean_display_name(explicit_name)
    except ValueError:
        explicit_name = None
    location = dev.get("location")
    try:
        location = db.clean_display_name(location)
    except ValueError:
        location = None
    return explicit_name, location


def _payload_coords(normalized: dict[str, Any]) -> dict[str, Any] | None:
    """Extract a source-provided lat/lon in the shape the iOS Device model reads
    (info.coords.coords.{lat,lon}), or None if the source didn't include one.
    Accepts either a flat {lat,lon} or a nested {coords:{lat,lon}} under the
    top-level or device block."""
    dev = _dev_block(normalized)
    raw = normalized.get("coords") or dev.get("coords") or {}
    if not isinstance(raw, dict):
        return None
    inner = raw.get("coords") if isinstance(raw.get("coords"), dict) else raw
    if not isinstance(inner, dict):
        return None
    # A bool is not a coordinate: float(True) is 1.0, and {"lat": true,
    # "lon": false} stored a place in the Gulf of Guinea.
    if isinstance(inner.get("lat"), bool) or isinstance(inner.get("lon"), bool):
        return None
    try:
        lat = float(inner["lat"])
        lon = float(inner["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    # R23: "nan", "inf" and 999 all parsed as floats and were stored, and
    # every reader downstream (forecast, NWS, the map beacon) took them
    # as a place. Not finite or off the globe is no location at all.
    if not valid_coords(lat, lon):
        return None
    return {"location": raw.get("location"), "coords": {"lat": lat, "lon": lon}}


def valid_coords(lat: float, lon: float) -> bool:
    """A real point on the globe: finite, |lat| <= 90, |lon| <= 180."""
    if isinstance(lat, bool) or isinstance(lon, bool):
        return False                    # float(True) is 1.0; a bool is not a place
    try:
        return (math.isfinite(lat) and math.isfinite(lon)
                and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0)
    except TypeError:
        return False


def _auto_device_name(normalized: dict[str, Any]) -> str:
    """Auto-generated name used ONLY on first INSERT of a device row."""
    dev = _dev_block(normalized)
    src = normalized.get("source") or "custom"
    if not isinstance(src, str):        # a non-string `source` broke .replace()
        src = "custom"
    model = dev.get("model")
    if not isinstance(model, str):      # ...and a non-string `model` broke .lower()
        model = None
    pretty = {
        "acurite-atlas": "AcuRite Atlas",
        "acurite-access": "AcuRite Access",
        "ecowitt": "Ecowitt",
        "ecowitt-cloud": "Ecowitt",
        "tempest": "Tempest",
        # The Mac app posts WITHOUT device.name unless the user typed one
        # (posting its default clobbered server-side names), so first inserts
        # from it land here — and "Davis Wll Local" is not a name to ship.
        "davis-wll-local": "Davis WeatherLink Live",
    }.get(src, src.replace("-", " ").title())
    composed = f"{pretty}{f' ({model})' if model and model.lower() not in pretty.lower() else ''}"
    # `device.model` is the poster's string, same as `device.name`: a
    # control character in it reaches the alert subject and kills that
    # station's mail (SEC-9's symptom through a second door, round-two
    # review BE-N3). Fall back to the source alone.
    # `source` is the poster's string too, so the fallback is validated
    # the same way, and a name that fails both ways is a fixed constant.
    for candidate in (composed, pretty):
        try:
            cleaned = db.clean_display_name(candidate)
        except ValueError:
            continue
        if cleaned:
            return cleaned
    return "Weather Station"


def _sea_level_pressure(abs_inhg: float, elevation_ft: float) -> float | None:
    """Absolute (station) pressure → sea-level equivalent via the standard-
    atmosphere barometric formula: slp = p * (1 - 0.0065*h/288.15)^-5.257,
    h in meters. Physics from the operator's actual elevation, not a raw
    additive offset — see settings.station_elevation_ft (the 1.3.2 rain-
    offset incident is why hand-tuned per-MAC constants are off the table).
    None when the result isn't a finite positive number (absurd elevation or
    a garbage reading must not store a poisoned value)."""
    try:
        base = 1.0 - 0.0065 * (elevation_ft * 0.3048) / 288.15
        if base <= 0:           # ~145k ft — not a weather station
            return None
        slp = abs_inhg * base ** -5.257
    except (TypeError, ValueError, OverflowError):
        return None
    return round(slp, 3) if math.isfinite(slp) and slp > 0 else None


def _pressure_absolute_macs() -> set[str]:
    """PRESSURE_ABSOLUTE_MACS (csv) → normalized colonized MACs. Parsed per
    call like main.py's PUBLIC_DASHBOARD_MACS handling — a non-MAC entry
    passes through format_mac unchanged and simply never matches a
    normalized device key."""
    raw = settings.pressure_absolute_macs or ""
    return {format_mac(p.strip()) for p in raw.split(",") if p.strip()}


def _is_gust_glitch(gust: float | None, speed: float | None,
                    min_mph: float, max_factor: float) -> bool:
    """A gust is a glitch if it's above `min_mph` AND exceeds `max_factor` ×
    the concurrent sustained wind speed — an implausible gust factor. Pure so
    it's unit-testable. Never flags a gust at/below the floor, or when the
    sustained speed is unknown."""
    if max_factor <= 0 or gust is None or gust <= min_mph:
        return False
    # Unknown sustained wind → can't judge the ratio, so never flag.
    # speed == 0 is the same situation, NOT a 100%-confidence glitch: a squall
    # front hitting a calm station legitimately reads 0 sustained with a real
    # 45 mph gust. Multiplying by zero would discard every gust above the floor
    # — exactly when gusts matter most — so treat 0 as unknown too.
    if speed is None or speed <= 0:
        return False
    return gust > speed * max_factor


def _uv_glitch_reason(uv: float | None, solar: float | None, *,
                      high_uv: float, high_max_solar: float,
                      dark_uv: float, dark_max_solar: float) -> str | None:
    """Why this UV reading cannot be true beside this solar radiation, or
    None. "low-sun": a high UV index under almost no sun. "dark": any real
    UV in the dark. Pure. Never judges a reading missing either value: a
    station without a solar sensor keeps its UV untouched. A threshold of
    0 or less turns its case off."""
    if isinstance(uv, bool) or isinstance(solar, bool):
        return None
    if not isinstance(uv, (int, float)) or not isinstance(solar, (int, float)):
        return None
    if high_uv > 0 and uv >= high_uv and solar < high_max_solar:
        return "low-sun"
    if dark_uv > 0 and uv >= dark_uv and solar < dark_max_solar:
        return "dark"
    return None


# mac -> (monotonic time asked, answer). "Has this station's solar sensor
# seen daylight lately?" is asked only when a UV reading is about to be
# dropped, but a station with a dead solar sensor asks on every daytime
# reading, so the answer is kept for ten minutes.
_SOLAR_ALIVE: dict[str, tuple[float, bool]] = {}
_SOLAR_ALIVE_TTL_S = 600.0
_SOLAR_ALIVE_MAX = 512


async def _solar_sensor_alive(mac: str, now_ms: int) -> bool:
    hit = _SOLAR_ALIVE.get(mac)
    if hit is not None and time.monotonic() - hit[0] < _SOLAR_ALIVE_TTL_S:
        return hit[1]
    since = now_ms - int(settings.ingest_uv_daylight_hours * 3_600_000)
    alive = await db.solar_seen_since(mac, since, now_ms,
                                      settings.ingest_uv_daylight_wm2)
    if len(_SOLAR_ALIVE) >= _SOLAR_ALIVE_MAX and mac not in _SOLAR_ALIVE:
        _SOLAR_ALIVE.clear()
    _SOLAR_ALIVE[mac] = (time.monotonic(), alive)
    return alive


def _require_ingest_token(token: str, client_host: str | None = None) -> str:
    """Authenticate and say WHICH credential class matched — "shared" (the
    INGEST_TOKEN env secret) or "minted" (a per-device token). The token
    auto-upgrade below keys off the distinction: only shared-token devices
    are offered an identity of their own."""
    if tokens_match(token, settings.ingest_token):
        return "shared"
    # App-minted per-device tokens (1.7): each board/poller can carry its
    # own revocable credential, so rotating or revoking one no longer
    # unpairs every other device (security review finding 4). The stamp
    # feeds the "last used" column the management UI shows.
    if tokens_match(token, db.ingest_token_cache()):
        db.touch_ingest_token(token)
        return "minted"
    # Log the rejection (rain/gust drops already log; auth failures were
    # the one silent denial). One line per failed request is bounded by
    # the body-size middleware + normal request handling, and gives the
    # operator the "why is my board's data missing?" answer.
    log.warning("ingest auth failed from %s (token %s)",
                client_host or "?", "present" if token else "missing")
    raise HTTPException(status_code=401, detail="invalid ingest token")


def _token_from_header(authorization: str | None,
                       x_ingest_token: str | None) -> str:
    """Pull the ingest token from either Authorization: Bearer or
    X-Ingest-Token. Missing both = empty string (will fail validation)."""
    if x_ingest_token: return x_ingest_token.strip()
    if authorization and authorization.startswith("Bearer "):
        return authorization.removeprefix("Bearer ").strip()
    return ""


# Per-(event-loop, MAC) locks for the write-throttle's check-then-insert.
# WeakKeyDictionary on the loop so locks never outlive the loop they bound to
# (each test's asyncio.run() gets fresh locks; nothing to reset in conftest).
# Entries are [lock, holders]: the production loop lives for the process
# lifetime, so without eviction every MAC an ingest-token holder ever posts
# leaves a Lock behind forever — an unbounded cache fed by request input. The
# holder count makes eviction safe: an entry is dropped only when the LAST
# task through it leaves, so concurrent tasks always share one lock object
# and mutual exclusion holds (all registry mutations happen on the loop with
# no await between read and write).
_THROTTLE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, list]]" = (
    weakref.WeakKeyDictionary())


class _throttle_lock:
    """`async with _throttle_lock(mac):` — per-(loop, MAC) mutex whose
    registry entry is removed once no task holds or awaits it."""

    def __init__(self, mac: str) -> None:
        self._mac = mac
        self._entry: list | None = None

    async def __aenter__(self) -> None:
        loop = asyncio.get_running_loop()
        per_loop = _THROTTLE_LOCKS.setdefault(loop, {})
        entry = per_loop.get(self._mac)
        if entry is None:
            entry = per_loop[self._mac] = [asyncio.Lock(), 0]
        entry[1] += 1
        self._entry = entry
        self._per_loop = per_loop
        try:
            await entry[0].acquire()
        except BaseException:
            # The awaiting task can be CANCELLED while blocked on acquire()
            # (client disconnect, shutdown mid-ingest). `async with` never
            # runs __aexit__ when __aenter__ raises, so without this the
            # holder count incremented above leaks and the registry entry
            # for this MAC is never evicted — an unbounded, request-fed
            # leak on the process-lifetime production loop.
            entry[1] -= 1
            if entry[1] == 0 and per_loop.get(self._mac) is entry:
                del per_loop[self._mac]
            self._entry = None
            raise

    async def __aexit__(self, *exc: object) -> None:
        entry = self._entry  # always set: `async with` pairs __aexit__ with __aenter__
        entry[0].release()
        entry[1] -= 1
        if entry[1] == 0 and self._per_loop.get(self._mac) is entry:
            del self._per_loop[self._mac]


# Metadata keys ignored when deciding whether a throttled-window reading
# carries genuinely new data: timestamps, the source tag, and the free-text
# lastRain marker all churn without representing a sensor field.
_THROTTLE_IGNORE = frozenset({"_source", "dateutc", "date", "tz", "lastRain"})


def _adds_field(new: dict[str, Any], prev: dict[str, Any]) -> bool:
    """True if `new` provides a non-null value for a sensor field that `prev`
    lacks (null or absent). Such a reading is a multi-source composite
    contribution and must be stored even inside the throttle window; a reading
    that only changes existing values can be safely coalesced.

    One exception: a MOVED rain counter (`yearlyrainin`, the lifetime counter
    an SDR source posts and the year-to-date the cloud ones do) is stored
    too. The rain rollups difference the stored counter, so coalescing a
    rise left the dashboard's and the WU upload's hour and day short until
    the next stored row (CodeRabbit, PR #103). It only moves when rain
    falls (or the gauge resets, which the rollups need to see as well), so
    a dry station coalesces exactly as before."""
    for k, v in new.items():
        if k in _THROTTLE_IGNORE or v is None:
            continue
        if prev.get(k) is None:
            return True
        if k == "yearlyrainin" and _counter_moved(v, prev[k]):
            return True
    return False


def _counter_moved(new: Any, old: Any) -> bool:
    try:
        return abs(float(new) - float(old)) > 1e-6
    except (TypeError, ValueError):
        return new != old


# ── Write-behind during the chart-index rebuild (2.0) ────────────────────
#
# The deferred idx_obs_chart build holds SQLite's write lock for minutes on
# a big archive. Every ingest POST in that window used to wait busy_timeout
# (10s) and then 500 "database is locked" — on 2026-09-01 that was ~5 min
# of lost readings in production, and each 500 counted toward a LilyGO's
# 401-wipe heuristic. While db.chart_index_rebuild_in_progress() is set,
# _do_ingest instead parks the WHOLE validated payload here, answers 200
# with "queued": true, and the lifespan re-runs _do_ingest on every parked
# payload once the build ends (drain_write_behind).
#
# WHY THE WHOLE PAYLOAD AND NOT THE ROW: _do_ingest's tail after the insert
# is not just the insert — the glitch guards read the last STORED row, the
# device upsert is itself a write, insert_observations folds the insights
# rollups in its own transaction, and the WU forward is scheduled after
# the commit. Queueing at the row level would have to replay each of those
# separately and keep them coherent; queueing the payload and re-running
# the function replays them in the order they run today, against the
# baseline as it stands at drain time (the queue preserves arrival order,
# so that baseline is the previous queued reading — exactly what a live
# post would have seen). The one deliberate omission is the per-device
# token auto-upgrade in the route wrapper: it writes a token row, and a
# board that asked during the build simply asks again on its next post.
_WRITE_BEHIND: deque[dict[str, Any]] = deque()
_WRITE_BEHIND_MAX = 5000
# Second bound (CodeRabbit, PR #35): the entry cap alone admits
# 5000 x INGEST_BODY_MAX_BYTES (64 KiB) of parked payloads, ~320 MB, which
# is more than the smallest Fly machines have. Sizes are the JSON length of
# the parked object, taken once at park time and kept by object identity —
# the payload dict lives in the queue for as long as its id is a key, so
# the id cannot be recycled underneath us — and forgotten when it leaves.
_WRITE_BEHIND_MAX_BYTES = 32 * 1024 * 1024
_WRITE_BEHIND_BYTES = 0
_WRITE_BEHIND_SIZE: dict[int, int] = {}
_WRITE_BEHIND_DROP_LOG_TS = 0.0
_WRITE_BEHIND_DROP_LOG_INTERVAL_S = 60.0


def write_behind_depth() -> int:
    return len(_WRITE_BEHIND)


def write_behind_bytes() -> int:
    return _WRITE_BEHIND_BYTES


def _write_behind_size(payload_obj: Any) -> int:
    try:
        return len(_json.dumps(payload_obj, separators=(",", ":"),
                               default=str))
    except Exception:
        return INGEST_BODY_MAX_BYTES     # unmeasurable: charge the cap


def _write_behind_park(payload_obj: dict[str, Any], *, front: bool) -> None:
    global _WRITE_BEHIND_BYTES
    size = _write_behind_size(payload_obj)
    _WRITE_BEHIND_SIZE[id(payload_obj)] = size
    _WRITE_BEHIND_BYTES += size
    (_WRITE_BEHIND.appendleft if front else _WRITE_BEHIND.append)(payload_obj)


def _write_behind_take(*, front: bool) -> dict[str, Any]:
    """Pop from either end and settle its byte charge. An entry a test
    appended straight onto the deque has no recorded size and settles 0."""
    global _WRITE_BEHIND_BYTES
    payload = _WRITE_BEHIND.popleft() if front else _WRITE_BEHIND.pop()
    _WRITE_BEHIND_BYTES -= _WRITE_BEHIND_SIZE.pop(id(payload), 0)
    return payload


def _enqueue_write_behind(payload_obj: dict[str, Any], mac: str) -> None:
    global _WRITE_BEHIND_DROP_LOG_TS
    dropped = 0
    incoming = _write_behind_size(payload_obj)
    while _WRITE_BEHIND and (
            len(_WRITE_BEHIND) >= _WRITE_BEHIND_MAX
            or _WRITE_BEHIND_BYTES + incoming > _WRITE_BEHIND_MAX_BYTES):
        evicted = _write_behind_take(front=True)
        # Its replay-failure count goes with it: the id is only a name
        # while the object is in the deque, and a later object at the same
        # address would inherit the count (CodeRabbit, PR #35).
        _WRITE_BEHIND_FAILURES.pop(id(evicted), None)
        dropped += 1
    if dropped:
        now = time.monotonic()
        if now - _WRITE_BEHIND_DROP_LOG_TS >= _WRITE_BEHIND_DROP_LOG_INTERVAL_S:
            _WRITE_BEHIND_DROP_LOG_TS = now
            log.warning("ingest write-behind queue full (%d entries / %d "
                        "bytes): dropped the oldest %d reading(s) — the "
                        "chart-index rebuild is outlasting the queue "
                        "(throttled: 1 line/min)",
                        _WRITE_BEHIND_MAX, _WRITE_BEHIND_MAX_BYTES, dropped)
    _write_behind_park(payload_obj, front=False)
    log.debug("ingest queued behind the chart-index rebuild: %s (depth %d, "
              "%d bytes)", mac, len(_WRITE_BEHIND), _WRITE_BEHIND_BYTES)


# A parked reading was answered 200 (`queued: true`): the sender was told
# not to retry, so the queue is the only copy. A replay that fails for a
# reason other than the lock (R18 finding 4: a transient filesystem or
# SQLite error, an exception in a post-insert side effect) used to drop it
# on the spot. It is re-parked at the FRONT and the drain pauses for the
# caller's next attempt, up to this many failures per reading; only then
# is it dropped, with the reason. A deterministic validation failure
# (HTTPException) is still dropped at once, as its live POST would have
# been 4xx'd.
_WRITE_BEHIND_MAX_REPLAY_FAILURES = 3
_WRITE_BEHIND_FAILURES: dict[int, int] = {}


async def drain_write_behind(batch: int = 200) -> int:
    """Re-run _do_ingest on every parked payload, oldest first, yielding to
    the loop between batches. Stops early (payloads stay parked, in order)
    if another build starts, the database is still locked, or a replay
    failed unexpectedly — the caller re-drains after the next attempt. A
    payload that fails validation is logged and dropped, as its live POST
    would have been 4xx'd."""
    global _WRITE_BEHIND_BYTES
    flushed = 0
    since_yield = 0
    while _WRITE_BEHIND:
        if db.chart_index_rebuild_in_progress():
            break
        payload = _write_behind_take(front=True)
        try:
            res = await _do_ingest(payload)
        except HTTPException as e:
            log.warning("queued ingest dropped on drain (%s): %s",
                        e.status_code, e.detail)
            _WRITE_BEHIND_FAILURES.pop(id(payload), None)
            continue
        except Exception as e:
            if db.is_lock_error(e):
                _write_behind_park(payload, front=True)
                log.warning("write-behind drain paused: database still "
                            "locked (%d parked)", len(_WRITE_BEHIND))
                break
            failures = _WRITE_BEHIND_FAILURES.get(id(payload), 0) + 1
            if failures >= _WRITE_BEHIND_MAX_REPLAY_FAILURES:
                _WRITE_BEHIND_FAILURES.pop(id(payload), None)
                log.exception("queued ingest failed on drain %d times; "
                              "reading dropped", failures)
                continue
            _WRITE_BEHIND_FAILURES[id(payload)] = failures
            _write_behind_park(payload, front=True)
            log.exception("queued ingest failed on drain (attempt %d of %d); "
                          "reading kept, drain paused (%d parked)", failures,
                          _WRITE_BEHIND_MAX_REPLAY_FAILURES, len(_WRITE_BEHIND))
            break
        _WRITE_BEHIND_FAILURES.pop(id(payload), None)
        if res.get("queued"):
            # The flag flipped on between our check and _do_ingest's:
            # it re-parked itself at the BACK (and nothing awaited since,
            # so it is still the tail). Take that exact entry back and put
            # it at the FRONT so arrival order survives, then let the
            # caller retry later. Not deque.remove(): that matches by
            # EQUALITY and would pull an earlier identical payload — a
            # device retrying the same body — out of order instead.
            for i in range(len(_WRITE_BEHIND) - 1, -1, -1):
                if _WRITE_BEHIND[i] is payload:
                    del _WRITE_BEHIND[i]
                    _WRITE_BEHIND_BYTES -= _WRITE_BEHIND_SIZE.pop(id(payload), 0)
                    break
            _write_behind_park(payload, front=True)
            break
        flushed += 1
        since_yield += 1
        if since_yield >= batch:
            since_yield = 0
            await asyncio.sleep(0)
    if flushed:
        log.info("ingest write-behind drained %d reading(s); %d parked",
                 flushed, len(_WRITE_BEHIND))
    return flushed


async def _do_ingest(payload_obj: Any) -> dict[str, Any]:
    if not isinstance(payload_obj, dict):
        raise HTTPException(status_code=400, detail="payload must be a JSON object")
    dev = _dev_block(payload_obj)
    raw_id = dev.get("id") or ""
    mac = format_mac(str(raw_id))
    if not mac:
        raise HTTPException(status_code=400, detail="device.id required")
    if "|" in mac:
        # '|' is the guard-state key separator (mac + "|tempf"): a device id
        # containing it would share glitch-guard state with another device
        # (CODE_REVIEW_R5 R5-24). No legitimate hub id carries one.
        raise HTTPException(status_code=400,
                            detail="device.id must not contain '|'")
    flat = _flatten(payload_obj)
    if not flat:
        raise HTTPException(status_code=400, detail="missing or invalid timestamp_utc")
    raw_dateutc = flat.pop("_raw_dateutc", flat.get("dateutc"))
    if db.chart_index_rebuild_in_progress():
        # Validated shape, but the database is behind a minutes-long
        # CREATE INDEX: park the payload and answer 200 (see the
        # write-behind note above). Nothing below this line runs now —
        # it all re-runs on drain, in arrival order.
        _enqueue_write_behind(payload_obj, mac)
        return {"ok": True, "mac": mac, "inserted": 0,
                "ts_ms": flat["dateutc"], "throttled": False, "queued": True}

    # Elevation-based sea-level correction BEFORE the plausibility bands
    # (CodeRabbit, round 2): a configured absolute-pressure station above
    # ~6,000 ft legitimately reads under the 24 inHg sea-level-relative
    # floor, so banding first would null the reading and the correction
    # would never see it. Corrected values are then judged by the relative
    # band; baromabsin keeps the true absolute reading (15 inHg floor).
    elev_ft = settings.station_elevation_ft
    if (elev_ft != 0 and flat.get("baromrelin") is not None
            and mac in _pressure_absolute_macs()):
        slp = _sea_level_pressure(flat["baromrelin"], elev_ft)
        if slp is not None:
            flat["baromabsin"] = flat["baromrelin"]
            flat["baromrelin"] = slp

    # The operator's own corrections first (2.4 item 7), because
    # everything below this line — the plausibility bands, the relative
    # guards, the derivations — should be judging the number the station
    # is understood to be reporting, not the one it happens to print.
    # What was applied rides in data_json, so a row can always be turned
    # back into what the sensor actually said.
    applied = await calibration.correct(mac, flat)
    if "feelsLike" in calibration.rederived(applied):
        # The console's feels-like was just replaced by OUR derivation,
        # so the band rule below must treat it as ours: a derivation
        # whose input the bands then null is never stored, whoever
        # first computed it (CodeRabbit, PR #40).
        flat["_feels_derived"] = True

    # Physical plausibility bands next (records QC): decode garbage — values
    # beyond world-record extremes — is nulled field-by-field before it can
    # reach records, rollups, alerts or the relative guards below (whose
    # baselines it would poison).
    feels_derived = bool(flat.pop("_feels_derived", False))
    if settings.ingest_plausibility_bands:
        dropped = _apply_plausibility_bands(flat)
        if dropped:
            log.warning("implausible values dropped for %s: %s",
                        mac, ", ".join(dropped))
            # 2.5 (C4): counted, not just logged, for the sensor checks card.
            db.note_rejections(mac, dropped)
            # A feels-like the backend derived from an input the bands just
            # nulled is garbage that happened to land in-band (tempf=85 with
            # humidity=-5 → a plausible-looking 92.9 °F) — never store a
            # derivation whose inputs didn't survive. Source-provided
            # feels-like answers to its own band only.
            # windspeedmph too: wind chill derives from wind speed on cold
            # readings, so a banded wind input poisons the derivation the
            # same way banded temp/humidity do.
            if feels_derived and any(
                    d.startswith(("tempf=", "humidity=", "windspeedmph="))
                    for d in dropped):
                flat["feelsLike"] = None

    # Indoor dew point (2.0, field idea): derived exactly the way the
    # outdoor one is, for consoles that report indoor temp+humidity but no
    # indoor dew of their own — "72° / 56%" needs a translation before it
    # says anything about comfort or about whether opening up adds
    # moisture. AFTER the plausibility bands, so it only derives from
    # inputs that survived them (the feels-like rule, applied to the
    # sibling derivation). A console that sends its own dewPointin keeps
    # it untouched.
    if (flat.get("dewPointin") is None
            and flat.get("tempinf") is not None
            and flat.get("humidityin") is not None):
        from . import derived as _derived
        _din = _derived.dew_point_f(flat["tempinf"], flat["humidityin"])
        # Derived AFTER the bands, so band the result here: in-band inputs
        # (tempinf is allowed to 150) can still produce a dew point far
        # above anything a room has ever had (R17 #6).
        _lo, _hi = _PLAUSIBLE_BANDS["dewPointin"]
        if _din is not None and _lo <= _din <= _hi:
            flat["dewPointin"] = round(_din, 1)

    # Outdoor dew point, same rule (2026-09-02, first real Ecowitt device):
    # a GW3000 + WS90 posts tempf and humidity but no dew point, and the
    # Dashboard's Dew Point tile, the muggy/comfort words and the
    # indoor-vs-outdoor notable all sat empty. AWN and Tempest send their
    # own; a console's value is never overwritten.
    if (flat.get("dewPoint") is None
            and flat.get("tempf") is not None
            and flat.get("humidity") is not None):
        from . import derived as _derived
        _dout = _derived.dew_point_f(flat["tempf"], flat["humidity"])
        _lo, _hi = _PLAUSIBLE_BANDS["dewPoint"]
        if _dout is not None and _lo <= _dout <= _hi:
            flat["dewPoint"] = round(_dout, 1)

    # Reject SDR rain-decode glitches: a sudden spike in cumulative yearly
    # rain that's physically impossible for the elapsed time. Real rain ramps
    # gradually; a glitch jumps for one reading then the counter returns to its
    # true value. We compare to the last *good* reading ("before" corroboration)
    # — since a dropped glitch is stored NULL, the next real reading resumes from
    # the good value, so isolated spikes drop cleanly without an "after" lookup.
    max_rate = settings.ingest_max_rain_rate_in_per_hr
    if flat.get("yearlyrainin") is not None and max_rate > 0:
        prev = await db.last_yearly_rain(mac)
        if prev is not None:
            last_val, last_ts = prev
            jump = flat["yearlyrainin"] - last_val
            elapsed_h = (flat["dateutc"] - last_ts) / 3_600_000.0
            if _is_rain_glitch(jump, elapsed_h, max_rate):
                if _confirms_rejected_level(mac, flat["yearlyrainin"],
                                            raw_dateutc, max_rate):
                    # Second consecutive reading at the new level: this is a
                    # level shift, not a spike. Accept and rebaseline.
                    log.warning(
                        "rain level shift ACCEPTED for %s: %.2f→%.2f in "
                        "(confirmed by consecutive readings)", mac, last_val,
                        flat["yearlyrainin"])
                    _rain_reject.pop(mac, None)
                else:
                    _record_rain_rejection(mac, flat["yearlyrainin"],
                                           raw_dateutc)
                    log.warning(
                        "rain glitch dropped for %s: +%.2f in over %.3f h "
                        "— %.2f→%.2f (will accept if the next reading "
                        "confirms)", mac, jump, elapsed_h, last_val,
                        flat["yearlyrainin"])
                    for k in ("yearlyrainin", "hourlyrainin", "eventrainin",
                              "dailyrainin", "weeklyrainin", "monthlyrainin"):
                        flat[k] = None
            else:
                # In-band reading at (or plausibly above) the old baseline:
                # any pending candidate just fell back — tombstone it so the
                # same value can't confirm a later episode.
                _note_rain_fallback(mac, raw_dateutc)

    # Same spike guard for the DAILY rain bucket (1.5, records QC): a decode
    # glitch can spike daily_in while the yearly counter stays sane — the
    # "3.58-inch day" class that reaches the daily-rain record untouched by
    # the yearly guard above. Midnight resets are negative jumps, which
    # _is_rain_glitch ignores. Same level-shift rebaseline: one confirming
    # reading at the new level accepts it (a real cloudburst confirms on the
    # next reading and costs a single nulled row).
    if flat.get("dailyrainin") is not None and max_rate > 0:
        daily_key = mac + "|dailyrainin"
        prev = await db.last_metric_value(mac, "dailyrainin")
        if prev is not None and flat["dateutc"] <= prev[1]:
            # Out-of-order/replayed packet: judging it against the NEWER
            # baseline reads a legitimate old value as a spike — worst case
            # a delayed pre-midnight rain row arriving after the post-reset
            # 0.0. Store as-is (the plausibility bands already vetted it)
            # and leave any pending rejection untouched.
            prev = None
        if prev is not None:
            last_val, last_ts = prev
            jump = flat["dailyrainin"] - last_val
            elapsed_h = (flat["dateutc"] - last_ts) / 3_600_000.0
            if _is_rain_glitch(jump, elapsed_h, max_rate):
                if _confirms_rejected_level(daily_key, flat["dailyrainin"],
                                            raw_dateutc, max_rate):
                    log.warning(
                        "daily-rain level shift ACCEPTED for %s: %.2f→%.2f in "
                        "(confirmed by consecutive readings)", mac, last_val,
                        flat["dailyrainin"])
                    _rain_reject.pop(daily_key, None)
                else:
                    _record_rain_rejection(daily_key, flat["dailyrainin"],
                                           raw_dateutc)
                    log.warning(
                        "daily-rain glitch dropped for %s: +%.2f in over "
                        "%.3f h — %.2f→%.2f (will accept if the next reading "
                        "confirms)", mac, jump, elapsed_h, last_val,
                        flat["dailyrainin"])
                    # Null the sub-yearly buckets from the same decode; the
                    # yearly counter answered its own guard above.
                    for k in ("dailyrainin", "hourlyrainin", "eventrainin",
                              "weeklyrainin", "monthlyrainin"):
                        flat[k] = None
            else:
                _note_rain_fallback(daily_key, raw_dateutc)

    # Temperature-jump guard (1.5, records QC — see ingest_max_temp_jump_f):
    # a reading impossibly far from the device's last stored temperature is a
    # decode glitch or a colliding transmitter. Same rebaseline contract as
    # the rain guards: a persistent new level (swapped sensor) is accepted on
    # the second consecutive sighting.
    max_jump = settings.ingest_max_temp_jump_f
    if flat.get("tempf") is not None and max_jump > 0:
        temp_key = mac + "|tempf"
        prev = await db.last_metric_value(mac, "tempf")
        if prev is not None and flat["dateutc"] <= prev[1]:
            # Same out-of-order rule as the daily-rain guard above.
            prev = None
        if prev is not None:
            last_val, last_ts = prev
            delta = abs(flat["tempf"] - last_val)
            elapsed_h = max((flat["dateutc"] - last_ts) / 3_600_000.0,
                            1.0 / 3600.0)
            if delta > max_jump + 60.0 * elapsed_h:
                if _confirms_temp_level(temp_key, flat["tempf"], raw_dateutc):
                    log.warning(
                        "temperature level shift ACCEPTED for %s: "
                        "%.1f→%.1f °F (confirmed by consecutive readings)",
                        mac, last_val, flat["tempf"])
                    _rain_reject.pop(temp_key, None)
                else:
                    _record_rain_rejection(temp_key, flat["tempf"], raw_dateutc,
                                           same_tol=5.0)
                    log.warning(
                        "temperature glitch dropped for %s: %.1f→%.1f °F over "
                        "%.3f h (will accept if the next reading confirms)",
                        mac, last_val, flat["tempf"], elapsed_h)
                    # feels-like and dew point derive from the same decode.
                    for k in ("tempf", "feelsLike", "dewPoint"):
                        flat[k] = None
            else:
                _rain_reject.pop(temp_key, None)

    # Drop a spurious wind gust (see settings.ingest_gust_*). A gust wildly
    # higher than the concurrent sustained wind is a sensor glitch — nulling it
    # stops false high-wind alerts and keeps it out of the peak-gust record.
    if _is_gust_glitch(flat.get("windgustmph"), flat.get("windspeedmph"),
                       settings.ingest_gust_min_mph, settings.ingest_gust_max_factor):
        log.warning("gust glitch dropped for %s: %.1f mph gust vs %.1f mph "
                    "sustained", mac, flat["windgustmph"], flat.get("windspeedmph") or 0.0)
        flat["windgustmph"] = None

    # UV without sun (see settings.ingest_uv_*; matt151617, mirror PR #11).
    # After the bands, so a solar value they refused judges nothing. A
    # station whose solar sensor has stored no daylight for two days is
    # let off: its dark reading proves nothing about the sun.
    if settings.ingest_uv_solar_guard:
        uv_why = _uv_glitch_reason(
            flat.get("uv"), flat.get("solarradiation"),
            high_uv=settings.ingest_uv_high,
            high_max_solar=settings.ingest_uv_high_max_solar,
            dark_uv=settings.ingest_uv_dark,
            dark_max_solar=settings.ingest_uv_dark_max_solar)
        if uv_why is not None and await _solar_sensor_alive(mac, flat["dateutc"]):
            log.warning("uv glitch dropped for %s: UV %.1f with %.0f W/m² "
                        "solar (%s)", mac, flat["uv"],
                        flat["solarradiation"], uv_why)
            db.note_rejections(mac, [f"uv={flat['uv']:g}({uv_why})"])
            flat["uv"] = None

    # (Elevation-based sea-level correction moved ABOVE the plausibility
    # bands — see the top of this function.)

    explicit_name, location = _device_label(payload_obj)
    auto_name = _auto_device_name(payload_obj)
    inner_info: dict[str, Any] = {
        "name": explicit_name or auto_name,
        "location": location,
        "source": payload_obj.get("source"),
    }
    # Stamp the operator's configured home location onto devices whose source
    # doesn't report coordinates (SDR relays, the local WLL poller). Without a
    # location the iOS sunrise/sunset + forecast + UV features have nothing to
    # work from and fall back to (0,0). forecast_lat/lon is the single source
    # of "where am I", so it stays correct no matter which poller is active.
    coords_from_payload = _payload_coords(payload_obj)
    if coords_from_payload is not None:
        inner_info["coords"] = coords_from_payload
    elif settings.forecast_lat is not None and settings.forecast_lon is not None:
        inner_info["coords"] = {
            "location": location,
            "coords": {"lat": settings.forecast_lat, "lon": settings.forecast_lon},
        }
    info = {
        # `name` here is the operator-explicit value (None if not provided).
        # `info.auto_name` is the fallback used only on first INSERT.
        "name": explicit_name,
        "auto_name": auto_name,
        "info": inner_info,
        "lastData": flat,
    }
    # New-device probation. A MAC that looks like a bit-flipped twin of a
    # device we already know has to be seen repeatedly before it earns a row
    # — one corrupt 433 MHz packet once minted a phantom Atlas that then
    # emailed a device-down alert about a station that never existed. A
    # genuinely new MAC is admitted immediately, so ordinary setup is
    # unaffected. See app/device_probation.py.
    if not await _admit_device(mac):
        # 200, not an error: the sender is behaving correctly and a 4xx would
        # make a LilyGO count it toward its 401-wipe heuristic. `quarantined`
        # is how a caller can tell this reading was dropped on purpose.
        source_status.record_success("custom-ingest", rows=0)
        return {"ok": True, "mac": mac, "inserted": 0,
                "ts_ms": flat["dateutc"], "throttled": False,
                "quarantined": True}

    # Always refresh the device row (lastData / live view) so throttling the
    # history write below never staleness the dashboard.
    await db.upsert_device(mac, info)

    # History-write throttle: drop a reading that lands within
    # ingest_min_interval_seconds of the last STORED row for this device,
    # unless it contributes a field that row was missing (multi-source
    # composite). See settings.ingest_min_interval_seconds.
    row = {**flat, "_source": _truncate_source(payload_obj)}
    min_interval_ms = settings.ingest_min_interval_seconds * 1000
    if min_interval_ms > 0:
        # Check-then-insert across two connections is a race: two concurrent
        # posts for the same MAC both see the same "last stored" row, both
        # pass the check, and both insert. Serialize per MAC. The lock map is
        # keyed on the running event loop (an asyncio.Lock binds to the first
        # loop that awaits it, and the test suite runs asyncio.run() per test
        # — see the _PUBLIC_DASH_LOCK note in main.py).
        async with _throttle_lock(mac):
            store = True
            last = await db.last_stored_observation(mac)
            if last is not None:
                last_ts, last_data = last
                recent = 0 <= flat["dateutc"] - last_ts < min_interval_ms
                if recent and not _adds_field(flat, last_data):
                    store = False
            inserted = await db.insert_observations(mac, [row]) if store else 0
    else:
        store = True
        inserted = await db.insert_observations(mac, [row])
    # Custom ingest is a push path — nothing polls it, so without this the
    # source reports unhealthy forever even while boards and pollers are
    # posting successfully. A throttled write still counts as the source
    # working; `rows` distinguishes stored from merely received.
    source_status.record_success("custom-ingest", rows=inserted)
    # Forward to Weather Underground (1.5) — scheduled only AFTER every DB
    # write above has committed, as a fire-and-forget task, so a slow or
    # failing WU call can never block or fail this request. No-ops unless the
    # device has upload enabled + station + key configured, and wu_upload
    # throttles per mac (so even history-throttled readings may schedule —
    # they're still fresh data). Copy `flat`: the task runs after we return.
    wu_upload.schedule(mac, dict(flat))
    return {"ok": True, "mac": mac, "inserted": inserted,
            "ts_ms": flat["dateutc"], "throttled": not store}


# Per-request body size cap. A normal observation is ~500 bytes; even a
# rich Atlas message with lightning + battery + RSSI tops out around 2 KB.
# 64 KiB is generous headroom while making it impossible for a misbehaving
# source to OOM the worker by streaming megabytes into a single ingest.
INGEST_BODY_MAX_BYTES = 64 * 1024
# Trim the persisted source-object copy to this so a single fat _source
# can't bloat the observations table indefinitely. Loses bonus diagnostic
# fields but never drops the flat data we actually render in iOS.
INGEST_SOURCE_MAX_BYTES = 16 * 1024


async def _parse_json_body(request: Request) -> Any:
    """Parse a request body as JSON, returning a 400 on malformed input
    instead of letting FastAPI surface it as a 500. Also rejects Python's
    non-standard NaN/Infinity literals that some decoders emit, since
    they'd serialize back to non-JSON-compliant numbers downstream.
    Enforces a size cap to bound worker memory."""
    # Cheap early-reject via Content-Length so we don't read the body at
    # all when a misbehaving client claims an absurd size.
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > INGEST_BODY_MAX_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"body too large; max {INGEST_BODY_MAX_BYTES} bytes")
        except ValueError:
            pass  # Malformed Content-Length — fall through to the read check.
    body = await request.body()
    if len(body) > INGEST_BODY_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"body too large; max {INGEST_BODY_MAX_BYTES} bytes")
    if not body:
        raise HTTPException(status_code=400, detail="empty body")
    try:
        return _json.loads(body, parse_constant=lambda _: None)
    except _json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"invalid JSON: {e.msg}")
    except RecursionError:
        # "[[[[…" raises RecursionError, not JSONDecodeError — still a 400.
        raise HTTPException(status_code=400,
                            detail="invalid JSON: too deeply nested")


def _probation_now_ms() -> int:
    """SERVER clock for probation sighting spacing — patchable in tests.
    The device-claimed timestamp must play no role here: a replayed backfill
    with crafted dateutc values could space its "sightings" perfectly and
    mint a phantom device with zero real-time presence (CODE_REVIEW_R5
    R5-25). Real-time evidence is the entire point of probation."""
    return int(time.time() * 1000)


async def _admit_device(mac: str) -> bool:
    """False when this reading is from a MAC still serving probation.

    Returns True for every device we already know (the overwhelmingly common
    path, one indexed lookup) and for any unknown MAC that is not a near
    neighbour of an existing one.
    """
    needed = settings.device_confirm_suspect_hits
    if needed <= 0:
        return True
    known = await db.list_device_macs()
    if any(k.upper() == mac.upper() for k in known):
        return True

    suspect = device_probation.suspect_of(
        mac, known, settings.device_confirm_max_bits)
    if suspect is None:
        log.info("new device %s admitted (no similar device known)", mac)
        return True

    now_ms = _probation_now_ms()
    prior = await db.get_pending_device(mac) or {}
    # A pending row older than the TTL is history, not evidence: the read
    # path had no staleness check and bump's global prune runs AFTER decide()
    # already computed hits, re-inserting the carried count fresh — so the
    # same recurring bit-flip arriving every couple of weeks still summed to
    # admission over months, minting the phantom device (and its eventual
    # false device-down alert) that probation exists to stop (2026-08-20
    # review). Counting restarts from zero once the trail has gone cold.
    ttl_ms = int(settings.device_confirm_ttl_hours * 3_600_000)
    last_ms = prior.get("last_ms")
    if isinstance(last_ms, (int, float)) and now_ms - last_ms >= ttl_ms:
        prior = {}
    verdict = device_probation.decide(
        prior_hits=int(prior.get("hits") or 0),
        prior_ms=prior.get("last_ms"),
        now_ms=now_ms,
        suspect=suspect,
        needed=needed,
        min_gap_ms=int(settings.device_confirm_min_gap_seconds * 1000),
    )
    if verdict.admit:
        await db.clear_pending_device(mac)
        log.warning(
            "admitting %s after %d confirmed sightings — it closely resembles "
            "%s, so if these are the same station the extra row is a decoder "
            "problem worth investigating", mac, verdict.hits, suspect)
        return True

    await db.bump_pending_device(
        mac, now_ms, verdict.hits, suspect, verdict.counted,
        ttl_ms=int(settings.device_confirm_ttl_hours * 3_600_000))
    log.warning(
        "quarantining %s: looks like a corrupted %s (%d/%d confirmed "
        "sightings). Reading dropped.",
        mac, suspect, verdict.hits, verdict.needed)
    return False


def _truncate_source(payload_obj: dict[str, Any]) -> dict[str, Any]:
    """Drop the _source copy down to INGEST_SOURCE_MAX_BYTES of JSON.
    Strategy: serialize once, check size; if over, replace with a small
    marker dict that retains key identifying fields (source tag, device
    block, timestamp) so we can still trace the row's provenance."""
    raw = _json.dumps(payload_obj, separators=(",", ":"))
    if len(raw) <= INGEST_SOURCE_MAX_BYTES:
        return payload_obj
    return {
        "_truncated": True,
        "_original_bytes": len(raw),
        "source": payload_obj.get("source"),
        "device": payload_obj.get("device"),
        "timestamp_utc": payload_obj.get("timestamp_utc"),
    }


# ── Token auto-upgrade (1.7) ─────────────────────────────────────────────
# A device on the SHARED token opts in by sending `X-Token-Upgrade: request`
# (the firmware sends it whenever its stored token isn't zwi_-shaped). The
# server mints a per-device token labeled after the station and hands it
# back in the ingest response — the one channel the device already trusts
# (server-authenticated TLS) and is already authenticated on. Delivery is
# idempotent: the SAME token comes back on every flagged post until the
# device first authenticates with it (adoption), and again later if the
# device loses its storage and falls back to the shared token — so a wiped
# board self-heals onto its original identity. This is also how NEW users
# get per-device tokens from the first boot, with nothing to set up.

async def _token_upgrade_step(kind: str, presented: str, mac: str,
                              wants_upgrade: bool) -> str | None:
    """Returns the token to embed as `assign_ingest_token`, or None."""
    if kind == "minted":
        # Adoption: this mac is now using the token we assigned it.
        # Cache lookup first — the common case (no pending assignment)
        # must cost a dict miss, not a query, at board cadence. The
        # constant-time compare is the invariant-suite bright line for
        # presented credentials, even though both sides here already
        # passed digest verification upstream.
        assigned = db.unadopted_assignment_token(mac)
        if assigned is not None and tokens_match(presented, assigned):
            await db.mark_ingest_assignment_adopted(mac, int(time.time() * 1000))
            log.info("token upgrade adopted by %s", mac)
        return None
    if not wants_upgrade:
        return None
    now_ms = int(time.time() * 1000)
    existing = await db.get_ingest_assignment(mac)
    # Bound auto-minting (CodeRabbit, PR #27): a shared-token holder can
    # post arbitrary device ids, and each would otherwise mint a PERSISTED
    # credential that survives an INGEST_TOKEN rotation — defeating the
    # rotation story and growing ingest_tokens without limit. Re-delivery
    # of an existing assignment stays allowed at the cap (it mints
    # nothing); the cap itself is generous next to any real fleet.
    if existing is None and await db.count_ingest_assignments() >= 50:
        log.warning("token upgrade refused for %s: assignment cap reached",
                    mac)
        return None
    if existing and existing["token"] in db.ingest_token_cache():
        # Re-deliver (pre-adoption retries, or NVS-loss recovery). If the
        # operator REVOKED the assigned token, fall through and mint fresh
        # — a revoked credential must never be resurrected.
        return existing["token"]
    token = "zwi_" + _secrets.token_hex(16)
    name_row = await db.get_device_name(mac)
    label = f"{name_row or mac} (auto)"
    await db.add_ingest_token(token, label, now_ms)
    await db.set_ingest_assignment(mac, token, now_ms)
    log.info("token upgrade minted for %s (%s)", mac, label)
    return token


# Token in header so it never appears in proxy/access logs.
@router.post("/ingest/custom")
async def ingest_custom_header(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_ingest_token: Annotated[str | None, Header(alias="X-Ingest-Token")] = None,
    x_token_upgrade: Annotated[str | None, Header(alias="X-Token-Upgrade")] = None,
) -> dict[str, Any]:
    presented = _token_from_header(authorization, x_ingest_token)
    kind = _require_ingest_token(
        presented, request.client.host if request.client else None)
    result = await _do_ingest(await _parse_json_body(request))
    mac = result.get("mac")
    # No credential for a device probation hasn't admitted (CodeRabbit,
    # PR #27): _do_ingest 200s quarantined posts (so boards don't count
    # them toward the 401-wipe heuristic), but a quarantined MAC must not
    # walk away with a persisted token. A QUEUED post (chart-index build
    # in progress) skips the upgrade too: minting is a write, and the
    # board re-asks on its next post anyway.
    if mac and not result.get("quarantined") and not result.get("queued"):
        assigned = await _token_upgrade_step(
            kind, presented, mac, wants_upgrade=bool(x_token_upgrade))
        if assigned:
            result["assign_ingest_token"] = assigned
    return result

# (Legacy path-form `/ingest/custom/{token}` was removed 2026-05-21. The
# only consumer was the retired hub-relay container; tokens in URLs leak
# to proxy/access logs. Use the header form above for all new ingest.)


@router.post("/ingest/ecowitt")
async def ingest_ecowitt(
    request: Request,
    token: str = "",
    authorization: Annotated[str | None, Header()] = None,
    x_ingest_token: Annotated[str | None, Header(alias="X-Ingest-Token")] = None,
) -> dict[str, Any]:
    """Ecowitt "Customized" upload (1.9): the gateway POSTs its documented
    form-encoded protocol straight to us on the LAN. Point the gateway at
    this path with `?token=<ingest token>` — Ecowitt firmware can set the
    upload PATH but never an HTTP header, so the query parameter is the
    only credential channel this hardware has. That reintroduces a URL-
    borne token for exactly this route (see the removal note above): a
    deliberate, hardware-forced exception, scoped to the same INGEST_TOKEN
    / minted-token check as everything else, and the header forms still
    win when present so bridges/tests never need the query form. No token
    auto-upgrade here: the upgrade contract needs X-Token-Upgrade, which
    this hardware can also never send."""
    presented = _token_from_header(authorization, x_ingest_token) or token.strip()
    _require_ingest_token(
        presented, request.client.host if request.client else None)
    from . import ecowitt
    form = await request.form()
    normalized = ecowitt.normalize(dict(form))
    if normalized is None:
        raise HTTPException(
            status_code=400,
            detail="not an Ecowitt upload (PASSKEY and dateutc required)")
    return await _do_ingest(normalized)


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    global _WRITE_BEHIND_BYTES, _WRITE_BEHIND_DROP_LOG_TS
    _rain_reject.clear()
    _rain_tombstone.clear()
    _SOLAR_ALIVE.clear()
    _THROTTLE_LOCKS.clear()
    _WRITE_BEHIND.clear()
    _WRITE_BEHIND_SIZE.clear()
    _WRITE_BEHIND_FAILURES.clear()
    _WRITE_BEHIND_BYTES = 0
    _WRITE_BEHIND_DROP_LOG_TS = 0.0
