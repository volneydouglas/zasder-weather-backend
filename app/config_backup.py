"""Export / restore the operator-configured state of a backend.

Everything a self-hoster sets up by hand and would have to rebuild from
memory if the server were lost: alert recipients and thresholds, per-device
monitoring, threshold rules, and device locations. A real user's backend
crash-looped this week and would have taken all of it with it.

Deliberately NOT included:

  * observations — that's the data, not the configuration, and it's large.
  * tokens — API_TOKEN / INGEST_TOKEN are deployment secrets held by Fly, not
    database rows. A config backup should be safe to keep; one that grants
    server access is not.
  * the SMTP password — write-only by design and never returned by the API
    (`main.py` exposes only `smtp_password_set`). Restoring therefore leaves
    it unset, and the restore response says so rather than letting someone
    discover it when an alert silently fails to send.

So this file is materially less dangerous than the per-device settings
export: it carries no credential. It does carry recipient email addresses and
an SMTP username, which is why the warning still exists, just a milder one.
"""
from __future__ import annotations

import json
import logging
import math
import time
from typing import Any

from . import db

log = logging.getLogger("zasder.config_backup")

# 2: every non-secret alert preference (storm, rain start, heat day, quiet
# hours, digest hour AND minute), per-device storm_summary, and rule
# severity. A version-1 file restores as before; a 2.0 server reads both.
FORMAT_VERSION = 2

WARNING = ("This file contains your alert recipients and server settings. "
           "It does NOT contain your API tokens or SMTP password. Keep it "
           "somewhere private anyway — it lists the email addresses your "
           "alerts go to.")

# SMTP password is never read back out; listing the keys we DO carry makes it
# obvious what a restore will and won't put back.
# Every non-secret column set_alert_prefs stores (db.py keeps the same
# list; R18 finding 5 found this one had stopped at email_scope while the
# API grew storm, Live Activity, quiet-hours and digest preferences, so a
# restore silently reset all of them). Adding a preference means adding
# it HERE and in _coerce_alert_pref, and test_config_backup checks the
# two lists agree with the database's.
_ALERT_PREF_KEYS = (
    "enabled", "default_threshold_min", "repeat_hours", "recipients",
    "smtp_host", "smtp_port", "smtp_username", "smtp_from",
    "smtp_tls", "smtp_ssl", "email_scope",
    "storm_summary", "storm_quiet_minutes", "storm_min_total_in",
    "rain_start", "storm_channels",
    "heat_day", "heat_day_threshold_f",
    "quiet_start_min", "quiet_end_min", "digest_hour", "digest_minute",
    # 2.2: the outlook report's schedule and source, and sky notes
    # (2.2 release review R22-06: export dropped them, import ignored them).
    "outlook_hour", "outlook_minute", "outlook_source",
    # 2.6: the outlook's second time.
    "outlook2_hour", "outlook2_minute",
    "sky_notes", "sky_good_only",
    # 2.3: the NWS relay's switch and filter, and the storm Live Activity
    # switch (R23: a restore reset Doren's NWS-off back to on — R22-06
    # again; the test now derives the expected set from db._ALERT_PREF_COLS
    # so the next column fails the suite until it is carried).
    "nws_push", "nws_warnings_only", "storm_live_activity",
    # 2.4 item 1: the muted alert families. Carried like every other
    # pref — a restore that reset Doren's NWS-off back to on is the
    # R22-06 shape this list exists to stop.
    "nws_families",
    # 2.4 item 11: the report emails' palette.
    "report_theme",
    # 2.3 item 5: the lightning / wind-ramp / freeze-night cards and
    # their two thresholds.
    "lightning_live_activity", "wind_live_activity", "freeze_live_activity",
    "lightning_live_mi", "wind_live_mph",
    # 2.4: the weather-watches master switch. It decides whether the
    # whole derived-alert pillar runs, so a restore that dropped it
    # would silently switch lightning, frost, heat and the battery
    # alerts back off — the R22-06 shape in its loudest form yet.
    "smart_alerts",
    # 2.6: the lightning alert's own switch and distance.
    "lightning_alert", "lightning_alert_mi",
    # 2.8: the good-sunset heads-up and its threshold.
    "sunset_alert", "sunset_threshold",
    # 2.8: each scheduled report's channels, and the smart kinds muted
    # one at a time.
    "digest_channels", "outlook_channels", "sky_channels",
    "smart_muted",
)
# Columns set_alert_prefs stores that the backup deliberately leaves out,
# each with its reason. test_config_backup checks _ALERT_PREF_KEYS is
# exactly db._ALERT_PREF_COLS minus these.
BACKUP_EXCLUDED_PREFS = {
    "smtp_password": "a secret: never written to a file the owner may share",
}
RULE_SEVERITIES = ("minor", "standard", "major", "urgent")


async def export_config() -> dict[str, Any]:
    prefs = await db.get_alert_prefs() or {}
    return {
        "_WARNING": WARNING,
        "version": FORMAT_VERSION,
        "exported_ms": int(time.time() * 1000),
        "alert_prefs": {k: prefs.get(k) for k in _ALERT_PREF_KEYS},
        "device_alert_prefs": await db.get_device_alert_prefs(),
        "alert_rules": [
            {k: r.get(k) for k in ("target_mac", "field", "comparator",
                                   "threshold", "enabled", "severity", "note",
                                   "season_start", "season_end")}
            for r in await db.list_alert_rules()
        ],
        "device_locations": await db.device_locations(),
        # 2.0 operator renames (mac -> name). Optional on restore: a 1.9
        # file simply has no key, and an unknown MAC is skipped, since the
        # override lives on the device row the station creates on its
        # first post.
        "device_names": await db.device_display_names(),
        # 2.4 item 7 corrections: operator-typed, non-secret, on the
        # device row like names and locations, and a restore onto a
        # replacement box without them stores uncorrected readings from
        # then on (2.4 review). Optional on restore, like the names.
        "device_calibrations": await db.all_calibrations(),
        # 2.8: the crawlspace freeze watch (thresholds, hours, sensor).
        # Optional on restore; an older file has no key.
        "crawlspace_watch": await _crawlspace_export(),
        # 2.9: the seasonal heads-ups (wording, numbers, switches). Their
        # history and sent marks stay behind: a restored box starts armed.
        "seasonal_headsups": await _headsups_export(),
        # Recorded so a restore can say what it couldn't put back.
        "smtp_password_included": False,
    }


async def _crawlspace_export() -> dict[str, Any]:
    from dataclasses import asdict
    from . import crawlspace_watch as cw
    return asdict(await cw.load_config())


async def _headsups_export() -> dict[str, Any]:
    from . import seasonal_headsup as sh
    return (await sh.load_config()).to_dict()


class RestoreError(ValueError):
    pass


# Sentinel distinguishing "invalid, skip this key" from a legitimate None
# (None clears the pref → env fallback).
_INVALID = object()


def _coerce_alert_pref(key: str, v: Any) -> Any:
    """Coerce one alert_prefs value to the type set_alert_prefs stores, or
    _INVALID to skip it."""
    if v is None:
        return None
    if key in ("enabled", "smtp_tls", "smtp_ssl", "storm_summary",
               "sky_notes", "sky_good_only",
               "rain_start", "heat_day",
               "nws_push", "nws_warnings_only", "storm_live_activity",
               "lightning_live_activity", "wind_live_activity",
               "freeze_live_activity", "smart_alerts", "lightning_alert",
               "sunset_alert"):
        if isinstance(v, bool) or v in (0, 1):
            return 1 if v else 0
        return _INVALID
    if key in ("default_threshold_min", "repeat_hours",
               "storm_quiet_minutes", "storm_min_total_in"):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return _INVALID
        return f if math.isfinite(f) and f >= 0 else _INVALID
    if key == "heat_day_threshold_f":
        try:
            f = float(v)
        except (TypeError, ValueError):
            return _INVALID
        return f if math.isfinite(f) else _INVALID
    if key == "lightning_alert_mi":
        # NULL (any distance) or 1..40 mi, the bounds PUT /api/alerts takes.
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return _INVALID
        return f if math.isfinite(f) and 1.0 <= f <= 40.0 else _INVALID
    if key in ("lightning_live_mi", "wind_live_mph"):
        # A trigger distance or speed, within the same bounds AlertPrefsIn
        # puts on PUT /api/alerts (1..40 mi, 10..120 mph), or skipped: a
        # restore must not store a threshold the API would refuse.
        lo, hi = {"lightning_live_mi": (1.0, 40.0),
                  "wind_live_mph": (10.0, 120.0)}[key]
        try:
            f = float(v)
        except (TypeError, ValueError):
            return _INVALID
        return f if math.isfinite(f) and lo <= f <= hi else _INVALID
    if key == "nws_families":
        # Stored as JSON text. Accept the list the export writes (and a
        # JSON string, which is what the column holds), clean it through
        # the catalogue, and store the cleaned JSON — never a key the UI
        # cannot show.
        from . import nws_families as _nf
        raw = v
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return _INVALID
        if not isinstance(raw, list):
            return _INVALID
        return json.dumps(_nf.normalise_muted(raw))
    if key == "report_theme":
        from . import email_card as _ec
        return v if v in _ec.THEMES else _INVALID
    if key == "outlook_source":
        return v if v in ("open-meteo", "twc") else _INVALID
    if key in ("quiet_start_min", "quiet_end_min", "digest_hour",
               "digest_minute", "outlook_hour", "outlook_minute",
               "outlook2_hour", "outlook2_minute"):
        # The same bounds PUT /api/alerts enforces.
        hi = {"quiet_start_min": 1439, "quiet_end_min": 1439,
              "digest_hour": 23, "digest_minute": 59,
              "outlook_hour": 23, "outlook_minute": 59,
              "outlook2_hour": 23, "outlook2_minute": 59}[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return _INVALID
        n = int(v)
        return n if n == v and 0 <= n <= hi else _INVALID
    if key == "sunset_threshold":
        # 1..100 %, the bounds PUT /api/alerts takes.
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return _INVALID
        n = int(v)
        return n if n == v and 1 <= n <= 100 else _INVALID
    if key in ("storm_channels", "digest_channels", "outlook_channels",
               "sky_channels"):
        return v if v in ("push", "email", "both") else _INVALID
    if key == "smart_muted":
        # Stored as JSON text, cleaned against the kinds the server knows
        # (the nws_families rule): never a key the apps cannot show.
        from . import alerts as _al
        raw = v
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return _INVALID
        if not isinstance(raw, list):
            return _INVALID
        return json.dumps(_al.normalise_smart_muted(raw))
    if key == "smtp_port":
        try:
            p = int(v)
        except (TypeError, ValueError):
            return _INVALID
        return p if 1 <= p <= 65535 else _INVALID
    if key == "email_scope":
        # Same closed set PUT /api/alerts enforces; None (handled above)
        # clears back to the "all" default.
        return v if v in ("all", "device_down") else _INVALID
    # String fields: recipients (comma-joined), smtp_host/username/from.
    # Control characters are rejected — a \n here corrupts email headers at
    # send time (same rule PUT /api/alerts enforces).
    if not isinstance(v, str):
        return _INVALID
    s = v.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in s):
        return _INVALID
    return s or None


async def import_config(payload: Any, *, replace_rules: bool = True) -> dict[str, Any]:
    """Apply a previously exported config.

    Returns a summary of what changed, because a restore that silently does
    nothing (wrong file, empty payload) is worse than one that fails.
    """
    if not isinstance(payload, dict):
        raise RestoreError("that file isn't a backend configuration backup")
    version = payload.get("version")
    # bool is an int subclass, so {"version": true} would sail through an
    # isinstance check alone (TEST_GAP_AUDIT R3-137d).
    if not isinstance(version, int) or isinstance(version, bool):
        raise RestoreError("that file isn't a backend configuration backup")
    if version > FORMAT_VERSION:
        raise RestoreError(
            f"backup format {version} is newer than this server understands "
            f"({FORMAT_VERSION}) — upgrade the backend first")

    summary: dict[str, Any] = {"alert_prefs": 0, "device_alert_prefs": 0,
                               "alert_rules": 0, "device_locations": 0,
                               "device_names": 0,
                               "device_calibrations": 0,
                               "crawlspace_watch": 0,
                               "seasonal_headsups": 0,
                               "smtp_password_restored": False}

    prefs = payload.get("alert_prefs")
    if isinstance(prefs, dict):
        # Coerce/validate per key — the file is hand-editable, and applying a
        # string smtp_port or a dict recipients verbatim doesn't fail HERE, it
        # breaks alert delivery later at send time. Invalid entries are
        # skipped (and simply not counted) rather than failing the restore.
        fields = {}
        for k in _ALERT_PREF_KEYS:
            if k not in prefs:
                continue
            v = _coerce_alert_pref(k, prefs[k])
            if v is not _INVALID:
                fields[k] = v
        if fields:
            await db.set_alert_prefs(**fields)
            summary["alert_prefs"] = len(fields)

    dev_prefs = payload.get("device_alert_prefs")
    if isinstance(dev_prefs, dict):
        for mac, p in dev_prefs.items():
            if not isinstance(p, dict):
                continue
            thr = p.get("threshold_min")
            if thr is not None:
                try:
                    thr = float(thr)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(thr) or thr < 0:
                    continue
            await db.upsert_device_alert_pref(
                mac, bool(p.get("monitor", True)), thr)
            # Per-device storm summaries were exported and never restored,
            # so a muted station came back loud (R18 finding 5). None or
            # absent means "never set", which is the default (on).
            if p.get("storm_summary") is not None:
                await db.set_device_storm_summary(mac, bool(p["storm_summary"]))
            summary["device_alert_prefs"] += 1

    rules = payload.get("alert_rules")
    if isinstance(rules, list):
        # Parse and validate the whole replacement set FIRST. Deleting before
        # validating meant a file whose rules were all malformed wiped every
        # existing rule and put nothing back — the worst possible outcome for
        # a restore.
        # One rule schema for both doors (round-four review R21-05): the
        # PUT route's field and comparator sets, so a hand-edited file cannot
        # land a rule the API refuses. An unknown field never matches a
        # reading and an unknown comparator silently became "equalTo".
        from .alerts import THRESHOLD_FIELDS, THRESHOLD_COMPARATORS
        staged: list[tuple[Any, ...]] = []
        rejected: list[str] = []
        for r in rules:
            if not isinstance(r, dict):
                rejected.append(f"{r!r:.60}: not a rule")
                continue
            # target_mac must be a string or None: a hand-edited dict/list
            # here survived staging and blew up INSIDE create_alert_rule
            # (sqlite3.InterfaceError → 500) AFTER the existing rules were
            # deleted — exactly the delete-before-validate failure the
            # staging pass exists to prevent. Same for a NaN/Inf threshold,
            # which additionally 500s every later GET of the rules
            # (JSONResponse serializes with allow_nan=False).
            target_mac = r.get("target_mac")
            if target_mac is not None and not isinstance(target_mac, str):
                rejected.append("target_mac must be a MAC string or null")
                continue
            try:
                threshold = float(r["threshold"])
                field, comparator = str(r["field"]), str(r["comparator"])
            except (KeyError, TypeError, ValueError):
                rejected.append(f"{r.get('field', '?')!s:.40}: malformed rule")
                continue
            if not math.isfinite(threshold):
                rejected.append(f"{field:.40}: threshold is not a number")
                continue
            if field not in THRESHOLD_FIELDS:
                rejected.append(f"{field:.40}: unknown field")
                continue
            if comparator not in THRESHOLD_COMPARATORS:
                rejected.append(f"{field:.40}: unknown comparator {comparator:.20}")
                continue
            severity = r.get("severity") or "minor"
            if severity not in RULE_SEVERITIES:
                severity = "minor"        # a hand-edited file never invents a tier
            from .alerts import clean_rule_note
            from . import rule_season
            # A season is two real days or the rule is rejected: a file
            # whose dates were mangled must not bring a seasonal rule
            # back as an all-year one.
            raw_start, raw_end = r.get("season_start"), r.get("season_end")
            start, end = rule_season.clean_pair(raw_start, raw_end)
            if (raw_start is not None or raw_end is not None) and start is None:
                rejected.append(f"{field:.40}: season is not two MM-DD days")
                continue
            staged.append((target_mac, field, comparator, threshold,
                           bool(r.get("enabled", True)), severity,
                           clean_rule_note(r.get("note")), start, end))
        # An explicitly empty list is a legitimate "clear my rules". A list
        # with ANY rejected entry is applied not at all: replacing a working
        # set with a partial one, and reporting it as restored, was the
        # worst outcome (R21-05). The rejections ride the summary.
        if rejected:
            summary["alert_rules_rejected"] = rejected
            summary["alert_rules_error"] = (
                f"{len(rejected)} alert rule(s) in the file are not valid "
                f"({'; '.join(rejected[:3])}{'; …' if len(rejected) > 3 else ''}); "
                "the existing rules were left as they were")
        elif replace_rules:
            # Rules have no stable identity across servers, so restoring on
            # top of existing ones would duplicate every rule: one atomic
            # replacement, all or nothing.
            summary["alert_rules"] = await db.replace_alert_rules(staged)
        else:
            for (target, field, comparator, threshold, enabled, severity,
                 note, start, end) in staged:
                created = await db.create_alert_rule(target, field,
                                                     comparator, threshold,
                                                     severity=severity,
                                                     note=note,
                                                     season_start=start,
                                                     season_end=end)
                if created and not enabled:
                    await db.set_alert_rule_enabled(int(created["id"]), False)
                summary["alert_rules"] += 1

    locations = payload.get("device_locations")
    if isinstance(locations, dict):
        for mac, loc in locations.items():
            if not isinstance(loc, dict):
                continue
            lat, lon = loc.get("lat"), loc.get("lon")
            if lat is None or lon is None:
                continue
            try:
                flat, flon = float(lat), float(lon)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(flat) and math.isfinite(flon)
                    and -90.0 <= flat <= 90.0 and -180.0 <= flon <= 180.0):
                continue
            try:
                await db.set_device_location(mac, flat, flon,
                                             loc.get("label"),
                                             int(time.time() * 1000))
            except (TypeError, ValueError):
                continue
            summary["device_locations"] += 1

    names = payload.get("device_names")
    if isinstance(names, dict):
        for mac, name in names.items():
            # One rule for both doors: the same validator the PUT route
            # uses, so a hand-edited file can't land what the API refuses.
            try:
                clean = db.clean_display_name(name)
            except ValueError:
                continue
            if clean is None or not isinstance(mac, str):
                continue
            if await db.set_device_display_name(mac, clean):
                summary["device_names"] += 1

    calibrations = payload.get("device_calibrations")
    if isinstance(calibrations, dict):
        from . import calibration
        for mac, table in calibrations.items():
            if not isinstance(mac, str) or not isinstance(table, dict):
                continue
            # The same cleaner the PUT route and the ingest path use: a
            # hand-edited offset out of bounds is dropped, not stored.
            try:
                clean_table = calibration.clean(table)
            except ValueError:
                continue
            if not clean_table:
                continue
            if await db.set_calibration(mac, clean_table):
                summary["device_calibrations"] += 1

    crawl = payload.get("crawlspace_watch")
    if isinstance(crawl, dict):
        # The same cleaner load_config uses: an out-of-range value from a
        # hand-edited file falls back to its default, never stored as is.
        from . import crawlspace_watch as cw
        await cw.save_config(cw.Config.from_dict(crawl))
        summary["crawlspace_watch"] = 1

    heads = payload.get("seasonal_headsups")
    heads_applied = False
    if isinstance(heads, dict):
        # Cleaned the way a stored row is; the count is the rows kept.
        from . import seasonal_headsup as sh
        restored = sh.Config.from_dict(heads)
        # An empty list is a real answer (the box had none when it was
        # backed up) and clears what is here; a list whose rows were all
        # unusable, or no list at all, changes nothing.
        if restored.items or heads.get("items") == []:
            # Under the routes' lock: an edit in flight holds the list it
            # read and would save it over this one (CodeRabbit, #164).
            async with sh.write_lock():
                await sh.save_config(restored)
            summary["seasonal_headsups"] = len(restored.items)
            heads_applied = True

    # A cleared heads-up list is something restored though it counts no
    # rows: refusing here answered 400 after the clear had been written.
    if (not heads_applied
            and sum(v for v in summary.values() if isinstance(v, int)) == 0):
        if summary.get("alert_rules_error"):
            raise RestoreError(str(summary["alert_rules_error"]))
        raise RestoreError("nothing in that file could be restored — "
                           "is it a backend configuration backup?")
    log.info("config restored: %s", summary)
    return summary
