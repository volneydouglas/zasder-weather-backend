import asyncio
import importlib.util
import base64
import hashlib
import json
import math
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import calendar
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Annotated, Any

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, JSONResponse,
                               PlainTextResponse, Response, StreamingResponse)
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .envfile import env_value
from .limits import BodySizeLimitMiddleware
from .updates import UpdateChecker
from .version import __version__

from . import db
from . import build_guard
from . import changes
from . import nws_families as _nws_families
from . import email_card as _email_card
from .alerts import AlertMonitor
from .capture import router as capture_router
from .config import settings, tokens_match
from . import source_status
from . import forecast_skill
from . import config_backup
from . import restore as _restore
from . import public_dashboard as _pd
from .discovery import router as discovery_router
from .mcp import router as mcp_router
from . import oauth
from .oauth import router as oauth_router
from .ingest import router as ingest_router
from .routers import public as _public
from . import integrations
from . import readings
from .auth import (_extract_bearer, _is_limited_read, require_shared_write,
                   require_token, require_write_token)
from .macs import format_mac
from .server_identity import (clean_server_name, effective_server_name,
                              ensure_server_id, has_ctl, hosting_info)
from . import diagnostics
# Zasder's own server-side pieces (the hosted push relay among them) live
# in app/private/, a package the public mirror does not carry (bin/generate-public.sh excludes
# it), so a self-hoster's tree simply lacks it. find_spec, not
# try/except ImportError: an import error INSIDE the package must still
# raise; only its absence is normal. app/build_guard.py and bin/deploy.sh
# are what refuse the wrong variant on the wrong box.
if importlib.util.find_spec(f"{__package__}.private") is not None:
    from . import private as _private
else:  # pragma: no cover - the public mirror
    _private = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx logs every request at INFO with the FULL URL — and the WU import,
# TWC forecast, AWN and WeatherLink clients all carry their API keys as
# query parameters (those APIs accept them nowhere else). Left at INFO,
# every forecast refresh and each of the ~1400 calls of a WU import writes
# the plaintext key into the server logs / Fly log drain. The modules scrub
# their own exception messages; this closes httpx's channel too.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("api")


def attach_file_log(db_path: str) -> str | None:
    """Keep the process log on the data volume, rotated (5 x 10 MB), so a
    boot's lines survive Fly's short `fly logs` window (Volney, 2026-09-02:
    the boot log that would have explained a stuck writer had already
    rolled off). LOG_FILE overrides the path; LOG_FILE="" disables."""
    import os
    from logging.handlers import RotatingFileHandler
    from .envfile import env_value
    path = env_value("LOG_FILE", None)
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(db_path)),
                            "logs", "zasder.log")
    if not path:
        return None
    root = logging.getLogger()
    for h in list(root.handlers):
        if not getattr(h, "_zasder_file_log", False):
            continue
        if getattr(h, "baseFilename", None) == path:
            return path
        # A previous boot in this process (the test suite boots the app
        # per test with a fresh temp database) pointed at another file.
        root.removeHandler(h)
        h.close()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        h = RotatingFileHandler(path, maxBytes=10 * 2**20, backupCount=5)
    except OSError as e:
        log.warning("file log disabled (%s): %s", path, e)
        return None
    h.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h._zasder_file_log = True          # type: ignore[attr-defined]
    root.addHandler(h)
    return path


_WRITE_LOCK_PROBE_S = 30.0
_WRITE_LOCK_STRIKES = 3
_WRITE_LOCK_DUMP_EVERY_S = 600.0


def _probe_write_lock() -> bool:
    """True when the writer is free. A one-second BEGIN IMMEDIATE on a
    fresh connection, rolled back at once — never holds anything itself."""
    import sqlite3
    if not db.is_open():
        return True        # a restore holds the file; that is not a stuck writer
    conn = sqlite3.connect(settings.database_path, timeout=1.0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        return True
    except sqlite3.OperationalError as e:
        if db.is_lock_error(e):
            return False
        raise
    finally:
        conn.close()


def dump_all_threads(reason: str) -> None:
    """Every thread's stack, to stderr AND to threads.log beside the
    database: Fly's log window is a hundred lines and rolled the first
    dump straight off (2026-09-02 05:39)."""
    import faulthandler
    import os
    import sys
    log.error("write lock held for %s — dumping every thread's stack",
              reason)
    # 2.1: the statements, not just the stacks. A thread dump names the
    # function that holds or waits; these lines name the SQL, how long
    # its transaction has been open, and where a running rollup rebuild
    # is (phase, station, cursor).
    lines = [f"open transaction {tx['open_s']}s: {tx['sql']}"
             for tx in db.open_transactions()]
    try:
        from . import insights as _insights
        if (flight := _insights.in_flight()):
            lines.append(flight)
    except Exception:       # never let the diagnostic break the dump
        pass
    for line in lines:
        log.error("%s", line)
    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(
            settings.database_path)), "logs", "threads.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write("\n=== %s write lock held for %s ===\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), reason))
            for line in lines:
                f.write(line + "\n")
            f.flush()
            faulthandler.dump_traceback(file=f, all_threads=True)
    except OSError as e:
        log.warning("threads.log not written: %s", e)


async def _write_lock_watchdog(probe=None, dump=None,
                               sleep=asyncio.sleep) -> None:
    probe = probe or (lambda: asyncio.to_thread(_probe_write_lock))
    dump = dump or dump_all_threads
    strikes = 0
    last_dump = -_WRITE_LOCK_DUMP_EVERY_S
    while True:
        await sleep(_WRITE_LOCK_PROBE_S)
        try:
            free = await probe()
        except Exception:
            log.exception("write-lock probe failed")
            continue
        if free:
            if strikes >= _WRITE_LOCK_STRIKES:
                log.warning("write lock free again after %d probes", strikes)
            strikes = 0
            continue
        strikes += 1
        now = time.monotonic()
        if (strikes >= _WRITE_LOCK_STRIKES
                and now - last_dump >= _WRITE_LOCK_DUMP_EVERY_S):
            last_dump = now
            dump("%d probes (~%ds)" % (strikes,
                                       int(strikes * _WRITE_LOCK_PROBE_S)))


# Between chart-index rebuild attempts. Module-level so a test can shrink
# it; production waits a minute, then two.
_CHART_INDEX_RETRY_DELAY_S = 60.0
_CHART_INDEX_ATTEMPTS = 3


async def _heal_rollups_after(app: FastAPI) -> None:
    """The boot's background rollup rebuild, reusable after a restore:
    waits for a pending chart-index build first (they contend for the
    writer), then rebuilds and clears the dirty flag."""
    from . import insights as _insights
    idx = getattr(app.state, "chart_index_task", None)
    if idx is not None and not idx.done():
        await idx
    try:
        stats = await _insights.rebuild()
        log.info("background rollup rebuild done: %s", stats)
    except Exception:
        log.exception("background rollup rebuild failed — records stay on "
                      "the raw path until one succeeds")


async def _chart_index_job() -> None:
    """The deferred big-archive chart-index rebuild, with the ingest
    write-behind drained after EVERY attempt (the queue fills only while
    a CREATE is running, and the readings must land before the next
    attempt parks more behind them).

    A few in-process retries (R11): a transient failure — disk-pressure
    hiccup, an unrelated exception — used to leave the rebuild flag set
    with nothing re-attempting until the next boot, so charts ran
    uncovered for the process's whole life. NOT retried: a lock timeout.
    That means another long writer (the rollup healer, a WU import) held
    the database for the full busy_timeout, and re-queueing behind it
    only stretches the ingest outage; the next boot's probe defers again
    with the old index still serving (build-then-swap, 2.0)."""
    from . import ingest as _ingest
    for attempt in range(_CHART_INDEX_ATTEMPTS):
        try:
            if attempt:
                await asyncio.sleep(_CHART_INDEX_RETRY_DELAY_S * attempt)
            t0 = time.time()
            log.info("chart index rebuild starting in background "
                     "(large archive, attempt %d)", attempt + 1)
            await db.rebuild_chart_index()
            log.info("chart index rebuilt in %.0fs", time.time() - t0)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if db.is_lock_error(e):
                log.warning("background chart index rebuild lost the lock "
                            "race (%s); not retrying — the previous index "
                            "still serves and the next boot defers again", e)
                return
            log.exception("background chart index rebuild failed "
                          "(attempt %d/%d)", attempt + 1,
                          _CHART_INDEX_ATTEMPTS)
        finally:
            try:
                await _ingest.drain_write_behind()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("ingest write-behind drain failed; %d "
                              "reading(s) still parked",
                              _ingest.write_behind_depth())


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Fail fast if the stripped public build was deployed onto a host that is
    # supposed to serve the relay. Deliberately BEFORE anything else, and
    # deliberately not marked PRIVATE — this line must survive into the mirror,
    # where it is inert unless REQUIRE_RELAY is set. See app/build_guard.py.
    build_guard.assert_build_variant()
    # A restore killed between its two renames leaves a marker beside the
    # database; put the pre-restore copy back BEFORE init_db, which would
    # otherwise create an empty database under the vanished name (R21-02).
    try:
        if (note := await asyncio.to_thread(_restore.recover_at_boot)):
            log.warning("restore recovery at boot: %s", note)
    except Exception:
        log.exception("restore recovery at boot failed; continuing with the file on disk")
    await db.init_db()
    if _private is not None:
        await _private.init_db()
    app.state.started_at = time.time()
    app.state.log_file = attach_file_log(settings.database_path)
    # The server's identity for OAuth, said once where an operator looks
    # first (round-three review SEC-G2): which origin, and why that one.
    try:
        origin, why = oauth.describe_origin()
        log.info("oauth origin: %s (%s)", origin or "the request's Host", why)
    except Exception:
        log.exception("could not describe the OAuth origin")
    # Orphaned snapshot sweep (2.0, 2026-09-01): a `.dbbackup-*.db` was
    # deleted only after a SUCCESSFUL download, so every timed-out or
    # abandoned backup left a database-sized file on the volume — Volney's
    # box held three (5.3 GB) beside a 2.07 GB database and the next
    # backup refused with 507. At boot nothing can be in flight, so any
    # age goes; an hourly pass below catches the rest.
    try:
        swept = await asyncio.to_thread(_sweep_orphan_snapshots, at_boot=True)
        # 2.1: a restore upload a killed process left beside the database.
        if (n := await asyncio.to_thread(_restore.sweep_leftovers)):
            log.info("boot sweep removed %d abandoned restore upload(s)", n)
        if swept["deleted"]:
            log.info("boot sweep removed %d orphaned database snapshot(s), "
                     "%d MB freed", len(swept["deleted"]),
                     swept["bytes_freed"] // 2**20)
    except Exception:
        log.exception("orphaned snapshot sweep at boot failed")
    # Big-archive chart-index rebuild runs AFTER startup (v1.8.1): inline
    # at boot it outlived Fly's health-check window on a 1.15M-row box and
    # the 1.8.0 upgrade crash-looped. Strong ref on app.state; charts are
    # slower-but-correct until it completes, and an interrupted run just
    # defers again next boot.
    # 2.2: a stable identity for THIS server's data, minted once and kept
    # in the database, so an app holding several connections can key its
    # caches and per-station preferences by server rather than by URL
    # (a renamed host or a second address is still the same server; a
    # snapshot restored elsewhere brings its identity with its data).
    # BEFORE the chart-index rebuild is kicked off: that job takes the
    # SQLite write lock for minutes on a big archive, and a first-boot
    # set_kv behind it would sit on busy_timeout past Fly's health check
    # (CodeRabbit, PR #37).
    await ensure_server_id()
    app.state.chart_index_task = None
    if db.chart_index_rebuild_needed():
        app.state.chart_index_task = asyncio.create_task(_chart_index_job())
    # Declare every source up front, configured or not. "Not set up" and "set
    # up but broken" are the two answers a self-hoster needs to tell apart,
    # and they look identical from outside.
    source_status.reset()
    source_status.declare("custom-ingest", True,
                          note="LilyGO boards, SDR relays and the WeatherLink "
                               "Live poller POST here; health is per-device "
                               "last-seen, see /api/devices")
    # Cloud pollers (AmbientWeather, Davis WeatherLink, Tempest) — owned by
    # the IntegrationManager so credentials configured FROM THE APP
    # (/api/integrations → server_kv, kv-over-env like the WU key) apply at
    # boot and on change without a redeploy. Each provider's source_status
    # is declared inside apply(), configured or not: "not set up" and "set
    # up but broken" are the two answers a self-hoster must be able to tell
    # apart. AcuRite-only deploys configure none of them and rely entirely
    # on /ingest/custom.
    from .integrations import IntegrationManager
    integration_manager = IntegrationManager()
    await integration_manager.start_all()
    app.state.integration_manager = integration_manager

    async def _reconcile_after_restore() -> None:
        """Bring the running process in line with a database that was just
        swapped in (round-four review R21-03): the pollers re-apply from the
        restored credentials, every process cache that mirrors the database
        is dropped, the deferred jobs a fresh boot would schedule are
        scheduled, and the report backfill runs. Only after this does the
        restore report done."""
        global _STORAGE_JOB, _STORAGE_EPOCH
        from . import wu_upload as _wu, share_targets as _st, alerts as _al
        # First the epoch, then the clears: a producer mid-await against
        # the OLD database fails its token check instead of refilling a
        # cache we just emptied (2.6, the per-MAC generation).
        db.invalidate_caches()
        db._YEAR_PRIOR_CACHE.clear()
        db._DAILY_ROLLUP_CACHE.clear()
        readings.forget_records()
        readings.forget_counts()
        # 2.5 (R25-09): the arrival strips, the sensor checks and the
        # refusal counts not yet flushed all describe the old database;
        # the pending ones would otherwise be written into the new one.
        _ARRIVAL_CACHE.clear()
        _SENSOR_HEALTH_CACHE.clear()
        db._QC_PENDING.clear()
        _public.forget_dashboard()
        # 2.8: a finished storage job's report outranks an older cache read
        # (/api/storage), so one measured on the OLD database would outrank
        # the restored database's own cached report too. Forget a finished
        # one; a running one sees the bumped epoch and drops its report
        # instead of writing it into the restored cache (CodeRabbit, #132).
        _STORAGE_EPOCH += 1
        if _STORAGE_JOB.get("state") != "running":
            _STORAGE_JOB = {"state": "idle"}
        # 2.7: the stored daily ET describes whatever database computed it;
        # drop it so every day is recomputed from the restored readings
        # (the lazy fill on read, the nightly job for yesterday).
        try:
            from . import daily_et as _det
            await _det.clear()
        except Exception:
            log.exception("post-restore daily ET clear failed")
        # A restored database brings its own sharing settings (F26-01).
        from . import publish_policy as _pp
        _pp.bump()
        _SHARE_TEST_LAST.clear()
        _wu._stats.clear()
        _st._last_send_ms.clear()
        from . import map_beacon as _mb
        _mb._last_publish_ms.clear()
        source_status.reset()
        source_status.declare("custom-ingest", True,
                              note="LilyGO boards, SDR relays and the WeatherLink "
                                   "Live poller POST here; health is per-device "
                                   "last-seen, see /api/devices")
        # Stop, rebuild and start every provider from the restored kv: a
        # provider the restored file configures starts, one it does not
        # stops, a changed credential is a new client.
        await integration_manager.start_all()
        if settings.insights:
            import time as _time
            await db.set_kv("rollups_dirty", str(_time.time_ns()))
            heal = getattr(app.state, "rollup_heal_task", None)
            if heal is None or heal.done():
                app.state.rollup_heal_task = asyncio.create_task(_heal_rollups_after(app))
        if db.chart_index_rebuild_needed():
            idx = getattr(app.state, "chart_index_task", None)
            if idx is None or idx.done():
                app.state.chart_index_task = asyncio.create_task(_chart_index_job())
        try:
            added = await _al.backfill_storm_reports()
            if added:
                log.info("post-restore storm report backfill: %d row(s)", added)
        except Exception:
            log.exception("post-restore storm report backfill failed")

    _restore.POST_SWAP_HOOKS.append(_reconcile_after_restore)

    # Device-staleness email alerts — independent of any poller; watches ALL
    # devices (cloud + SDR) for going quiet. ALWAYS started: it re-reads the
    # effective config each tick and no-ops unless alerts are enabled with a
    # transport + recipients. Gating on env SMTP at boot would miss transport
    # configured later from the app (PUT /api/alerts → DB), so the monitor
    # must already be running to pick that up without a redeploy.
    alert_monitor = AlertMonitor()
    await alert_monitor.start()
    app.state.alert_monitor = alert_monitor
    log.info("staleness alert monitor started (active once alerts are configured)")

    # Self-healing rollups: a repair or column backfill marks the ledgers
    # dirty (records() serves raw — correct but slow — while the flag is
    # set), and this background rebuild clears it without an operator having
    # to know POST /api/insights/rebuild exists (CODE_REVIEW_R5 R5-14).
    # BACKGROUND on purpose: a full rebuild of a 1M-row archive takes
    # minutes, and running it inline here failed a deploy's health checks
    # once already (2026-08-20).
    # 1.9: Insights defaults ON (Volney, field test 2026-08-27 — "why is
    # it not on by default?"), so a server that just gained it over
    # existing history must also SELF-backfill: empty rollup tables beside
    # a populated observations table get the dirty nonce here, and the
    # same background heal below runs the one-time rebuild nobody should
    # have to know about. Fresh installs skip it (no observations yet).
    if settings.insights and not await db.get_kv("rollups_dirty"):
        async with db.connect() as _c:
            has_rollups = await (await _c.execute(
                "SELECT 1 FROM daily_rollups LIMIT 1")).fetchone()
            has_obs = await (await _c.execute(
                "SELECT 1 FROM observations LIMIT 1")).fetchone()
        if has_obs and not has_rollups:
            import time as _time
            await db.set_kv("rollups_dirty", str(_time.time_ns()))
            log.info("insights enabled over existing history — scheduling "
                     "the one-time background rollup rebuild")
    if settings.insights and await db.get_kv("rollups_dirty"):
        from . import insights as _insights

        async def _heal_rollups() -> None:
            # AFTER the chart-index rebuild when one is pending (2.0): the
            # two used to start together and contend for the write lock —
            # the healer's BEGIN IMMEDIATE transactions waiting out
            # busy_timeout behind a minutes-long CREATE INDEX, or the
            # CREATE losing the race to them and failing. Unchanged when
            # no rebuild is pending (the task is None).
            idx = getattr(app.state, "chart_index_task", None)
            if idx is not None:
                await idx
            try:
                stats = await _insights.rebuild()   # clears the flag itself
                log.info("background rollup rebuild done: %s", stats)
            except Exception:
                log.exception("background rollup rebuild failed — records "
                              "stay on the raw path until one succeeds")
        app.state.rollup_heal_task = asyncio.create_task(_heal_rollups())

    # 2.1 Reports: every storm summary storm_history already holds becomes
    # a report row, once, in the background (the list was empty on day
    # one otherwise). Delayed so ingest and the health checks go first.
    async def _backfill_storm_reports() -> None:
        await asyncio.sleep(20)
        try:
            from . import alerts as _al
            added = await _al.backfill_storm_reports()
            if added:
                log.info("reports: %d storm summar%s backfilled from "
                         "storm_history", added, "y" if added == 1 else "ies")
        except Exception:
            log.exception("storm report backfill failed; will retry next boot")
    app.state.report_backfill_task = asyncio.create_task(
        _backfill_storm_reports())

    # 1.9 column backfill: when the migration added the field-survey
    # columns to an existing database, fill them from data_json in
    # background chunks — a foreground full-table UPDATE at boot is
    # minutes of lock + a database-sized WAL (the chart-index lesson).
    app.state.colfill_task = None
    if await db.colfill_pending():
        async def _colfill() -> None:
            await asyncio.sleep(30)
            log.info("1.9 column backfill starting (chunked, background)")
            while True:
                try:
                    more = await db.backfill_extra_columns_chunk()
                except Exception:
                    log.exception("column backfill chunk failed — retrying "
                                  "in 10 minutes")
                    await asyncio.sleep(600)
                    continue
                if not more:
                    log.info("1.9 column backfill complete")
                    return
                await asyncio.sleep(1)     # yield; ingest goes first
        app.state.colfill_task = asyncio.create_task(_colfill())

    # History retention (1.9, opt-in; quiet-hour window 2.0): the nightly
    # pass runs BOTH aging jobs inside the operator's window — see
    # _retention_daily. Always started: the knobs are app-managed at
    # runtime (env is only the fallback), so they are re-read at every
    # window rather than frozen at boot.
    app.state.history_thin_task = asyncio.create_task(_retention_daily())

    # Hourly orphaned-snapshot sweep (2.0): a backup job whose client went
    # away mid-poll, or a ready snapshot nobody fetched inside the fresh
    # window, would otherwise sit until the next boot. Keeps the live
    # job's file; see _sweep_orphan_snapshots.
    async def _snapshot_sweep_hourly() -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                swept = await asyncio.to_thread(_sweep_orphan_snapshots)
                if swept["deleted"]:
                    log.info("hourly sweep removed %d orphaned database "
                             "snapshot(s), %d MB freed",
                             len(swept["deleted"]),
                             swept["bytes_freed"] // 2**20)
            except Exception:
                log.exception("orphaned snapshot sweep failed")
    app.state.snapshot_sweep_task = asyncio.create_task(_snapshot_sweep_hourly())

    # OAuth housekeeping (2.1): expired codes and tokens, idle clients. At
    # boot and hourly.
    from . import oauth as _oauth
    try:
        await _oauth.sweep_expired()
    except Exception:
        log.exception("oauth sweep at boot failed")

    async def _oauth_sweep_hourly() -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                await _oauth.sweep_expired()
            except Exception:
                log.exception("oauth sweep failed")
    app.state.oauth_sweep_task = asyncio.create_task(_oauth_sweep_hourly())
    # 2.7: the public page rebuilds itself before it goes stale (see
    # routers/public.py). A no-op while PUBLIC_DASHBOARD is off.
    _public.start_keepwarm()

    # Write-lock watchdog (2026-09-02): a connection held the writer for
    # four minutes without appending a WAL frame and every write 503'd;
    # nothing in the log said WHO. SQLite cannot name the holder, but the
    # process can: when BEGIN IMMEDIATE fails three probes in a row, dump
    # every thread's stack (aiosqlite runs each connection on its own
    # thread, so the stuck statement is in there) — once per ten minutes.
    app.state.write_lock_task = asyncio.create_task(_write_lock_watchdog())

    # 2.7 daily ET: yesterday's value for every weather station, shortly
    # after local midnight (app/daily_et.py). Wakes every quarter hour and
    # stores the newest settled day for any station that has no row for
    # it, so a restart, a late location or a gauge back later still gets
    # the day stored; a day with no ET is retried, never stored as zero.
    app.state.daily_et_task = asyncio.create_task(_daily_et_job())

    # Daily "is there a newer release?" check → status-page banner + /api/version.
    update_checker = UpdateChecker(app)
    update_checker.start()
    app.state.update_checker = update_checker

    # Opt-in self-update rides on the checker's result (AUTO_UPDATE=1 +
    # FLY_API_TOKEN — inert without both; see app/self_update.py).
    from .self_update import SelfUpdater
    self_updater = SelfUpdater(app)
    self_updater.start()
    app.state.self_updater = self_updater

    # MQTT publisher (Home Assistant discovery) — only if a broker is configured.
    mqtt_pub = None
    if settings.mqtt_host:
        from .mqtt_publish import MqttPublisher
        mqtt_pub = MqttPublisher()
        await mqtt_pub.start()
        app.state.mqtt_pub = mqtt_pub
        log.info("MQTT publisher started (broker %s:%s)",
                 settings.mqtt_host, settings.mqtt_port)

    # AirGradient LAN poller (1.9): env-only — a backend that can see the
    # monitors' LAN is a local install, where env is the native config.
    # Independent of the IntegrationManager (which owns the app-managed
    # cloud credentials).
    ag_local = None
    if (settings.airgradient_local_hosts or "").strip():
        from .airgradient_client import AirGradientLocalClient
        from .airgradient_poller import AirGradientLocalPoller
        ag_local = AirGradientLocalPoller(
            AirGradientLocalClient(),
            settings.airgradient_local_hosts.split(","),
            settings.airgradient_poll_interval_seconds)
        await ag_local.start()
        app.state.airgradient_local = ag_local

    try:
        yield
    finally:
        # rollup_heal_task: cancellation mid-scan clears the partial tables
        # (the _rebuild_locked safeguard) and LEAVES the dirty flag set, so
        # the next boot retries — never a silently truncated ledger. It is
        # cancelled AND awaited below with the rest (R18 finding 12: it
        # used to be cancelled here and dropped, so its aiosqlite teardown
        # could land after the loop closed).
        await integration_manager.stop_all()
        await alert_monitor.stop()
        from . import wu_import
        await wu_import.stop()
        await update_checker.stop()
        await self_updater.stop()
        if mqtt_pub is not None: await mqtt_pub.stop()
        if ag_local is not None: await ag_local.stop()
        # Cancel AND await: a cancelled-but-unawaited task finalizes at GC,
        # which can land after the event loop closes — every test boot then
        # logs "Event loop is closed" from the task's teardown (CI noise,
        # and the same would greet every real shutdown).
        # chart_index_task (2.0): a cancelled CREATE INDEX rolls back and
        # the old index still serves (build-then-swap); readings parked
        # in the ingest write-behind are gone with the process, which
        # the drain's log line at shutdown makes visible.
        # _STORAGE_TASK (2.0): the storage measurement job — a read-only
        # scan under a progress handler; cancelling it mid-walk loses
        # nothing but the report, and the next GET starts it over.
        # Every app-owned task, in one list (R18 finding 12): the public
        # dashboard refresh, a database snapshot in progress (its partial
        # file is the sweep's to remove), the records warmers and the
        # per-station recounts were never reaped and could still own an
        # aiosqlite operation when the loop went away.
        reapers = [t for t in (getattr(app.state, "rollup_heal_task", None),
                               getattr(app.state, "history_thin_task", None),
                               getattr(app.state, "snapshot_sweep_task", None),
                               getattr(app.state, "write_lock_task", None),
                               getattr(app.state, "colfill_task", None),
                               getattr(app.state, "chart_index_task", None),
                               getattr(app.state, "report_backfill_task", None),
                               getattr(app.state, "oauth_sweep_task", None),
                               getattr(app.state, "daily_et_task", None),
                               _STORAGE_TASK,
                               _DB_BACKUP_TASK,
                               *_public.owned_tasks(),
                               *readings.background_tasks(),
                               *list(_daily_et_fill_tasks()))
                   # Alive, and OURS: a handle left over from another loop
                   # (a test's, or a previous lifespan's) cannot be awaited
                   # here and would raise at the gather.
                   if t is not None and not t.done()
                   and t.get_loop() is asyncio.get_running_loop()]
        for t in reapers:
            t.cancel()
        if reapers:
            await asyncio.gather(*reapers, return_exceptions=True)
        # 2.3: the hand-kept list above cannot know every fire-and-forget
        # task (a delivery's webhook post, a WU upload, a restore swap, a
        # write-behind flush). Any task still alive whose coroutine lives
        # in this package is ours: cancel and await it, then wait for the
        # last aiosqlite connection to close, so no worker thread can
        # call into a loop that is already gone. That call was the
        # eleven CI-only "Event loop is closed" thread warnings
        # (2026-09-14): a slow runner closed the test loop with an app
        # task still mid-query.
        await _reap_stray_app_tasks()


_APP_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep


def _is_app_task(t: "asyncio.Task") -> bool:
    """A task whose coroutine was written in this package (not starlette's,
    anyio's or a test's) — the only ones a shutdown may cancel."""
    try:
        code = t.get_coro().cr_code          # type: ignore[union-attr]
    except AttributeError:
        return False
    return os.path.abspath(code.co_filename).startswith(_APP_DIR)


async def _reap_stray_app_tasks(drain_s: float = 5.0) -> None:
    me = asyncio.current_task()
    stray = [t for t in asyncio.all_tasks()
             if t is not me and not t.done() and _is_app_task(t)]
    for t in stray:
        t.cancel()
    if stray:
        await asyncio.gather(*stray, return_exceptions=True)
        log.info("shutdown reaped %d stray task(s): %s", len(stray),
                 ", ".join(t.get_name() for t in stray))
    deadline = time.monotonic() + drain_s
    while db.active_connections() > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


# How often the retention scheduler re-reads its knobs while waiting for
# the window: the start time is app-managed, so a sleep is never longer
# than this before the next start is recomputed.
_RETENTION_RECHECK_S = 3600.0


def _daily_et_fill_tasks() -> list:
    from . import daily_et
    return list(daily_et._FILL_TASKS.values())


async def _daily_et_job() -> None:
    """The nightly daily-ET pass (2.7): see app/daily_et.py."""
    from . import daily_et
    await asyncio.sleep(daily_et.FIRST_TICK_S)
    while True:
        try:
            n = await daily_et.store_yesterday_all()
            if n:
                log.info("daily ET: stored yesterday for %d station(s)", n)
        except Exception:
            log.exception("daily ET pass failed; the next tick retries")
        await asyncio.sleep(daily_et.TICK_S)


async def _retention_daily() -> None:
    """History retention: row thinning past the detail window and
    data_json trimming past the (usually shorter) payload window, run
    inside the station-local quiet-hour window and NEVER at boot — the
    scheduler waits for the next window start, strictly after now, so a
    restart inside tonight's window waits for tomorrow's (2026-09-02:
    every boot resumed the heavy pass two minutes in while ingest 503'd).
    Both jobs share the window's minute budget (thinning first, the JSON
    trim with what remains) and resume from their watermarks the next
    night. Off-thread (sqlite3 sync, short bounded transactions); guarded
    inside (rollups, colfill, chart-index rebuild, lock backoff)."""
    from . import maintenance
    while True:
        try:
            eff = await maintenance.effective_retention()
            delay = maintenance.seconds_until_thin_window(
                eff["thin_window_start"])
        except Exception:
            log.exception("history retention: could not schedule the "
                          "window — retrying in an hour")
            delay = _RETENTION_RECHECK_S
        if delay > _RETENTION_RECHECK_S:
            await asyncio.sleep(_RETENTION_RECHECK_S)
            continue
        await asyncio.sleep(delay)
        try:
            eff = await maintenance.effective_retention()
            if (eff["detail_days"] > 0 or eff["json_days"] > 0) \
                    and eff["thin_window_minutes"] > 0:
                await asyncio.to_thread(maintenance.run_thin_night, eff)
        except Exception:
            log.exception("history retention pass failed — nothing "
                          "ages out until a pass succeeds")


# /docs, /redoc, /openapi.json are exposed by default in FastAPI and
# advertise the shapes of every route — including /ingest/* and
# /ingest/capture/* — to anyone who can hit the URL. They also load
# CDN scripts (Swagger UI), which exacerbates the missing CSP. Disable
# in production; set DEBUG=1 (or any truthy value) to re-enable for
# local development.
_DEBUG = env_value("DEBUG").strip().lower() in ("1", "true", "yes")
app = FastAPI(
    title="zasder weather",
    lifespan=lifespan,
    docs_url="/docs" if _DEBUG else None,
    redoc_url="/redoc" if _DEBUG else None,
    openapi_url="/openapi.json" if _DEBUG else None,
)

@app.exception_handler(RequestValidationError)
async def _validation_error_no_echo(request: Request,
                                    exc: RequestValidationError) -> JSONResponse:
    """422 bodies minus the "input" echo. Pydantic's default includes the
    rejected value verbatim — for credential-carrying routes (wu-station
    upload_key, the WU api key) the app renders that body in a persistent
    label, redisplaying a just-typed secret the SecureField hid."""
    errors = [{k: v for k, v in e.items() if k != "input"}
              for e in exc.errors()]
    return JSONResponse(status_code=422,
                        content={"detail": jsonable_encoder(errors)})


# Throttled "database busy" logging, one line per path per minute — the
# same shape as _log_auth_failure below. Process-global; mutated only on
# the event loop thread.
_DB_BUSY_LOG_TS: dict[str, float] = {}
_DB_BUSY_LOG_INTERVAL_S = 60.0
_DB_BUSY_LOG_MAX_PATHS = 256


def _log_db_busy(path: str) -> None:
    now = time.monotonic()
    last = _DB_BUSY_LOG_TS.get(path)
    if last is not None and now - last < _DB_BUSY_LOG_INTERVAL_S:
        return
    if len(_DB_BUSY_LOG_TS) >= _DB_BUSY_LOG_MAX_PATHS:
        _DB_BUSY_LOG_TS.clear()
    _DB_BUSY_LOG_TS[path] = now
    log.warning("database busy on %s — answered 503 Retry-After (throttled: "
                "1 line/min/path)", path)


@app.exception_handler(db.DatabaseUnavailable)
async def _database_unavailable(request: Request, exc: db.DatabaseUnavailable):
    """The maintenance lease is held (a restore is swapping files): a
    request that could not get a connection in time is told to retry,
    never served from the wrong file (R21-01)."""
    return JSONResponse(status_code=503, content={"detail": str(exc)},
                        headers={"Retry-After": "5"})


@app.exception_handler(sqlite3.OperationalError)
async def _sqlite_busy_to_503(request: Request,
                              exc: sqlite3.OperationalError):
    """A writer that waited out busy_timeout behind a long job (the
    chart-index build, a rollup rebuild) used to surface as a 500 — which
    a LilyGO counts toward its wipe heuristic and a relay client treats as
    "the server is broken". It is neither: 503 + Retry-After says "come
    back in a moment", and every client here already retries. Any OTHER
    OperationalError is a real fault and still 500s exactly as before."""
    if not db.is_lock_error(exc):
        raise exc
    _log_db_busy(request.url.path)
    return JSONResponse(status_code=503,
                        content={"detail": "database busy, retry"},
                        headers={"Retry-After": "5"})


app.include_router(capture_router)
app.include_router(discovery_router)
if settings.mcp_enabled:
    # 2.1: read-only MCP at POST /mcp, and the OAuth 2.1 authorization
    # server + discovery documents that let connectors reach it. One
    # switch for both (SEC-2): MCP_ENABLED=0 and none of these routes
    # exist, the well-known documents included.
    app.include_router(mcp_router)
    app.include_router(oauth_router)
app.include_router(ingest_router)
app.include_router(_public.router)
app.include_router(diagnostics.router)   # 2.9: /api/diagnostics + the field census
if _private is not None:
    _private.register(app)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


# ───────────────────────── security middleware ─────────────────────────
# Two layers of hardening recommended by an external code review:
#   1. TrustedHostMiddleware — reject requests whose Host header doesn't
#      match an allow-list. Defends against Host-header poisoning where we
#      generate absolute URLs from the request: since 2.1 the OAuth
#      metadata documents and the /mcp WWW-Authenticate challenge do
#      (app/oauth.py `issuer`). Their first line of defence is
#      PUBLIC_BASE_URL, which fixes the origin regardless of Host; their
#      second is a Host sanity check that refuses anything but
#      host[:port]. This allow-list is the third. Configurable via the
#      ALLOWED_HOSTS env var (comma-separated). Defaults to "*" (accept
#      anything) so the public template works out-of-box; set this in
#      Fly secrets for production deploys (e.g.
#      ALLOWED_HOSTS="weather.example.com,*.fly.dev").
#   2. Browser security headers — CSP, HSTS, X-Content-Type-Options,
#      X-Frame-Options, Referrer-Policy. Especially important on the
#      public HTML status page; documents loading CDN scripts (Swagger UI
#      in DEBUG mode) need a CSP that allows them.

_allowed_raw = (env_value("ALLOWED_HOSTS") or "*").strip()
_ALLOWED_HOSTS = [h.strip() for h in _allowed_raw.split(",") if h.strip()] or ["*"]
if _ALLOWED_HOSTS != ["*"]:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_ALLOWED_HOSTS)

# 3. Global body-size cap (added last → outermost middleware → runs FIRST):
#    bounds every request body before FastAPI parses JSON or checks auth, so
#    an anonymous malformed/chunked request can't stream unbounded data into
#    memory. See app/limits.py. Covers the /static mount too.
app.add_middleware(BodySizeLimitMiddleware)


class EcowittTokenScrub:
    """Pure-ASGI scrub for /ingest/ecowitt's query-string credential
    (CodeRabbit, PR #33): Ecowitt hardware can only carry the token in the
    URL, and uvicorn's default access logger prints the query string — so
    the live ingest token would land in the server logs on every upload.
    This moves the token into the X-Ingest-Token header (the route's
    preferred channel) and redacts it in scope['query_string'] BEFORE the
    app runs; uvicorn formats its access line from this same scope dict at
    response time, so the logged line shows token=REDACTED."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        # rstrip: a gateway configured with a trailing slash 307s, and
        # uvicorn logs the ORIGINAL query string of that redirect — the
        # exact leak this middleware exists to prevent, triggered by the
        # most likely misconfiguration (R11).
        if (scope.get("type") == "http"
                and scope.get("path", "").rstrip("/") == "/ingest/ecowitt"
                and b"token=" in scope.get("query_string", b"")):
            from urllib.parse import parse_qsl, urlencode
            pairs = parse_qsl(scope["query_string"].decode("latin-1"),
                              keep_blank_values=True)
            token = next((v for k, v in pairs if k == "token"), "")
            if token:
                try:
                    encoded = token.encode("latin-1")
                except UnicodeEncodeError:
                    # A non-latin-1 token can't be a valid credential; skip
                    # the header (the route will 401) instead of 500ing
                    # before auth (CodeRabbit).
                    encoded = None
                if encoded is not None:
                    scope["headers"] = list(scope.get("headers", [])) + [
                        (b"x-ingest-token", encoded)]
            scope["query_string"] = urlencode(
                [(k, "REDACTED" if k == "token" else v)
                 for k, v in pairs]).encode("latin-1", errors="replace")
        await self.app(scope, receive, send)


app.add_middleware(EcowittTokenScrub)


# ── Inline-script CSP hashes ─────────────────────────────────────────────
# script-src deliberately carries no 'unsafe-inline': the public pages are
# the one place untrusted text (station names, location) meets HTML, so a
# blanket allowance would hand any markup slip a script foothold. But the
# pages DO run two inline scripts of our own — the embed's height
# broadcast and the spinner settle — and 'self' does not cover inline
# bodies, so browsers silently dropped both for as long as this CSP has
# existed (the eternally-spinning anemometer, and every auto-height
# "blank band" report: the messages were simply never posted). Allow
# exactly those two bodies by sha256 hash; anything else stays blocked.


def _csp_hash(script_body: str) -> str:
    """CSP source token for one inline script: sha256 over the exact bytes
    between the <script> tags, base64 as the spec requires."""
    digest = hashlib.sha256(script_body.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


_CSP_SCRIPT_HASHES: str | None = None


def _csp_script_hashes() -> str:
    # Cached after the first request: identical for the process's life.
    global _CSP_SCRIPT_HASHES
    if _CSP_SCRIPT_HASHES is None:
        _CSP_SCRIPT_HASHES = (_csp_hash(_public.EMBED_HEIGHT_SCRIPT) + " "
                              + _csp_hash(_pd.SPINNER_SCRIPT))
    return _CSP_SCRIPT_HASHES


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """Add a baseline set of browser security headers to every response.
    These mostly matter for HTML responses (the /status page and FastAPI's
    /docs when DEBUG=1) but cost nothing to set on JSON responses too."""
    response = await call_next(request)
    # Conservative CSP — page renders inline styles + same-origin images.
    # When DEBUG=1 and /docs is enabled, Swagger UI also needs cdn.jsdelivr.net
    # for its script and style assets; we allow that selectively.
    # /embed is the ONE page other sites may iframe (the operator's public
    # dashboard on their own homepage — the WeatherLink-embeddablePage use
    # case). It is anonymous, read-only, and has no actions, so there is
    # nothing for a framing page to clickjack. Everything else stays DENY.
    framable = request.url.path == "/embed"
    fa = "frame-ancestors *" if framable else "frame-ancestors 'none'"
    if _DEBUG:
        csp = ("default-src 'self'; "
               "img-src 'self' data: https://tile.openstreetmap.org; "
               "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
               f"script-src 'self' {_csp_script_hashes()} https://cdn.jsdelivr.net; "
               f"connect-src 'self'; {fa}")
    else:
        # OpenStreetMap's tiles for the lightning rings' basemap (2.6), the
        # only third-party origin the page loads, and only images.
        csp = ("default-src 'self'; "
               "img-src 'self' data: https://tile.openstreetmap.org; "
               "style-src 'self' 'unsafe-inline'; "
               f"script-src 'self' {_csp_script_hashes()}; "
               f"connect-src 'self'; {fa}")
    response.headers.setdefault("Content-Security-Policy", csp)
    response.headers.setdefault("Strict-Transport-Security",
                                 "max-age=63072000; includeSubDomains")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    if not framable:
        response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy",
                                 "geolocation=(), microphone=(), camera=()")
    return response


# ── 2.1 server recommendations: more disk / memory, one tap ──────────
# Reads this machine and its volume through the Machines API the backend
# already holds a deploy token for (self_update.py) and says whether a
# bigger volume or more memory would help, with Fly's list price for the
# difference. `available: false` (with the reason) on a box without the
# token — a guest instance, local Docker — and the apps hide the card.
# See app/machine_advice.py.

@app.get("/api/server/advice", dependencies=[Depends(require_write_token)])
async def api_server_advice(refresh: bool = Query(False)) -> JSONResponse:
    """Write-tier like `apply` (2.1 review, SEC-6): the answer names the
    machine size, live RSS, OOM history and the volume id, which is the
    operator's infrastructure, not weather. A share-link guest or the App
    Store reviewer token gets 401 and the apps hide the card."""
    from . import machine_advice
    return JSONResponse(await machine_advice.advice(refresh=refresh))


class ServerAdviceApplyIn(BaseModel):
    kind: str = Field(pattern=r"^(volume|memory)$")
    target: int = Field(ge=1, le=100_000)


@app.post("/api/server/advice/apply",
          dependencies=[Depends(require_write_token)])
async def api_server_advice_apply(body: ServerAdviceApplyIn) -> JSONResponse:
    """Extend the volume (online) or set the machine's memory (Fly reboots
    the machine, so the app confirms first and then waits for it to come
    back). Validated against the machine as it is NOW, never the cached
    advice: a stale card cannot shrink anything."""
    from . import machine_advice
    try:
        out = await machine_advice.apply(body.kind, body.target)
    except machine_advice.ApplyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:  # noqa: BLE001 — Fly said no; say what it said
        log.warning("server advice apply failed: %s", e)
        raise HTTPException(status_code=502,
                            detail=f"Fly did not accept the change: {e}")
    return JSONResponse(out)


# ── The public site's deeper pages (2.6, Volney 10-10) ─────────────────
#
# History, records and climate, storms and reports for people without the
# apps. Anonymous BY OPT-IN exactly like /embed: every one 404s unless the
# public dashboard is on, shows only the stations the front page shows,
# names a station by its public id (map_beacon.station_id, never the MAC),
# and publishes only the station's own measurements: no coordinates, no
# settings, and none of the owner's licensed forecast text. Cached per
# address for ten minutes under the publishing-policy generation, so a
# sharing change reaches the next visitor (F26-01).


# ── Station display (2.8) ──────────────────────────────────────────────
# A room display for a 10" screen, a TV or a spare tablet. The page is a
# static shell with no data in it; its script (static/display/) asks one of
# two routes for the readings: the anonymous one while the public dashboard
# is on, or the token one with a READ token carried in the URL fragment
# (never the query string, so it stays out of access logs).


@app.get("/api/display", dependencies=[Depends(require_token)])
async def station_display_data(
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """The display's readings for a read token: every weather station on
    the server, by MAC. `can_write` lets the page refuse to run on an owner
    token: a wall display should hold a view-only link."""
    from . import station_display as _sd
    devices = await db.list_devices()
    weather = [(d["mac"], d) for d in devices if not db.is_air_monitor_device(d)]
    air = next((d for d in devices if db.is_air_monitor_device(d)), None)
    place = (await effective_server_name())["name"] or "Weather"
    coords = _sd.place_coords([d for _, d in weather])
    payload = await _sd.cached("private", lambda: _sd.build(
        weather, air, public=False, place=place, coords=coords))
    out = dict(payload)
    out["can_write"] = tokens_match(_extract_bearer(authorization),
                                    settings.write_tokens)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/config/backup", dependencies=[Depends(require_write_token)])
async def api_config_backup() -> dict[str, Any]:
    """Everything the operator configured by hand, so it survives losing the
    server. No tokens and no SMTP password — see app/config_backup.py.

    Write-gated despite being a GET: the export carries alert recipient email
    addresses, SMTP host/username/from and the operator's device coordinates —
    exactly what GET /api/alerts hides from the read-only reviewer token. A
    read-gated backup made that redaction a one-request bypass."""
    return await config_backup.export_config()


# ── Database backup (1.7) ────────────────────────────────────────────────
# Job pattern, learned the hard way on day one: the inline version VACUUMed
# BEFORE sending any bytes, so a real-sized history sat silent past the
# client's 60s timeout (and Fly's idle timeout) — Volney's own instance
# timed out on the first try. Now: POST starts the snapshot in the
# background, GET /status polls it, GET the file streams bytes immediately
# because the file already exists. Process-global job state, one at a time
# (reset per test in conftest, like main's other module caches).
_DB_BACKUP_JOB: dict[str, Any] = {"state": "idle"}
_DB_BACKUP_TASK: asyncio.Task | None = None
_DB_BACKUP_FRESH_MS = 10 * 60_000     # a ready snapshot is reusable this long

# /api/storage (2.0, 2026-09-01): the measurement is a background job with
# a cached result, same one-at-a-time process-global shape as the backup
# job above and reset per test the same way. See api_storage for why a
# request-time scan cannot be bounded on a 2 GB database.
_STORAGE_JOB: dict[str, Any] = {"state": "idle"}
_STORAGE_TASK: asyncio.Task | None = None
# Bumped by every database restore (2.8). A storage job started before a
# restore measured the OLD file: it must neither write its report into the
# restored database's cache nor publish it (CodeRabbit, #132).
_STORAGE_EPOCH = 0
_STORAGE_FRESH_MS = 6 * 3_600_000     # a cached report is served this long


def _db_backup_job_expired(job: dict[str, Any], now_ms: int) -> bool:
    """A ready snapshot nobody downloaded inside the fresh window. The
    status endpoint reports it as 'expired' and the sweep may delete it."""
    return (job.get("state") == "ready"
            and now_ms - int(job.get("finished_ms") or 0) >= _DB_BACKUP_FRESH_MS)


def _db_backup_keep_path(now_ms: int) -> Path | None:
    """The one snapshot file the sweep must leave alone: a running job's
    (while its task is alive — a VACUUM of a multi-GB database outlives the
    fresh window) or a ready-and-fresh one. Expired, errored, and dead-task
    jobs keep nothing."""
    job = _DB_BACKUP_JOB
    path = job.get("path")
    if not path:
        return None
    if job.get("state") == "running":
        task = _DB_BACKUP_TASK
        return Path(path) if task is not None and not task.done() else None
    if job.get("state") == "ready" and not _db_backup_job_expired(job, now_ms):
        return Path(path)
    return None


def _sweep_orphan_snapshots(*, at_boot: bool = False) -> dict[str, Any]:
    """Delete leftover `.dbbackup-*` files (sync — call via to_thread).
    At boot nothing can be in flight in this process, so any age goes.
    Otherwise only files past the fresh window: the inline GET path
    VACUUMs into an UNTRACKED file, and its mtime stays fresh while the
    write runs."""
    from . import maintenance
    now_ms = int(time.time() * 1000)
    return maintenance.sweep_stale_snapshots(
        now_ms, None if at_boot else _db_backup_keep_path(now_ms),
        max_age_ms=None if at_boot else _DB_BACKUP_FRESH_MS)


def _db_backup_dest() -> Path:
    """Pick a directory with room for a full copy of the database.

    Data volumes are often sized just above the database itself (Fly volumes
    especially), so VACUUM INTO next to the DB dies with SQLite's 'database
    or disk is full' once history grows past half the volume — after minutes
    of work, with no hint WHOSE disk (2026-08-22, Volney's own instance).
    The root filesystem is a separate disk with its own free space; use it
    when the volume can't hold a second copy. When nothing can, refuse
    up front with a sized, human message instead of running the long VACUUM
    into a wall."""
    src = Path(settings.database_path)
    need = src.stat().st_size
    for side in ("-wal", "-shm"):
        p = Path(str(src) + side)
        # No exists() pre-check (R6): SQLite deletes the sidecars when the
        # last connection closes, and this app opens/closes aiosqlite
        # connections constantly — exists() then stat() raced exactly that
        # window and 500'd the backup endpoints intermittently (also the
        # suite's ~1-in-3 backup-test flake). A vanished sidecar simply
        # doesn't need space.
        try:
            need += p.stat().st_size
        except OSError:
            pass
    need = int(need * 1.02) + 32 * 1024 * 1024   # slack for mid-VACUUM growth
    from . import disk_watch
    candidates = (src.parent, Path(tempfile.gettempdir()))
    usage: dict[Path, Any] = {}
    for d in candidates:
        try:
            usage[d] = shutil.disk_usage(d)
        except OSError:
            continue
    # Two passes (2.4, D2). First one that can take the copy AND stay
    # under the disk watchdog's warn line: a backup is not allowed to be
    # the reason the operator's phone says the server is running out of
    # room. Only if nowhere is comfortable does bare room decide — a
    # snapshot that fits is worth a minute of a loud gauge, and
    # disk_watch skips its ticks while the job is registered anyway.
    for comfortable in (True, False):
        for d in candidates:
            u = usage.get(d)
            if u is None or u.free < need:
                continue
            writable = u.used + u.free
            projected = ((u.used + need) / writable * 100) if writable else 100.0
            if comfortable and projected >= disk_watch.WARN_PCT:
                continue
            return d / f".dbbackup-{secrets.token_hex(8)}.db"
    detail = ", ".join(f"{d} has {u.free // 2**20} MB free"
                       for d, u in usage.items())
    raise HTTPException(
        status_code=507,
        detail=(f"Not enough free disk on the server for a database "
                f"snapshot — it needs about {need // 2**20} MB ({detail})."))


async def _run_db_backup(job: dict[str, Any], dest: Path) -> None:
    """VACUUM INTO on a FRESH connection (the pooled one always has
    statements in progress and VACUUM refuses; a raw file copy of a live
    WAL database can capture a torn state). Consistent, compacted, and on
    aiosqlite's worker thread so the event loop never blocks."""
    from . import copy_jobs
    try:
        await db.wait_open()
        # Registered for the length of the copy so the disk watchdog does
        # not report our own second copy of the database as the volume
        # filling up (D2, Doren 2026-09-20).
        with copy_jobs.running("backup", dest):
            # A counted connection (B-02): a restore cannot rename the
            # database under the VACUUM; it waits or answers 409.
            async with db.counted_open_connection(settings.database_path) as conn:
                await conn.execute("VACUUM INTO ?", (str(dest),))
        job.update(state="ready", size=dest.stat().st_size,
                   finished_ms=int(time.time() * 1000))
    except Exception as e:
        # The job dict carries the failure — this task's exception must
        # never vanish into a fire-and-forget void.
        dest.unlink(missing_ok=True)
        job.update(state="error", error=str(e))


@app.post("/api/backup/database", dependencies=[Depends(require_write_token)])
async def api_backup_database_start() -> dict[str, Any]:
    """Start (or reuse) a snapshot job. Idempotent: a running job answers
    'running', a fresh ready snapshot answers 'ready' — double-taps and
    HTTP retries never stack VACUUMs."""
    global _DB_BACKUP_JOB, _DB_BACKUP_TASK
    job = _DB_BACKUP_JOB
    now_ms = int(time.time() * 1000)
    # Trust "running" only while the task is actually alive (CodeRabbit,
    # PR #27): _run_db_backup catches Exception but a CANCELLED task (app
    # shutdown mid-backup) left state="running" forever, and this early
    # return then refused every later backup until a process restart.
    if job.get("state") == "running":
        task = _DB_BACKUP_TASK
        if task is not None and not task.done():
            return {"state": "running"}
        job["state"] = "error"
        job.setdefault("error", "previous backup was interrupted")
    if (job.get("state") == "ready"
            and Path(job.get("path", "")).exists()
            and now_ms - int(job.get("finished_ms") or 0) < _DB_BACKUP_FRESH_MS):
        return {"state": "ready", "size": job.get("size")}
    # Sweep a stale/error leftover before starting fresh — this job's own
    # file, then every orphan past the fresh window in both candidate
    # directories, BEFORE the free-space check counts what is left.
    if job.get("path"):
        Path(job["path"]).unlink(missing_ok=True)
    _DB_BACKUP_JOB = {"state": "idle"}
    # Inline, not to_thread: an await here would open a window between
    # the idempotency checks above and the claim below for a second POST
    # to stack a VACUUM. Two directory globs and a few unlinks.
    _sweep_orphan_snapshots()
    dest = _db_backup_dest()
    _DB_BACKUP_JOB = {"state": "running", "path": str(dest), "started_ms": now_ms}
    _DB_BACKUP_TASK = asyncio.create_task(_run_db_backup(_DB_BACKUP_JOB, dest))
    return {"state": "running"}


@app.get("/api/backup/database/status", dependencies=[Depends(require_write_token)])
async def api_backup_database_status() -> dict[str, Any]:
    job = _DB_BACKUP_JOB
    out: dict[str, Any] = {"state": job.get("state", "idle")}
    if _db_backup_job_expired(job, int(time.time() * 1000)):
        # Past the fresh window: the next POST starts over and the sweep
        # may already have removed the file. Never advertised as ready.
        out["state"] = "expired"
    elif job.get("state") == "ready":
        out["size"] = job.get("size")
    if job.get("state") == "error":
        out["error"] = job.get("error")
    return out


@app.get("/api/backup/database", dependencies=[Depends(require_write_token)])
async def api_backup_database() -> FileResponse:
    """Download the snapshot. With a ready job: streams it (bytes flow
    immediately — no silent VACUUM window for timeouts to kill) and the
    file+job are cleared after the send. Without one: VACUUMs inline, which
    stays fine for small databases and curl one-liners.

    Write-gated despite being a GET, harder than config/backup even: the
    file is everything — alert prefs including the app-managed SMTP
    password, guest tokens, the works."""
    global _DB_BACKUP_JOB
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    job = _DB_BACKUP_JOB
    if _db_backup_job_expired(job, int(time.time() * 1000)):
        # The status route already calls this snapshot expired and the
        # next POST refuses to reuse it; a direct GET used to hand it out
        # anyway (R18 finding 8). Gone, and say so.
        Path(job.get("path", "")).unlink(missing_ok=True)
        _DB_BACKUP_JOB = {"state": "idle"}
        raise HTTPException(status_code=410,
                            detail="that snapshot expired; start a new one "
                                   "with POST /api/backup/database")
    if job.get("state") == "ready" and Path(job.get("path", "")).exists():
        dest = Path(job["path"])
        _DB_BACKUP_JOB = {"state": "idle"}

        def _cleanup(p: Path = dest) -> None:
            p.unlink(missing_ok=True)

        return FileResponse(
            dest, media_type="application/vnd.sqlite3",
            filename=f"zasder-weather-{stamp}.db",
            background=BackgroundTask(_cleanup))
    from . import copy_jobs
    dest = _db_backup_dest()
    await db.wait_open()
    with copy_jobs.running("backup", dest):
        # Counted (B-02), like the background snapshot above.
        try:
            async with db.counted_open_connection(settings.database_path) as conn:
                await conn.execute("VACUUM INTO ?", (str(dest),))
        except Exception:
            dest.unlink(missing_ok=True)
            raise
    return FileResponse(
        dest, media_type="application/vnd.sqlite3",
        filename=f"zasder-weather-{stamp}.db",
        background=BackgroundTask(lambda: dest.unlink(missing_ok=True)))


# ── Database restore (2.1) — see app/restore.py for the gate and the swap.

def _restore_other_busy() -> str | None:
    """What main.py knows and restore.py cannot see: the backup job."""
    job = _DB_BACKUP_JOB
    if job.get("state") == "running":
        task = _DB_BACKUP_TASK
        if task is not None and not task.done():
            return "a database backup is being prepared; try again when it is done"
    return None


@app.post("/api/backup/database/restore/challenge",
          dependencies=[Depends(require_write_token)])
async def api_restore_challenge() -> dict[str, Any]:
    """Step one of the two-step: a one-shot nonce plus what is about to be
    replaced, so the app can put a number in its confirmation."""
    out = _restore.issue_challenge()
    try:
        out["current_rows"] = await _restore.current_rows()
        out["rows_known"] = True
    except Exception:          # a missing table on a fresh box is not a refusal
        # Unknown is not zero (R21-07): the app must not say "empty".
        out["current_rows"] = None
        out["rows_known"] = False
    return out


@app.post("/api/backup/database/restore",
          dependencies=[Depends(require_write_token)])
async def api_restore_database(
        request: Request,
        x_restore_challenge: Annotated[str | None, Header()] = None,
        x_restore_sha256: Annotated[str | None, Header()] = None,
        content_length: Annotated[int | None, Header()] = None,
) -> dict[str, Any]:
    """Step two: the snapshot itself as the raw request body. Answers as
    soon as the bytes are on disk and their digest checks out; validation
    and the swap run behind `.../restore/status`."""
    return await _restore.start_restore(
        request.stream(), challenge=x_restore_challenge,
        sha256_hex=x_restore_sha256, content_length=content_length,
        other_busy=_restore_other_busy)


@app.get("/api/backup/database/restore/status",
         dependencies=[Depends(require_write_token)])
async def api_restore_status() -> dict[str, Any]:
    return _restore.status()


@app.post("/api/config/restore", dependencies=[Depends(require_write_token)])
async def api_config_restore(payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """Apply a backup. Write-gated: this replaces alert rules for everyone
    using this backend, so the read-only reviewer token must not reach it."""
    try:
        summary = await config_backup.import_config(payload)
    except config_backup.RestoreError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 2.7: a restored correction or location writes automatic logbook
    # entries (db.set_calibration / set_device_location), which a cached
    # public history page must not hide for ten minutes (CodeRabbit, PR #97).
    await _logbook_changed()
    return {"ok": True, "restored": summary,
            "note": ("SMTP password is never included in a backup — re-enter "
                     "it in Alerts if you use email alerts.")}


# ── App-minted read-only share tokens ("Share read-only access") ─────────
# The env-secret GUEST_API_TOKENS path required the fly CLI, which family
# sharing can't ask of anyone. These are the same read-only contract, minted
# from the app: valid on GETs (require_token unions db.guest_token_cache),
# never in write_tokens. ALL THREE routes are write-gated — a guest must not
# be able to mint further guests, enumerate other people's tokens, or revoke
# the operator's shares.

class GuestTokenBody(BaseModel):
    label: str | None = Field(default=None, max_length=64)
    # 1.9: mint the WRITE tier instead. Never changeable after mint — an
    # upgrade path would turn every leaked read link into a latent write
    # link; the owner mints a new zww_ link deliberately instead.
    write: bool = False


@app.post("/api/guest-tokens", dependencies=[Depends(require_write_token)])
async def api_create_guest_token(body: GuestTokenBody | None = None) -> dict[str, Any]:
    """Mint a read-only share token. The list never carries token values —
    list/revoke/rename work with the short id. The full value surfaces in
    exactly two write-gated places: this response, and the deliberate
    re-share reveal below (added 1.7 so one person's several devices can
    reuse one token)."""
    label = (body.label or "").strip() if body and body.label else None
    can_write = bool(body and body.write)
    if can_write and not label:
        # The tier's contract is per-person attribution: an unnamed write
        # link makes the audit trail say "somebody". Refuse up front.
        raise HTTPException(status_code=400,
                            detail="write links need a name — the change "
                                   "log records who did what")
    token = ("zww_" if can_write else "zwg_") + secrets.token_hex(16)
    now_ms = int(time.time() * 1000)
    await db.add_guest_token(token, label or None, now_ms,
                             can_write=can_write)
    return {"token": token, "id": token[:db.GUEST_TOKEN_ID_LEN],
            "label": label or None, "created_ms": now_ms,
            "can_write": can_write}


@app.get("/api/guest-tokens", dependencies=[Depends(require_write_token)])
async def api_list_guest_tokens() -> dict[str, Any]:
    # Flush the in-memory auth stamps first, so "last used" is current the
    # moment the owner looks. last_used_ms is best-effort by design: stamps
    # between the last flush and a process restart are lost, which can only
    # UNDER-report recency — fine for "is anyone still using this share".
    await db.flush_guest_last_used()
    rows = await db.list_guest_tokens()
    # Deliberately app-minted tokens ONLY: the env-configured reviewer/guest
    # tokens stay invisible here (Volney's call, 2026-08-23 — "okay if it
    # doesn't show in the list"). If a row you can't place appears, it is
    # NOT the reviewer; it's an app-minted share.
    return {"tokens": [{"id": r["token"][:db.GUEST_TOKEN_ID_LEN],
                        "label": r["label"], "created_ms": r["created_ms"],
                        "last_used_ms": r["last_used_ms"],
                        "can_write": bool(r.get("can_write"))}
                       for r in rows]}


@app.get("/api/write-audit", dependencies=[Depends(require_write_token)])
async def api_write_audit(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    """The write-share change log (1.9), newest first: who (label + token
    tail), did what (method + path), when. Owner-only — the audit exists
    FOR the owner, and its rows name the other holders."""
    return {"entries": await db.list_write_audit(limit)}


@app.patch("/api/guest-tokens/{token_id}", dependencies=[Depends(require_write_token)])
async def api_rename_guest_token(token_id: str,
                                 body: GuestTokenBody) -> dict[str, Any]:
    """Relabel a share (labels used to be set-at-mint only). A null/empty
    label clears it back to unnamed."""
    label = (body.label or "").strip() or None
    n = await db.rename_guest_token(token_id, label)
    if n == 0:
        raise HTTPException(status_code=404, detail="no such share token")
    return {"ok": True, "id": token_id, "label": label}


@app.get("/api/guest-tokens/{token_id}/token",
         dependencies=[Depends(require_write_token)])
async def api_reveal_guest_token(token_id: str) -> dict[str, Any]:
    """Full token value by id — the re-share path (one person, several
    devices, ONE token to manage). This deliberately amends the original
    mint-only surfacing contract: the list still never carries token
    values, and this route is write-gated, so revealing adds no capability
    an api_token holder doesn't already have by minting. Write-gated
    despite being a GET, same reasoning as the config export."""
    row = await db.get_guest_token(token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such share token")
    return {"token": row["token"], "id": token_id, "label": row["label"],
            "created_ms": row["created_ms"]}


@app.delete("/api/guest-tokens/{token_id}", dependencies=[Depends(require_write_token)])
async def api_revoke_guest_token(token_id: str) -> dict[str, Any]:
    n = await db.delete_guest_token(token_id)
    if n == 0:
        raise HTTPException(status_code=404, detail="no such share token")
    return {"ok": True, "revoked": n}


# ── App-minted per-device ingest tokens ──────────────────────────────────
# The write-side siblings of the share tokens above, with the same surface
# and the same reasons: the single INGEST_TOKEN env secret is shared by
# every board and poller, so rotating it unpairs ALL of them at once
# (security review 2026-08-19, finding 4 — recovery needs physical access
# to each board's setup key). Mint one per device, revoke one at a time.
# Valid ONLY where the env INGEST_TOKEN is valid (/ingest/custom and
# discovery) — never a read or write API credential, which the tests pin.

class IngestTokenBody(BaseModel):
    label: str | None = Field(default=None, max_length=64)


@app.post("/api/ingest-tokens", dependencies=[Depends(require_write_token)])
async def api_create_ingest_token(body: IngestTokenBody | None = None) -> dict[str, Any]:
    """Mint a per-device ingest token. Same surfacing contract as the share
    tokens: the list never carries values; the full value appears here and
    in the deliberate re-provisioning reveal below."""
    token = "zwi_" + secrets.token_hex(16)
    label = (body.label or "").strip() if body and body.label else None
    now_ms = int(time.time() * 1000)
    await db.add_ingest_token(token, label or None, now_ms)
    return {"token": token, "id": token[:db.INGEST_TOKEN_ID_LEN],
            "label": label or None, "created_ms": now_ms}


@app.get("/api/ingest-tokens", dependencies=[Depends(require_write_token)])
async def api_list_ingest_tokens() -> dict[str, Any]:
    # Flush first so "last used" is current the moment the owner looks —
    # for a board posting every few seconds this is the "is it alive and
    # using ITS token?" answer.
    await db.flush_ingest_last_used()
    rows = await db.list_ingest_tokens()
    return {"tokens": [{"id": r["token"][:db.INGEST_TOKEN_ID_LEN],
                        "label": r["label"], "created_ms": r["created_ms"],
                        "last_used_ms": r["last_used_ms"]}
                       for r in rows]}


@app.patch("/api/ingest-tokens/{token_id}", dependencies=[Depends(require_write_token)])
async def api_rename_ingest_token(token_id: str,
                                  body: IngestTokenBody) -> dict[str, Any]:
    label = (body.label or "").strip() or None
    n = await db.rename_ingest_token(token_id, label)
    if n == 0:
        raise HTTPException(status_code=404, detail="no such ingest token")
    return {"ok": True, "id": token_id, "label": label}


@app.get("/api/ingest-tokens/{token_id}/token",
         dependencies=[Depends(require_write_token)])
async def api_reveal_ingest_token(token_id: str) -> dict[str, Any]:
    """Full token value by id — the re-provisioning path: a board that
    wiped its credential needs the same value pasted back, not a fresh mint
    that orphans the old row. Write-gated despite being a GET, same
    reasoning as the share-token reveal."""
    row = await db.get_ingest_token(token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such ingest token")
    return {"token": row["token"], "id": token_id, "label": row["label"],
            "created_ms": row["created_ms"]}


@app.delete("/api/ingest-tokens/{token_id}", dependencies=[Depends(require_write_token)])
async def api_revoke_ingest_token(token_id: str) -> dict[str, Any]:
    n = await db.delete_ingest_token(token_id)
    if n == 0:
        raise HTTPException(status_code=404, detail="no such ingest token")
    return {"ok": True, "revoked": n}


# ── Operator-triggered backend upgrade (Settings → "Update now") ─────────
# The push-button sibling of AUTO_UPDATE for operators who keep it off: the
# app checks /api/version (open, already carries update_available) and this
# write-gated endpoint applies the release ON DEMAND through the same
# machinery — image verified before the machine config is touched, same
# major only, never a downgrade. Operator intent replaces the maturity
# delay. The machine restarts on success, so the caller should treat a
# dropped connection as "probably applied" and re-poll /api/version.

@app.post("/api/update/apply", dependencies=[Depends(require_write_token)])
async def api_update_apply() -> dict[str, Any]:
    from . import self_update
    from .updates import is_newer, parse_version
    # One update at a time: a double-tap or HTTP retry otherwise POSTs the
    # machine update twice — a second restart for nothing (CODE_REVIEW_R5
    # R5-21). Non-blocking on purpose: the second caller learns instantly.
    lock: asyncio.Lock | None = getattr(app.state, "update_apply_lock", None)
    if lock is None:      # lazily built — binds to the running loop
        lock = app.state.update_apply_lock = asyncio.Lock()
    if lock.locked():
        raise HTTPException(status_code=409,
                            detail="an update is already being applied")
    async with lock:
        return await _update_apply_locked(self_update, is_newer, parse_version)


async def _update_apply_locked(self_update, is_newer, parse_version) -> dict[str, Any]:
    info = getattr(app.state, "update_info", None) or {}
    latest = info.get("latest")
    if not latest or not is_newer(latest, __version__):
        raise HTTPException(status_code=409,
                            detail=f"already up to date (v{__version__})")
    # Token check BEFORE the vouch fetch (R12): the manifest lookup is a
    # network round-trip (up to 10s), and a token-less instance — the
    # default for one-tap users mid-repair — was paying it just to receive
    # the 409 this cheap local check produces instantly.
    # Off Fly first (2.4.2, mirror issue #5): a Docker or bare install has
    # no machine to rewrite, so the token recipe below cannot help it. With
    # UPDATE_REQUEST_FILE set it hands the vetted tag to the operator's own
    # updater instead, through every gate the Fly path uses.
    on_fly = self_update._on_fly()
    if not on_fly:
        problem = self_update.request_file_problem()
        if problem:
            raise HTTPException(status_code=409, detail=problem)
        if self_update.one_tap_mode() != "request_file":
            raise HTTPException(status_code=409,
                                detail=self_update.OFF_FLY_DETAIL)
    elif not self_update._fly_token():
        raise HTTPException(
            status_code=409,
            detail="no deploy token on this instance — create one with "
                   "`fly tokens create deploy` and set it as the "
                   "FLY_API_TOKEN secret, then try again")
    if parse_version(latest)[0] != parse_version(__version__)[0]:
        # 1.9: a major may still one-tap when the TARGET release vouches
        # (upgrade.json's seamless_from covers this server's version) —
        # otherwise the fleet-stranding 409 the gate has always been.
        # Fails closed on any fetch/parse trouble.
        if not await self_update.upgrade_manifest_allows(latest, __version__):
            raise HTTPException(
                status_code=409,
                detail=f"v{latest} is a major upgrade and may carry manual "
                       "steps — follow the release notes to upgrade")
    repo = self_update._image_repo()
    if not await self_update.image_exists(repo, latest):
        raise HTTPException(
            status_code=409,
            detail=f"release v{latest} has no published image yet — "
                   "try again in a few minutes")
    if not on_fly:
        # A second tap (or an HTTP retry) for the tag already waiting on
        # the operator's updater: no second snapshot and no second trigger
        # for a watcher that fires on every change (R25-16).
        pending = self_update.pending_request(__version__)
        if pending and pending["tag"] == latest:
            return JSONResponse(status_code=202, content={
                "ok": True, "requested": latest, "already_requested": True,
                "note": "this release is already requested; the server's "
                        "own updater installs it"})
        # Checked before the snapshot, not after it (R25-29): a folder this
        # server cannot write fails now, not after minutes of VACUUM INTO.
        target = self_update._request_file()
        if target is None or not os.access(target.parent, os.W_OK):
            raise HTTPException(
                status_code=500,
                detail="could not write UPDATE_REQUEST_FILE; check the path "
                       "exists and this server can write to its folder")
        # The same safety net apply_update() lays before a Fly swap: the
        # host's updater runs the migrations the moment it acts, and a
        # vouched major may carry some. Best effort, like on Fly: no room
        # or a failed copy is logged and the request still goes.
        await self_update.snapshot_before_upgrade(latest)
        try:
            path = self_update.write_update_request(latest)
        except ValueError:
            raise HTTPException(
                status_code=409,
                detail="the release check returned a version this server "
                       "will not hand to an updater; nothing was requested"
            ) from None
        except OSError as e:
            raise HTTPException(
                status_code=500,
                detail=f"could not write UPDATE_REQUEST_FILE "
                       f"({e.strerror or e}); check the path exists and "
                       "this server can write to its folder") from e
        # 202: accepted, and the operator's updater does the rest. The apps
        # treat any 2xx as "applying" and poll /api/version for the change.
        return JSONResponse(status_code=202, content={
            "ok": True, "requested": latest, "path": str(path),
            "note": "update requested; this server's own updater installs "
                    "it, then re-check /api/version"})
    ok = await self_update.apply_update(latest)
    if not ok:
        raise HTTPException(status_code=502,
                            detail="the platform rejected the update — "
                                   "see the server logs")
    return {"ok": True, "applying": latest,
            "note": "the server restarts into the new release; "
                    "re-check /api/version shortly"}


class RetentionIn(BaseModel):
    """Merge-per-field like the sharing PUT: omitted = unchanged, -1 =
    forget the app override (env value takes over), 0 = off. Floors keep
    fat-finger values from eating history: row thinning can't be set
    tighter than 90 days, JSON trimming than 7."""
    detail_days: int | None = Field(default=None, ge=-1, le=3650)
    json_days: int | None = Field(default=None, ge=-1, le=3650)
    # 2.0 quiet-hour window. Start is "HH:MM" station-local ("" forgets
    # the app override); minutes is the nightly budget (0 = paused,
    # -1 = forget); batch rows floor at 200 (-1 = forget).
    thin_window_start: str | None = Field(default=None, max_length=5)
    thin_window_minutes: int | None = Field(default=None, ge=-1, le=1440)
    thin_batch_rows: int | None = Field(default=None, ge=-1, le=20000)


@app.get("/api/history-retention",
         dependencies=[Depends(require_write_token)])
async def get_history_retention() -> JSONResponse:
    from . import maintenance
    eff = await maintenance.effective_retention()
    eff["colfill_pending"] = await db.colfill_pending()
    for kv_key, out_key in (("history_thin_before_ms", "thin_watermark_ms"),
                            ("history_json_before_ms", "json_watermark_ms")):
        raw = await db.get_kv(kv_key)
        eff[out_key] = int(raw) if raw and str(raw).isdigit() else None
    # 2.0: the nightly pass's progress document (None before the first
    # night) — `nights_remaining` is the number the app shows.
    eff["thin_progress"] = await maintenance.thin_progress()
    return JSONResponse(eff)


@app.put("/api/history-retention",
         dependencies=[Depends(require_write_token)])
async def put_history_retention(body: RetentionIn) -> JSONResponse:
    from . import maintenance
    for name, floor in (("detail_days", 90), ("json_days", 7)):
        v = getattr(body, name)
        if v is not None and 0 < v < floor:
            raise HTTPException(
                status_code=400,
                detail=f"{name} must be 0 (off) or at least {floor}")
    if body.thin_batch_rows is not None and \
            0 <= body.thin_batch_rows < maintenance._THIN_BATCH_FLOOR:
        raise HTTPException(
            status_code=400,
            detail=f"thin_batch_rows must be at least "
                   f"{maintenance._THIN_BATCH_FLOOR}")
    if body.thin_window_start:
        try:
            maintenance.parse_thin_window_start(body.thin_window_start)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="thin_window_start must be HH:MM (24-hour, "
                       "station-local)")
    raw = await db.get_kv(maintenance._RETENTION_KV_KEY)
    stored: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                stored = parsed
        except ValueError:
            pass
    for name in ("detail_days", "json_days", "thin_window_minutes",
                 "thin_batch_rows"):
        v = getattr(body, name)
        if v is None:
            continue
        if v == -1:
            stored.pop(name, None)
        else:
            stored[name] = v
    if body.thin_window_start is not None:
        if body.thin_window_start == "":
            stored.pop("thin_window_start", None)
        else:
            stored["thin_window_start"] = body.thin_window_start.strip()
    # Cross-check the RESULT, not just each field (R11): thinning blanks
    # data_json on every row it keeps, so an effective json_days above
    # detail_days claims to keep JSON longer than thinning actually
    # allows — the payload is silently gone at the thinning boundary.
    def _eff(name: str, env_v: int) -> int:
        v = stored.get(name)
        return v if isinstance(v, int) else env_v
    eff_detail = _eff("detail_days", settings.history_detail_days)
    eff_json = _eff("json_days", settings.history_json_detail_days)
    if eff_detail > 0 and eff_json > eff_detail:
        raise HTTPException(
            status_code=400,
            detail=f"json_days ({eff_json}) cannot exceed detail_days "
                   f"({eff_detail}) — row thinning already blanks JSON "
                   "for everything past its window")
    await db.set_kv(maintenance._RETENTION_KV_KEY,
                    json.dumps(stored) if stored else None)
    eff = await maintenance.effective_retention()
    eff["colfill_pending"] = await db.colfill_pending()
    return JSONResponse(eff)


async def _run_storage_job(job: dict[str, Any], detail_days: int) -> None:
    """Full measurement on a worker thread, then into the kv cache. The
    job dict carries the outcome — like _run_db_backup, this task's
    exception must never vanish into a fire-and-forget void."""
    from . import maintenance, restore
    # Two counters: restore.SWAPS moves inside the maintenance lease before
    # the file does, _STORAGE_EPOCH in the post-swap hook. Either moving
    # means the report describes a database that is gone.
    epoch, swaps = _STORAGE_EPOCH, restore.SWAPS

    def same_database() -> bool:
        return epoch == _STORAGE_EPOCH and swaps == restore.SWAPS

    def restored_since() -> bool:
        """A restore swapped the database after this job started: the
        report describes a file that is gone. Forget it without writing it
        anywhere; the next GET measures the restored database."""
        if same_database():
            return False
        job.clear()
        job["state"] = "idle"
        return True

    try:
        report = await asyncio.to_thread(
            maintenance.storage_breakdown, None, detail_days)
    except Exception as e:
        if restored_since():
            return
        job.update(state="error", error=str(e))
        return
    if restored_since():
        return
    # The scan is minutes of work on a big archive; do not let a ten-second
    # lock wait on the one-row cache write throw it away (2026-09-02: nine
    # minutes measured, then "database is locked" on the put). Retry the
    # write with backoff, and keep the report in the job either way so the
    # next GET can serve it from memory even if the cache never lands.
    report["measured_ms"] = int(time.time() * 1000)
    job["report"] = report
    for attempt, delay in enumerate((0, 3, 6, 12, 24, 48)):
        if delay:
            await asyncio.sleep(delay)
        if restored_since():          # checked after every wait, before every write
            return
        try:
            # The check repeats inside the write, on the open connection,
            # where no swap can overlap it (CodeRabbit, #132): the loop's
            # check above cannot see a restore that lands while this task
            # waits for its worker thread.
            await asyncio.to_thread(maintenance.storage_cache_put, report,
                                    None, report["measured_ms"], same_database)
            break
        except Exception as e:
            if attempt == 5 or not db.is_lock_error(e):
                log.warning("storage report not cached (%s); serving from "
                            "memory until the next scan", e)
                break
    if restored_since():
        return
    job.update(state="ready", finished_ms=report["measured_ms"])


@app.get("/api/storage", dependencies=[Depends(require_write_token)])
async def api_storage(refresh: bool = False) -> JSONResponse:
    """Where the disk actually goes (1.9): file sizes, per-table bytes
    (when this sqlite exposes dbstat) and row counts, the observations
    data_json split, and the thinning state. Companion to /api/version's
    free-space number — that says HOW full, this says WITH WHAT.

    A background job with a cached result (2.0, 2026-09-01). The scan is
    a full read of the observations b-tree on a big database — minutes on
    Volney's 2.07 GB box, past Fly's 60 s proxy, and sqlite's progress
    handler can't interrupt dbstat's aggregate walk (one xNext call per
    b-tree, in C) — so no request can wait for it. Instead:

    - a cached report younger than _STORAGE_FRESH_MS answers at once with
      `state: "ready"` and its `measured_ms`;
    - otherwise (or with ?refresh=1) the job starts, or is already
      running, and the answer is `state: "measuring"` — carrying the
      stale report if there is one, and always the file sizes, so the
      app's decoder has its required `db_bytes`;
    - a failed job answers `state: "error"` once, then goes idle so the
      next GET retries.
    Every 1.9 key keeps its shape; `state` and `measured_ms` are new."""
    global _STORAGE_JOB, _STORAGE_TASK
    from . import maintenance
    now_ms = int(time.time() * 1000)
    job = _STORAGE_JOB
    # Trust "running" only while the task is alive (the backup job's
    # lesson): a task cancelled at shutdown must not read as measuring
    # forever.
    if job.get("state") == "running":
        task = _STORAGE_TASK
        if task is None or task.done():
            job["state"] = "error"
            job.setdefault("error", "previous measurement was interrupted")
    if job.get("state") == "error":
        _STORAGE_JOB = {"state": "idle"}
        _STORAGE_TASK = None
        return JSONResponse({**maintenance.storage_skeleton(),
                             "state": "error", "error": job.get("error")})

    cached = await asyncio.to_thread(maintenance.storage_cache_get)

    def _measuring(job: dict[str, Any]) -> JSONResponse:
        # The old report (its old measured_ms) when there is one, and the
        # skeleton always, so every key the app decodes is present.
        return JSONResponse({**maintenance.storage_skeleton(),
                             **(cached or {}), "state": "measuring",
                             "started_ms": job.get("started_ms")})

    # A live job outranks a fresh cache: after ?refresh=1 the poller (no
    # flag) must keep seeing "measuring" until the NEW report lands, or it
    # can't tell the refresh from a no-op.
    job = _STORAGE_JOB
    task = _STORAGE_TASK
    if (job.get("state") == "running"
            and task is not None and not task.done()):
        return _measuring(job)
    # A finished job's own report wins over an older cache read. Two ways
    # to get here with the cache behind the job: its cache write failed,
    # or (2.8, CI 2026-10-26) the job landed while the read above was in
    # flight, and the read returned the report from before the refresh.
    # Serving that as "ready" told a poller the old numbers were the new.
    report = job.get("report") if job.get("state") == "ready" else None
    if isinstance(report, dict) and (
            cached is None
            or report.get("measured_ms", 0) > cached.get("measured_ms", 0)):
        cached = report
    if (cached is not None and not refresh
            and now_ms - cached["measured_ms"] < _STORAGE_FRESH_MS):
        return JSONResponse({**cached, "state": "ready"})

    # Stale, absent, or refresh: start the job. The await here opens a
    # window for a concurrent GET to have started it first, so the claim
    # re-checks synchronously — two GETs racing through cannot both start
    # a job.
    eff = await maintenance.effective_retention()
    job = _STORAGE_JOB
    task = _STORAGE_TASK
    if not (job.get("state") == "running"
            and task is not None and not task.done()):
        job = _STORAGE_JOB = {"state": "running", "started_ms": now_ms}
        _STORAGE_TASK = asyncio.create_task(
            _run_storage_job(job, eff["detail_days"]))
    return _measuring(job)


@app.post("/api/update/check", dependencies=[Depends(require_write_token)])
async def api_update_check() -> JSONResponse:
    """On-demand release check (1.9). The background check runs at boot and
    then daily, so a release published an hour ago reads "up to date" for
    up to a day — this lets the app's "Check for updates now" ask right
    now. Same single GitHub-redirect lookup the daily check makes; the
    result lands in the same app.state, so /api/version and the status
    banner agree immediately."""
    checker = getattr(app.state, "update_checker", None)
    from . import updates as _updates
    if checker is None or not _updates._enabled():
        raise HTTPException(status_code=409,
                            detail="the update check is disabled on this "
                                   "server (UPDATE_CHECK=0)")
    if not await checker._check_once():
        raise HTTPException(status_code=502,
                            detail="couldn't reach GitHub to check — "
                                   "try again in a minute")
    return JSONResponse(_public.version_payload(app.state.update_info))


# ── Cloud-source integrations (Settings → Integrations) ──────────────────
# Configure the AmbientWeather / WeatherLink / Tempest / AirGradient /
# Ecowitt-cloud pollers from the app
# (server_kv, kv-over-env — the WU-key precedent) without a redeploy. ALL
# write-gated, and the GET is too: which providers an operator uses is
# operator business, and the response enumerates credential presence.

# ── Public dashboard config (Settings → Sharing, 1.7 apps) ──────────────
# The app-facing switch for the public page: on/off, which stations
# ("" = primary only, "all" = mirror every visible station, or a MAC csv),
# and the location label. kv-over-env like the WU key — env stays the
# scripted-setup path, the app value wins. Owner-only both ways: the GET
# reveals exposure posture, the PUT changes what the world sees.

class PublicDashboardBody(BaseModel):
    enabled: bool | None = None
    macs: str | None = Field(default=None, max_length=500)
    location: str | None = Field(default=None, max_length=80)
    logbook: bool | None = None     # 2.7: logbook markers on /weather/history


@app.get("/api/public-dashboard", dependencies=[Depends(require_write_token)])
async def api_public_dashboard_get() -> dict[str, Any]:
    return await _pd.effective_config()


@app.put("/api/public-dashboard", dependencies=[Depends(require_write_token)])
async def api_public_dashboard_put(body: PublicDashboardBody) -> dict[str, Any]:
    """Partial update; omitted fields keep their value. For macs/location an
    EMPTY STRING clears back to the env fallback (the SMTP contract)."""
    if body.enabled is not None:
        await db.set_kv("public_dashboard.enabled", "1" if body.enabled else "0")
    if body.macs is not None:
        m = body.macs.strip()
        await db.set_kv("public_dashboard.macs", m if m else None)
    if body.location is not None:
        loc = body.location.strip()
        await db.set_kv("public_dashboard.location", loc if loc else None)
    if body.logbook is not None:
        from . import logbook as _lb
        await db.set_kv(_lb.PUBLIC_KV, "1" if body.logbook else "0")
    # The page caches its HTML for ~100s — a config change must show on the
    # next visit, not two minutes later. Cleared under the build lock: a
    # bare clear raced an in-flight build, which could assign the OLD html
    # back into the cache after this PUT returned (CodeRabbit, 2026-08-21).
    from . import publish_policy as _pp
    _pp.bump()
    await _public.invalidate_dashboard_cache()
    return await _pd.effective_config()


@app.get("/api/integrations", dependencies=[Depends(require_write_token)])
async def api_integrations_status() -> dict[str, Any]:
    from . import integrations
    return {"providers": await integrations.status()}


@app.put("/api/integrations/{provider}", dependencies=[Depends(require_write_token)])
async def api_integrations_put(provider: str,
                               body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
    """Store fields (omitted = unchanged, empty = clear back to env — the
    SMTP-password partial-update contract) and apply immediately: the
    provider's poller restarts with the effective credentials."""
    from . import integrations
    if provider not in integrations.PROVIDERS:
        raise HTTPException(status_code=404,
                            detail=f"unknown provider {provider!r}; "
                                   f"known: {sorted(integrations.PROVIDERS)}")
    allowed = {f for f, _, _ in integrations.PROVIDERS[provider]}
    unknown = set(body) - allowed
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"unknown fields {sorted(unknown)}; "
                                   f"allowed: {sorted(allowed)}")
    try:
        await integrations.store(provider, body)
    except (TypeError, ValueError) as e:
        sid = body.get("station_id")
        if provider in integrations.STATION_PROVIDERS and sid not in (None, ""):
            try:
                int(sid)
            except (TypeError, ValueError):
                # The one bad value a person actually types (2.9, Thierry:
                # his WeatherLink login). Nothing was stored, so the keys
                # in THIS request are what can list the account.
                rows = await integrations.stations_within_budget(provider, body)
                have = (f" This account has: {integrations.name_stations(rows)}."
                        if rows else "")
                raise HTTPException(
                    status_code=400,
                    detail="Station ID is a number, not a name or a login."
                           + have)
        raise HTTPException(status_code=400, detail=f"bad value: {e}")
    running = await app.state.integration_manager.apply(provider)
    # One cheap authenticated call so wrong keys never save as a silent
    # success (CODE_REVIEW_R5 R5-07; the R3-21 serverNote precedent). The
    # values persist either way — an upstream outage must not block saving —
    # but the UI gets the failure to show next to the "On" pill.
    # 2.9: a check that failed over the station (none picked, or one the
    # account does not have) comes with the account's stations, so the app
    # can offer them instead of quoting ids out of a sentence. They are
    # the check's own listing: no second upstream call, on any save.
    stations: list[dict[str, str]] = []
    check = await integrations.probe(provider, found=stations)
    out: dict[str, Any] = {"ok": True, "running": running, "check": check,
                           "providers": await integrations.status()}
    if check is not None and stations:
        out["stations"] = stations
    return out


@app.delete("/api/integrations/{provider}", dependencies=[Depends(require_write_token)])
async def api_integrations_clear(provider: str) -> dict[str, Any]:
    """Clear every app-stored field for the provider. Env-configured
    credentials (if any) take back over; otherwise the poller stops."""
    from . import integrations
    if provider not in integrations.PROVIDERS:
        raise HTTPException(status_code=404, detail="unknown provider")
    await integrations.clear(provider)
    running = await app.state.integration_manager.apply(provider)
    return {"ok": True, "running": running,
            "providers": await integrations.status()}


@app.get("/api/sources", dependencies=[Depends(require_token)])
async def api_sources() -> dict[str, Any]:
    """Health of each ingest source.

    Exists because a cloud poller that quietly stops — expired API keys, a
    revoked token, an upstream outage — is indistinguishable from dead
    hardware at the station end. This says which leg last worked and what the
    last failure said.

    `wu_upload` mirrors that for the OUTBOUND leg (1.5 WU forwarding): per
    enabled mac, when the last accepted upload happened and what the last
    failure was (status/type only — never the key or URL, see wu_upload.py).
    """
    from . import wu_upload
    uploads: dict[str, Any] = {}
    for assoc in await db.list_wu_stations():
        if not assoc["upload_enabled"]:
            continue
        uploads[assoc["mac"]] = {
            "enabled": True,
            "station_id": assoc["station_id"],
            "configured": bool(assoc["station_id"] and assoc["upload_key"]),
            **wu_upload.stats(assoc["mac"]),
        }
    # 2.4 item 3: the rolling 24 hour record beside the live state, so a
    # gap in somebody's charts can be explained after the fact instead of
    # only while it is happening. Read per source and never written here.
    from . import source_history
    now_ms = int(time.time() * 1000)
    sources = source_status.snapshot()
    # 2.5 (a 2.4 review follow-up): how many stations each source feeds.
    # A poller whose credentials were wrong from its first tick never made
    # a device row, so no station could carry its health line and the app
    # showed nothing at all; with this count it can list the source itself.
    feeds: dict[str, int] = {}
    for d in await db.list_devices():
        name = source_status.DEVICE_SOURCES.get((d.get("info") or {}).get("source") or "")
        if name:
            feeds[name] = feeds.get(name, 0) + 1
    for row in sources:
        row["stations"] = feeds.get(row["name"], 0)
    for row in sources:
        if not row.get("configured") or row.get("label") is None:
            continue
        try:
            runs = await source_history.history(row["name"], now_ms)
        except Exception:
            log.exception("source health read failed for %s", row["name"])
            continue
        row["health_24h"] = {
            "runs": runs,
            **source_history.summarise(runs, now_ms),
        }
    return {"sources": sources, "wu_upload": uploads}


@app.get("/api/devices", dependencies=[Depends(require_token)])
async def get_devices(
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    devices = await db.list_devices()
    if _is_limited_read(authorization):
        devices = readings.strip_device_pii(devices)
    # 2.2: the health of the poller behind each device, so a quiet station
    # can say "AirGradient's service is not answering" instead of looking
    # like dead hardware. Process state, so it rides on here and not in
    # db.list_devices; None for devices nobody polls for. Credentials never
    # appear (source_status.redact), so guests get it too.
    for d in devices:
        d["source_health"] = source_status.health_for_device(
            (d.get("info") or {}).get("source"))
    # 2.4 item 3: the last 24 hours beside the live verdict, as one
    # character per hour plus a summary. Read ONCE per source rather than
    # once per device — several stations commonly share one poller, and
    # this is on the app's most-polled route.
    from . import source_history
    now_ms = int(time.time() * 1000)
    cache: dict[str, dict[str, Any]] = {}
    for d in devices:
        health = d.get("source_health")
        if not health or not health.get("configured"):
            continue
        name = health["name"]
        if name not in cache:
            try:
                runs = await source_history.history(name, now_ms)
                cache[name] = {"hours": source_history.buckets(runs, now_ms),
                               **source_history.summarise(runs, now_ms)}
            except Exception:
                log.exception("source health read failed for %s", name)
                cache[name] = {}
        if cache[name]:
            health["health_24h"] = cache[name]
    # 2.5 (C13): every station's own day, from when its readings arrived.
    # Pushed stations have no record above; polled ones have the poller's,
    # which stays green while one of its stations goes quiet (09-26), so
    # theirs carries the source's outages over the device verdict.
    watch: list[dict[str, Any]] | None = None
    for d in devices:
        if d.get("source_health") is None \
                and source_status.DEVICE_SOURCES.get((d.get("info") or {}).get("source") or ""):
            continue    # a polled source that has not declared this boot
        try:
            if watch is None:
                watch = await source_history.history(
                    source_history.SERVER_WATCH, now_ms)
            health = d.get("source_health")
            if health:
                runs = await source_history.history(health["name"], now_ms)
                d["arrival_24h"] = await _arrival_day(
                    d["mac"], watch, now_ms,
                    outages=[r for r in runs if r["verdict"] in (source_history.VENDOR,
                                                                  source_history.OURS)],
                    kind="polled")
            else:
                d["arrival_24h"] = await _arrival_day(d["mac"], watch, now_ms)
        except Exception:
            log.exception("arrival day failed for %s", d.get("mac"))
    return JSONResponse(devices)


# One minute per station: /api/devices is the app's most-polled route and
# a day on a five minute grid does not move faster than that.
_ARRIVAL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ARRIVAL_TTL_S = 60.0


async def _arrival_day(mac: str, watch: list[dict[str, Any]],
                       now_ms: int, outages: list[dict[str, Any]] | None = None,
                       kind: str = "push") -> dict[str, Any]:
    from . import source_history
    hit = _ARRIVAL_CACHE.get(mac)
    now = time.monotonic()
    if hit and now - hit[0] < _ARRIVAL_TTL_S:
        return hit[1]
    # One extra quiet window before the day, so its first slots know
    # whether the station was already silent.
    since = now_ms - source_history.WINDOW_MS - source_history.DEVICE_QUIET_MS
    token = db.cache_token()
    slots = await db.arrival_slots(mac, since, source_history.ARRIVAL_SLOT_MS)
    day = source_history.arrival_day(slots, watch, now_ms, outages=outages, kind=kind)
    if db.cache_token_current(token):
        _ARRIVAL_CACHE[mac] = (now, day)
    return day


# ───────────────────────── alert preferences (app-managed) ─────────────────────────
# The iOS app reads/writes these to control device-down email alerts. The
# SMTP transport itself stays a server secret (env); only PREFERENCES live
# here. DB prefs override env defaults; the monitor re-reads each tick.

class AlertPrefsIn(BaseModel):
    enabled: bool | None = None
    default_threshold_minutes: float | None = Field(default=None, ge=1, le=1440)
    repeat_hours: float | None = Field(default=None, ge=0, le=168)
    recipients: list[str] | None = None
    # App-managed SMTP transport. Password is write-only (never returned).
    # Send "" to clear a field back to the env default; omit to leave as-is.
    smtp_host: str | None = None
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_tls: bool | None = None
    smtp_ssl: bool | None = None
    # 'all' | 'device_down' — which alert kinds may email (push is unscoped).
    email_scope: str | None = None
    # Storm summary. Bounded rather than free: a quiet window under 5 minutes
    # would split one storm into several summaries. min_total's ge=0 is
    # DELIBERATE: 0 opts into a summary for any measurable rain at all
    # (desert stations count single tips); the default keeps the 0.05 floor
    # so nobody gets tip-spam without asking for it (R5-28).
    storm_summary: bool | None = None
    storm_quiet_minutes: float | None = Field(default=None, ge=5, le=360)
    storm_min_total_in: float | None = Field(default=None, ge=0, le=10)
    # 1.7 rain-start nowcast toggle (Open-Meteo minutely_15, opt-in).
    rain_start: bool | None = None
    # 1.7 storm-summary channels: 'push' | 'email' | 'both'; "" clears back
    # to legacy delivery (push always, email by email_scope).
    storm_channels: str | None = None
    # 2.4: the smart-alert master switch (lightning proximity and its
    # all clear, frost, heat, rapid pressure drop, first frost, battery
    # and sensor-quiet). Omit to leave it alone, which for a box that
    # never set it means the env SMART_ALERTS keeps deciding.
    smart_alerts: bool | None = None
    # 1.8 heat-day Live Activity: opt-in toggle + threshold (°F).
    heat_day: bool | None = None
    heat_day_threshold_f: float | None = Field(default=None, ge=70, le=130)
    # 1.8 quiet hours (minutes of local day, wrap-around allowed) and the
    # daily digest hour. -1 clears.
    quiet_start_min: int | None = Field(default=None, ge=-1, le=1439)
    quiet_end_min: int | None = Field(default=None, ge=-1, le=1439)
    digest_hour: int | None = Field(default=None, ge=-1, le=23)
    # 2.0: minute past the hour; -1 clears back to :00.
    digest_minute: int | None = Field(default=None, ge=-1, le=59)
    # 2.2 outlook report: hour/minute (-1 clears) and the source.
    outlook_hour: int | None = Field(default=None, ge=-1, le=23)
    outlook_minute: int | None = Field(default=None, ge=-1, le=59)
    outlook_source: str | None = Field(default=None, pattern="^(open-meteo|twc)$")
    # 2.6: the outlook's second time, -1 clears.
    outlook2_hour: int | None = Field(default=None, ge=-1, le=23)
    outlook2_minute: int | None = Field(default=None, ge=-1, le=59)
    # 2.2 sky notes.
    sky_notes: bool | None = None
    sky_good_only: bool | None = None
    # 2.8 the good-sunset heads-up and its threshold (percent).
    sunset_alert: bool | None = None
    sunset_threshold: int | None = Field(default=None, ge=1, le=100)
    # 2.3 NWS relay: the push switch and the warnings-only filter.
    nws_push: bool | None = None
    nws_warnings_only: bool | None = None
    # 2.4 item 1: the muted alert families. The MUTED set, not the
    # allowed one, so a family added in a later release arrives on. A
    # key nobody knows is dropped rather than stored (nws_families
    # .normalise_muted); the list is short and bounded by the catalogue.
    nws_families: list[str] | None = Field(default=None, max_length=32)
    # 2.4 item 11: the report emails' palette.
    report_theme: str | None = Field(
        default=None,
        pattern="^(" + "|".join(re.escape(t) for t in _email_card.THEMES) + ")$")
    # 2.3 storm watch on the lock screen: its own switch, but it needs
    # storm_summary on (the card rides the summary's tracker).
    storm_live_activity: bool | None = None
    # 2.3 item 5: the lightning, wind-ramp and freeze-night Live
    # Activities (default on) and their trigger thresholds, API-native
    # like heat_day_threshold_f: miles for the nearest strike that opens
    # the lightning card, mph for the gust that opens the wind card.
    lightning_live_activity: bool | None = None
    wind_live_activity: bool | None = None
    freeze_live_activity: bool | None = None
    lightning_live_mi: float | None = Field(default=None, ge=1, le=40)
    wind_live_mph: float | None = Field(default=None, ge=10, le=120)
    # 2.6: the lightning alert's own switch and distance in miles
    # (API-native). 0 = any distance, which stores NULL.
    lightning_alert: bool | None = None
    lightning_alert_mi: float | None = Field(default=None, ge=0, le=40)
    # 2.8: each scheduled report's channels, 'push' | 'email' | 'both';
    # "" clears back to the delivery it always had (the storm_channels rule).
    digest_channels: str | None = None
    outlook_channels: str | None = None
    sky_channels: str | None = None
    # 2.8: the smart kinds muted one at a time. The MUTED set (the
    # nws_families rule); an unknown key is dropped rather than stored.
    smart_muted: list[str] | None = Field(default=None, max_length=32)


class DeviceAlertIn(BaseModel):
    # monitor None = leave the device-down setting alone. (It used to default
    # True, but a 1.7 storm-only PUT must not silently re-enable monitoring;
    # every shipped client sends monitor explicitly, so nothing regresses.)
    monitor: bool | None = None
    threshold_minutes: float | None = Field(default=None, ge=1, le=1440)
    # 1.7 per-station storm-summary switch. None = leave unchanged.
    storm_summary: bool | None = None


async def _alerts_state() -> dict[str, Any]:
    """Full alert config + per-device status — the shape the iOS app renders."""
    from .alerts import effective_config, _device_threshold
    from .alerts import SMART_KINDS as _SMART_KINDS, SMART_LABELS as _SMART_LABELS
    cfg = await effective_config()
    prefs = await db.get_alert_prefs()
    dev_prefs = await db.get_device_alert_prefs()
    states = await db.get_alert_states()
    devices = await db.list_devices()
    dev_list = []
    for d in devices:
        mac = d["mac"]
        dp = dev_prefs.get(mac, {})
        thr = _device_threshold(mac, dev_prefs, cfg.default_threshold_min)
        dev_list.append({
            "mac": mac,
            "name": d.get("name") or mac,
            "monitor": thr is not None,
            "threshold_minutes": thr,                       # effective; None if unmonitored
            "threshold_override": dp.get("threshold_min"),  # raw per-device value or None
            "last_seen_ms": d.get("lastSeen"),
            "state": (states.get(mac) or {}).get("state"),  # 'ok'|'stale'|None
            # 1.7 per-station storm-summary switch, effective (never-set = on).
            "storm_summary": dp.get("storm_summary") is not False,
        })
    return {
        "transport_configured": cfg.transport_configured,
        "enabled": cfg.enabled,
        "enabled_override": prefs["enabled"],               # raw 0/1/None
        "default_threshold_minutes": cfg.default_threshold_min,
        "repeat_hours": cfg.repeat_hours,
        "recipients": cfg.recipients,
        "recipients_source": "app" if prefs["recipients"] else "env",
        # SMTP transport — everything EXCEPT the password (write-only).
        "smtp_host": cfg.smtp_host,
        "smtp_port": cfg.smtp_port,
        "smtp_username": cfg.smtp_username,
        "smtp_from": cfg.smtp_from,
        "smtp_tls": cfg.smtp_tls,
        "smtp_ssl": cfg.smtp_ssl,
        "smtp_password_set": bool(cfg.smtp_password),
        "smtp_source": "app" if prefs["smtp_host"] else ("env" if cfg.smtp_host else "none"),
        "email_scope": cfg.email_scope,
        # Storm summary — the effective values, plus whether they came from
        # the app or the server env, so the UI can say which is in charge.
        "storm_summary": cfg.storm_summary,
        "storm_quiet_minutes": cfg.storm_quiet_minutes,
        "storm_min_total_in": cfg.storm_min_total_in,
        "storm_source": "app" if prefs["storm_summary"] is not None else "env",
        # 1.7: 'push'|'email'|'both', or None = legacy (push always, email
        # by email_scope). A pre-1.7 backend omits the key entirely, which
        # is how the app knows to hide the picker.
        "storm_channels": prefs.get("storm_channels"),
        # Rain-start nowcast (1.7) — same effective-value + source shape.
        "rain_start": cfg.rain_start,
        "rain_start_source": "app" if prefs.get("rain_start") is not None else "env",
        # Heat-day Live Activity (1.8).
        "heat_day": cfg.heat_day,
        "heat_day_threshold_f": cfg.heat_day_threshold_f,
        "quiet_start_min": cfg.quiet_start_min,
        "quiet_end_min": cfg.quiet_end_min,
        "digest_hour": cfg.digest_hour,
        "digest_minute": cfg.digest_minute,
        "outlook_hour": cfg.outlook_hour,
        "outlook_minute": cfg.outlook_minute,
        "outlook2_hour": cfg.outlook2_hour,
        "outlook2_minute": cfg.outlook2_minute,
        # The app shows the second-time row only when this is true; an
        # absent and a null outlook2_hour decode the same in Swift.
        "outlook2_supported": True,
        # Effective, never null: the app shows the Outlook controls when a
        # server answers this field at all (CodeRabbit, PR #37).
        "outlook_source": cfg.outlook_source or "open-meteo",
        "sky_notes": cfg.sky_notes,
        "sky_good_only": cfg.sky_good_only,
        # 2.8: effective, never null, so the app shows the controls when a
        # server answers the fields at all.
        "sunset_alert": cfg.sunset_alert,
        "sunset_threshold": cfg.sunset_threshold,
        # 2.3: effective, never null, so the app shows the switch when a
        # server answers the field at all.
        "nws_push": cfg.nws_push,
        "nws_warnings_only": cfg.nws_warnings_only,
        # 2.4 item 1: what is muted, plus the catalogue itself — the apps
        # draw the list from the server rather than each keeping a copy
        # of the keys and their spelling, which is how a family ends up
        # mutable on the phone and not on the Mac.
        "nws_families": cfg.nws_muted_families,
        # Effective, never null, so the app shows the control whenever a
        # server answers the field at all.
        "report_theme": cfg.report_theme,
        "nws_family_catalogue": [
            {"key": k, "label": _nws_families.LABELS[k]}
            for k in _nws_families.FAMILIES],
        "storm_live_activity": cfg.storm_live_activity,
        # 2.3 item 5: effective, never null, same rule as above.
        "lightning_live_activity": cfg.lightning_live_activity,
        "wind_live_activity": cfg.wind_live_activity,
        "freeze_live_activity": cfg.freeze_live_activity,
        "lightning_live_mi": cfg.lightning_live_mi,
        "wind_live_mph": cfg.wind_live_mph,
        # 2.6: effective, never null, so an app can tell a server that
        # has these from one that does not. 0 = any distance.
        "lightning_alert": cfg.lightning_alert,
        "lightning_alert_mi": cfg.lightning_alert_mi or 0,
        # Smart-alert firing state, so a client with no push channel of its
        # own (the macOS app) can edge-detect these the way it now does
        # threshold rules. Rides on this response rather than a new endpoint
        # because the Mac already fetches it every minute.
        # 2.4: the EFFECTIVE value (row over env), because it is a
        # setting now rather than a read-only fact about the server.
        "smart_alerts_enabled": cfg.smart_alerts,
        # A muted kind's crossing is recorded silently (2.8), so it is left
        # out here too: the Mac edge-detects this list into banners.
        "smart_alerts": [
            {"mac": mac, "kind": kind, "triggered": bool(trig)}
            for (mac, kind), trig in sorted((await db.get_smart_alert_states()).items())
            if kind not in cfg.smart_muted
        ],
        # 2.8: the muted kinds and the catalogue the switches are drawn
        # from (the nws_family_catalogue rule).
        "smart_muted": cfg.smart_muted,
        "smart_kind_catalogue": [
            {"key": k, "label": _SMART_LABELS[k]} for k in _SMART_KINDS],
        # 2.8: each scheduled report's channels; null = the delivery it
        # always had. A pre-2.8 server omits the keys, which is how the
        # apps know to hide the pickers.
        "digest_channels": prefs.get("digest_channels"),
        "outlook_channels": prefs.get("outlook_channels"),
        "sky_channels": prefs.get("sky_channels"),
        "devices": dev_list,
    }


@app.get("/api/alerts", dependencies=[Depends(require_token)])
async def get_alerts(
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    state = await _alerts_state()
    if _is_limited_read(authorization):
        # Any non-operator read token gets the alerts UI state but not the
        # SMTP transport identifiers (host/username/from reveal the
        # maintainer's mail infrastructure; password was already write-only).
        for k in ("smtp_host", "smtp_username", "smtp_from"):
            if state.get(k):
                state[k] = "(hidden)"
        # Recipient addresses are the same data class as smtp_from (often
        # literally the same mailbox) — share-link guests don't get the
        # operator's personal emails (CODE_REVIEW_R5 R5-04 / R3-07).
        state["recipients"] = []
    return JSONResponse(state)


@app.get("/api/session", dependencies=[Depends(require_token)])
async def get_session(
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """What can THIS token do? (1.7) One startup probe instead of each app
    section discovering read-only-ness through its own 403 — a shared
    install can then hide whole settings pages (sharing, integrations,
    server management) rather than rendering doors onto near-empty rooms."""
    can_write = tokens_match(_extract_bearer(authorization),
                             settings.write_tokens)
    # Read-only installs can't see (or set) the forecast-source picker, so
    # they follow the server: a configured WU key means the owner set up
    # TWC, and guests should see the same forecast (Volney, 2026-08-23).
    src = "twc" if await integrations.effective_wu_key() else "open-meteo"
    # 2.1: the server names itself and says what THIS token is to it, so
    # an app holding several connections (2.2) can label each one.
    name = await effective_server_name()
    return JSONResponse({"can_write": can_write, "forecast_source": src,
                         "server_name": name["name"],
                         "role": "owner" if can_write else "guest",
                         # 2.2: stable identity + where this server runs, so
                         # the app can say "Hosted on Fly.io, iad" and key
                         # its per-server state by something a URL change
                         # does not break. Token-gated: an install id is
                         # a fingerprint and does not belong on /api/version.
                         "server_id": await ensure_server_id(),
                         "hosted": hosting_info(),
                         # 2.3: the IANA zone the rollups (daily/monthly
                         # rain, records, reports) are cut in, so the app
                         # can label a server's day as that server's day.
                         "timezone": settings.timezone,
                         # F07: the map directory this server publishes to
                         # (non-secret), so a read-token client browses
                         # the directory its server is actually on.
                         "map_directory_url": str(settings.map_directory_url).rstrip("/")})


class ServerNameIn(BaseModel):
    """Empty forgets the app value (env, then the public location, take
    over)."""
    name: str = Field(max_length=200)


@app.get("/api/config/server-name", dependencies=[Depends(require_token)])
async def get_server_name() -> JSONResponse:
    return JSONResponse(await effective_server_name())


@app.put("/api/config/server-name", dependencies=[Depends(require_write_token)])
async def put_server_name(body: ServerNameIn) -> JSONResponse:
    name = clean_server_name(body.name)
    if body.name.strip() and name is None:
        raise HTTPException(status_code=400, detail="name must be printable text")
    await db.set_kv("server_name", name)
    return JSONResponse(await effective_server_name())


def require_mcp_enabled() -> None:
    """MCP_ENABLED=0 removes the MCP and OAuth routers at import; these
    three owner routes are declared on the app itself, so they take the
    switch as a dependency and 404 like the rest (round-two review,
    SEC-F4). Read at request time, so a reloaded config is honoured."""
    if not settings.mcp_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


@app.get("/api/oauth/clients",
         dependencies=[Depends(require_mcp_enabled), Depends(require_write_token)])
async def list_oauth_clients() -> JSONResponse:
    """The apps that connected through OAuth (2.1): claude.ai, ChatGPT,
    whatever registered. Name, when it last read, how many logins it
    holds, and which role it got (owner or guest). Never the tokens."""
    from . import oauth
    return JSONResponse({"clients": await oauth.list_clients()})


@app.delete("/api/oauth/clients/{client_id}",
            dependencies=[Depends(require_mcp_enabled), Depends(require_write_token)])
async def revoke_oauth_client(client_id: str) -> JSONResponse:
    """Cut a connected app off: its registration, its codes, every access
    and refresh token it holds. The kill switch rotating API_TOKEN is not."""
    from . import oauth
    if not await oauth.revoke_client(client_id):
        raise HTTPException(status_code=404, detail="no such client")
    return JSONResponse({"ok": True})


@app.post("/api/oauth/clients/{client_id}/approve",
          dependencies=[Depends(require_mcp_enabled), Depends(require_write_token)])
async def approve_oauth_client(client_id: str) -> JSONResponse:
    """The owner's approval of a registered app (2.1 review, SEC-1). Until
    this, the app's consent page shows no token field and its malformed
    requests get an error page rather than a redirect. Typing a connect
    code on the consent page approves in the same step."""
    from . import oauth
    if not await oauth.approve_client(client_id):
        raise HTTPException(status_code=404, detail="no such client")
    return JSONResponse({"ok": True})


class ConnectCodeIn(BaseModel):
    """Optional: the pending client this code is for (2.2, SEC-G5)."""
    client_id: str | None = Field(default=None, max_length=128)


@app.post("/api/oauth/connect-code",
          dependencies=[Depends(require_mcp_enabled), Depends(require_write_token)])
async def mint_oauth_connect_code(body: ConnectCodeIn | None = None) -> JSONResponse:
    """A one-shot, ten-minute code the owner types on the consent page in
    place of the API token (SEC-1). Minting it is the proof: only the
    write token can. Never logged; the response is the only copy. With a
    client_id the code approves only that registration (SEC-G5)."""
    from . import oauth
    cid = (body.client_id or "").strip() if body else ""
    return JSONResponse(await oauth.mint_connect_code(cid or None),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/alerts/recent", dependencies=[Depends(require_token)])
async def get_recent_alerts(limit: int = 50) -> JSONResponse:
    """Alert history, newest first (1.7). The server-side answer to a swiped-
    away notification: every handled alert — device-down, threshold rule,
    smart, storm summary, rain-start — lands in alert_log at the delivery
    funnel, so this list is identical on iPhone, iPad, and Mac. Readable by
    any token: titles carry no more than the pushes themselves did."""
    limit = max(1, min(limit, 200))
    return JSONResponse({"alerts": await db.recent_alerts(limit)})


# ── 2.8: the crawlspace freeze watch (Doren). Owner-only both ways like the
# other alert settings; the config lives in server_kv (crawlspace_watch).

class CrawlspaceWatchIn(BaseModel):
    enabled: bool | None = None
    threshold_f: float | None = Field(default=None, ge=-40, le=50)
    hours: int | None = Field(default=None, ge=1, le=24)
    # "" clears the sensor.
    sensor_mac: str | None = Field(default=None, max_length=32)
    sensor_watch_f: float | None = Field(default=None, ge=-40, le=60)
    sensor_urgent_f: float | None = Field(default=None, ge=-40, le=60)


@app.get("/api/alerts/crawlspace", dependencies=[Depends(require_write_token)])
async def get_crawlspace_watch() -> JSONResponse:
    from dataclasses import asdict
    from . import crawlspace_watch as cw
    return JSONResponse(asdict(await cw.load_config()))


@app.put("/api/alerts/crawlspace", dependencies=[Depends(require_write_token)])
async def put_crawlspace_watch(body: CrawlspaceWatchIn) -> JSONResponse:
    """Partial update; omitted fields keep their value."""
    from dataclasses import asdict
    from . import crawlspace_watch as cw
    c = await cw.load_config()
    if body.enabled is not None:
        c.enabled = body.enabled
    if body.threshold_f is not None:
        c.threshold_f = float(body.threshold_f)
    if body.hours is not None:
        c.hours = int(body.hours)
    if body.sensor_watch_f is not None:
        c.sensor_watch_f = float(body.sensor_watch_f)
    if body.sensor_urgent_f is not None:
        c.sensor_urgent_f = float(body.sensor_urgent_f)
    if body.sensor_mac is not None:
        mac = body.sensor_mac.strip()
        if mac and not any(d["mac"] == format_mac(mac) for d in await db.list_devices()):
            raise HTTPException(status_code=404, detail=f"unknown device {mac}")
        c.sensor_mac = format_mac(mac) if mac else None
    if c.sensor_urgent_f > c.sensor_watch_f:
        raise HTTPException(status_code=400,
                            detail="the urgent level must be at or below the watch level")
    await cw.save_config(c)
    return JSONResponse(asdict(c))


# ── 2.9: seasonal heads-ups (Doren's Automower winter storage). A small
# list in server_kv (seasonal_headsup); owner-only both ways like the
# crawlspace watch. Temperatures are °F.

class HeadsUpIn(BaseModel):
    preset: str | None = Field(default=None, max_length=32)
    enabled: bool | None = None
    muted: bool | None = None
    email: bool | None = None
    title: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=1000)
    threshold_f: float | None = Field(default=None, ge=-40, le=120)
    days: int | None = Field(default=None, ge=1, le=15)
    notice_days: int | None = Field(default=None, ge=1, le=15)


def _apply_headsup(h, body: HeadsUpIn) -> None:
    """Partial update onto one heads-up; raises 400 on a pair of day
    counts the 16-day forecast cannot hold or on an empty title."""
    from . import seasonal_headsup as sh
    if body.preset is not None and body.preset.strip():
        h.preset = body.preset.strip()[:32]
    for key in ("enabled", "muted", "email"):
        v = getattr(body, key)
        if v is not None:
            setattr(h, key, v)
    if body.title is not None:
        title = sh.clean_text(body.title, sh.TITLE_MAX)
        if not title:
            raise HTTPException(status_code=400, detail="the title cannot be empty")
        h.title = title
    if body.message is not None:
        h.message = sh.clean_text(body.message, sh.MESSAGE_MAX) or ""
    if body.threshold_f is not None:
        h.threshold_f = float(body.threshold_f)
    if body.days is not None:
        h.days = int(body.days)
    if body.notice_days is not None:
        h.notice_days = int(body.notice_days)
    if h.days + h.notice_days > sh.FORECAST_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"the days in a row and the days of notice must add up to "
                   f"{sh.FORECAST_DAYS} or fewer (the forecast is "
                   f"{sh.FORECAST_DAYS} days long)")


# Add, edit and remove each read the whole list, change it and write it
# back across awaits; two at once would drop one's change after it had
# answered 200 (CodeRabbit, #164). The lock lives beside the store
# (seasonal_headsup.write_lock) because a config restore and the
# monitor's tick write the same two keys and take it too.
def _headsup_lock() -> asyncio.Lock:
    from . import seasonal_headsup as sh
    return sh.write_lock()


@app.get("/api/alerts/headsups", dependencies=[Depends(require_write_token)])
async def get_headsups() -> JSONResponse:
    from . import seasonal_headsup as sh
    return JSONResponse(await sh.listing())


@app.post("/api/alerts/headsups", dependencies=[Depends(require_write_token)])
async def post_headsup(body: HeadsUpIn) -> JSONResponse:
    """Adds a heads-up; omitted fields take the Automower defaults."""
    from . import seasonal_headsup as sh
    async with _headsup_lock():
        c = await sh.load_config()
        if len(c.items) >= sh.MAX_ITEMS:
            raise HTTPException(status_code=400,
                                detail=f"at most {sh.MAX_ITEMS} heads-ups")
        h = sh.HeadsUp(id=sh.new_id())
        while c.find(h.id) is not None:
            h.id = sh.new_id()
        _apply_headsup(h, body)
        c.items.append(h)
        await sh.save_config(c)
    return JSONResponse(sh.public_item(h, None))


@app.put("/api/alerts/headsups/{headsup_id}", dependencies=[Depends(require_write_token)])
async def put_headsup(headsup_id: str, body: HeadsUpIn) -> JSONResponse:
    """Partial update; omitted fields keep their value. Turning a heads-up
    back on re-arms it for this season."""
    from . import seasonal_headsup as sh
    async with _headsup_lock():
        c = await sh.load_config()
        h = c.find(headsup_id)
        if h is None:
            raise HTTPException(status_code=404, detail="no such heads-up")
        was_on = h.enabled
        _apply_headsup(h, body)
        await sh.save_config(c)
        st = await sh.load_state()
        if h.enabled and not was_on:
            row = st.get(h.id)
            rearmed = isinstance(row, dict) and row.pop("sentMs", None) is not None
            # The next tick reads the forecast for it rather than waiting
            # out the six hours since the last look, or the half hour a
            # failed fetch asked for (the retry is checked first).
            looked = st.pop("checkedMs", None) is not None
            retrying = st.pop("retryAtMs", None) is not None
            if rearmed or looked or retrying:
                await sh.save_state(st)
    return JSONResponse(sh.public_item(h, st.get(h.id)))


@app.delete("/api/alerts/headsups/{headsup_id}", dependencies=[Depends(require_write_token)])
async def delete_headsup(headsup_id: str) -> JSONResponse:
    from . import seasonal_headsup as sh
    async with _headsup_lock():
        c = await sh.load_config()
        h = c.find(headsup_id)
        if h is None:
            raise HTTPException(status_code=404, detail="no such heads-up")
        c.items.remove(h)
        await sh.save_config(c)
        st = await sh.load_state()
        if st.pop(headsup_id, None) is not None:
            await sh.save_state(st)
    return JSONResponse({"ok": True})


_TEST_HEADSUP_TS: float | None = None
_TEST_HEADSUP_MIN_INTERVAL_S = 60.0


@app.post("/api/alerts/headsups/{headsup_id}/test",
          dependencies=[Depends(require_write_token)])
async def test_headsup(headsup_id: str) -> JSONResponse:
    """Sends this heads-up now, as it would read, through its channels.
    One a minute (429), marked before the attempt like the other tests."""
    from . import alerts as _alerts
    from . import seasonal_headsup as sh
    global _TEST_HEADSUP_TS
    c = await sh.load_config()
    h = c.find(headsup_id)
    if h is None:
        raise HTTPException(status_code=404, detail="no such heads-up")
    now = time.monotonic()
    if (_TEST_HEADSUP_TS is not None
            and now - _TEST_HEADSUP_TS < _TEST_HEADSUP_MIN_INTERVAL_S):
        raise HTTPException(status_code=429,
                            detail="a test was just sent; wait a minute "
                                   "before sending another")
    _TEST_HEADSUP_TS = now
    cfg = await _alerts.effective_config()
    outcome: dict[str, Any] = {}
    sent = await sh.send_test(h, cfg, int(time.time() * 1000), _alerts._deliver,
                              outcome=outcome)
    if not sent:
        raise HTTPException(status_code=502, detail="the test could not be sent")
    st = await sh.load_state()
    return JSONResponse({"ok": True, "delivered": bool(outcome.get("delivered")),
                         "item": sh.public_item(h, st.get(h.id))})


@app.put("/api/alerts", dependencies=[Depends(require_write_token)])
async def put_alerts(body: AlertPrefsIn) -> JSONResponse:
    fields: dict[str, Any] = {}
    if body.enabled is not None:
        fields["enabled"] = 1 if body.enabled else 0
    if body.storm_summary is not None:
        fields["storm_summary"] = 1 if body.storm_summary else 0
    if body.rain_start is not None:
        fields["rain_start"] = 1 if body.rain_start else 0
    if body.heat_day is not None:
        fields["heat_day"] = 1 if body.heat_day else 0
    if body.heat_day_threshold_f is not None:
        fields["heat_day_threshold_f"] = body.heat_day_threshold_f
    if body.sunset_threshold is not None:
        fields["sunset_threshold"] = body.sunset_threshold
    # Quiet hours are a PAIR: in_quiet_hours engages only when both ends
    # are set, so a one-sided write got a 200 and a feature that never
    # fires (R7 finding 5). Require both in one request (either real
    # values or the -1 clear).
    if (body.quiet_start_min is None) != (body.quiet_end_min is None):
        raise HTTPException(
            status_code=400,
            detail="quiet_start_min and quiet_end_min must be set together "
                   "(use -1 for both to clear)")
    for f in ("quiet_start_min", "quiet_end_min", "digest_hour",
              "digest_minute", "outlook_hour", "outlook_minute",
              "outlook2_hour", "outlook2_minute"):
        v = getattr(body, f)
        if v is not None:
            fields[f] = None if v < 0 else v
    # Turning the outlook off turns its second time off too (R26-03, the
    # 2.6 detailed review): a pre-2.6 app sends only outlook_hour=-1 and
    # would otherwise leave a hidden second schedule running.
    if body.outlook_hour is not None and body.outlook_hour < 0:
        fields["outlook2_hour"] = None
        fields["outlook2_minute"] = None
    if body.outlook_source is not None:
        fields["outlook_source"] = body.outlook_source
    if body.report_theme is not None:
        fields["report_theme"] = body.report_theme
    if body.nws_families is not None:
        # Cleaned, then stored as JSON. An empty list is a real value
        # (nothing muted) and clears the column's contents rather than
        # the column.
        fields["nws_families"] = json.dumps(
            _nws_families.normalise_muted(body.nws_families))
    for f in ("sky_notes", "sky_good_only", "nws_push", "nws_warnings_only",
              "storm_live_activity", "lightning_live_activity",
              "wind_live_activity", "freeze_live_activity",
              "smart_alerts", "lightning_alert", "sunset_alert"):
        v = getattr(body, f)
        if v is not None:
            fields[f] = 1 if v else 0
    for f in ("lightning_live_mi", "wind_live_mph"):
        v = getattr(body, f)
        if v is not None:
            fields[f] = v
    if body.lightning_alert_mi is not None:
        if 0 < body.lightning_alert_mi < 1:
            raise HTTPException(status_code=400,
                                detail="lightning_alert_mi is 0 (any distance) or 1 to 40")
        fields["lightning_alert_mi"] = body.lightning_alert_mi or None
    if body.storm_quiet_minutes is not None:
        fields["storm_quiet_minutes"] = body.storm_quiet_minutes
    if body.storm_min_total_in is not None:
        fields["storm_min_total_in"] = body.storm_min_total_in
    if body.default_threshold_minutes is not None:
        fields["default_threshold_min"] = body.default_threshold_minutes
    if body.repeat_hours is not None:
        fields["repeat_hours"] = body.repeat_hours
    if body.email_scope is not None:
        if body.email_scope not in ("all", "device_down"):
            raise HTTPException(status_code=400,
                                detail="email_scope must be 'all' or 'device_down'")
        fields["email_scope"] = body.email_scope
    for f in ("digest_channels", "outlook_channels", "sky_channels"):
        v = getattr(body, f)
        if v is None:
            continue
        if v == "":
            fields[f] = None
        elif v not in ("push", "email", "both"):
            raise HTTPException(status_code=400,
                                detail=f"{f} must be 'push', 'email' or 'both'")
        else:
            fields[f] = v
    if body.smart_muted is not None:
        from .alerts import normalise_smart_muted
        fields["smart_muted"] = json.dumps(normalise_smart_muted(body.smart_muted))
    if body.storm_channels is not None:
        # "" clears back to legacy delivery (push always, email by scope).
        if body.storm_channels == "":
            fields["storm_channels"] = None
        elif body.storm_channels not in ("push", "email", "both"):
            raise HTTPException(
                status_code=400,
                detail="storm_channels must be 'push', 'email' or 'both'")
        else:
            fields["storm_channels"] = body.storm_channels
    if body.recipients is not None:
        clean = [r.strip() for r in body.recipients if r.strip()]
        for r in clean:
            # One address, no whitespace/control chars, and NO comma: the
            # stored form is comma-joined and re-split on ",", so a recipient
            # containing one would silently become two; a control char (\n)
            # would corrupt every alert send's headers.
            if not re.fullmatch(r"[^@\s,]+@[^@\s,]+", r) or has_ctl(r):
                raise HTTPException(status_code=400, detail=f"invalid recipient: {r!r}")
        # Empty list clears the override → falls back to env recipients.
        fields["recipients"] = ",".join(clean) if clean else None
    # SMTP transport (DB over env). Empty string clears → env fallback.
    # Control characters are rejected on every header-bound value — a \n in
    # smtp_from breaks EmailMessage for every subsequent alert.
    for attr in ("smtp_host", "smtp_username", "smtp_from"):
        val = getattr(body, attr)
        if val is not None:
            if has_ctl(val):
                raise HTTPException(status_code=400,
                                    detail=f"{attr} must not contain control characters")
            fields[attr] = val.strip() or None
    if body.smtp_port is not None:     fields["smtp_port"] = body.smtp_port
    if body.smtp_password is not None: fields["smtp_password"] = body.smtp_password or None
    if body.smtp_tls is not None:      fields["smtp_tls"] = 1 if body.smtp_tls else 0
    if body.smtp_ssl is not None:      fields["smtp_ssl"] = 1 if body.smtp_ssl else 0
    await db.set_alert_prefs(**fields)
    return JSONResponse(await _alerts_state())


@app.put("/api/devices/{mac}/alert", dependencies=[Depends(require_shared_write)])
async def put_device_alert(mac: str, body: DeviceAlertIn) -> JSONResponse:
    if body.monitor is not None:
        await db.upsert_device_alert_pref(format_mac(mac), body.monitor,
                                          body.threshold_minutes)
    elif body.threshold_minutes is not None:
        # R6: a threshold sent WITHOUT monitor used to 200 with no effect.
        # Preserve the device's current monitor state (absent row = the
        # monitored-by-default the alert monitor assumes).
        prefs = await db.get_device_alert_prefs()
        current = prefs.get(format_mac(mac)) or {}
        await db.upsert_device_alert_pref(
            format_mac(mac), bool(current.get("monitor", True)),
            body.threshold_minutes)
    if body.storm_summary is not None:
        await db.set_device_storm_summary(format_mac(mac), body.storm_summary)
    return JSONResponse(await _alerts_state())


class DeviceLocationIn(BaseModel):
    lat: float
    lon: float
    label: str | None = None


@app.put("/api/devices/{mac}/location", dependencies=[Depends(require_shared_write)])
async def put_device_location(mac: str, body: DeviceLocationIn) -> JSONResponse:
    """Set a device's location (iOS per-device Location setting). Overrides the
    ingest-time default; the top-ordered device drives the forecast + sun dial."""
    if not (-90.0 <= body.lat <= 90.0) or not (-180.0 <= body.lon <= 180.0):
        raise HTTPException(status_code=400, detail="lat/lon out of range")
    norm = format_mac(mac)
    await db.set_device_location(norm, body.lat, body.lon, body.label,
                                 int(time.time() * 1000))
    await _logbook_changed()            # 2.7: a move is logged
    return JSONResponse({"ok": True, "mac": norm, "lat": body.lat,
                         "lon": body.lon, "label": body.label})


class DeviceNameIn(BaseModel):
    # None or "" clears the override back to the name the station posts.
    # Bounded here as well as in db.clean_display_name so a 10 MB body is
    # refused by validation before the handler ever trims it.
    name: str | None = Field(default=None, max_length=1024)


@app.put("/api/devices/{mac}/name", dependencies=[Depends(require_shared_write)])
async def put_device_name(mac: str, body: DeviceNameIn) -> JSONResponse:
    """Rename a station (2.0). The source keeps posting its own name (an
    Ecowitt gateway only knows its model); this stores the operator's
    override, which every surface then shows through
    db.effective_device_name. Send "" or null to go back to the station's
    own name. Write-share tier, like the location editor: a guest with a
    write link may tidy the station list. 404 until the station has posted
    once — the override lives on the device row."""
    norm = format_mac(mac)
    try:
        clean = db.clean_display_name(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not await db.set_device_display_name(norm, clean):
        raise HTTPException(status_code=404, detail="device not found")
    dev = next((d for d in await db.list_devices() if d["mac"] == norm), {})
    return JSONResponse({"ok": True, "mac": norm,
                         "name": dev.get("name") or norm,
                         "display_name": dev.get("display_name"),
                         "source_name": dev.get("source_name")})


class WUStationIn(BaseModel):
    # All fields optional = "leave unchanged", so the app can flip the upload
    # toggle without re-sending the station ID (and 1.4 clients that only
    # ever send wu_station_id keep their exact semantics). Empty string
    # clears. WU IDs are short uppercase alphanumerics (KAZCHAND802);
    # bound + shape-check so junk can't land.
    wu_station_id: str | None = Field(default=None, max_length=32,
                                      pattern=r"^[A-Za-z0-9]*$")
    # WU *station* key for live upload — write-only, like /api/config/wu-key:
    # "" clears, and no endpoint ever returns it (GET reports upload_key_set).
    upload_key: str | None = Field(default=None, max_length=64,
                                   pattern=r"^[A-Za-z0-9]*$")
    # Turn live forwarding on/off (app/wu_upload.py).
    upload_enabled: bool | None = None


def _wu_station_view(norm: str, row: dict[str, Any] | None) -> dict[str, Any]:
    """API shape for a WU association: the key itself NEVER leaves the
    server — only whether one is set."""
    from . import wu_upload
    stats = wu_upload.stats(norm)
    return {"mac": norm,
            "wu_station_id": row["station_id"] if row else None,
            "upload_enabled": bool(row and row["upload_enabled"]),
            "upload_key_set": bool(row and row["upload_key"]),
            # The forwarding page shows "sent 3 minutes ago" like the
            # networks list does (Doren, 2026-09-06); status only, never
            # the key.
            "upload_last_ok_ms": stats.get("last_ok_ms"),
            "upload_last_error": stats.get("last_error")}


@app.get("/api/devices/{mac}/wu-station", dependencies=[Depends(require_token)])
async def get_wu_station(mac: str) -> JSONResponse:
    norm = format_mac(mac)
    return JSONResponse(_wu_station_view(norm, await db.get_wu_station(norm)))


@app.put("/api/devices/{mac}/wu-station", dependencies=[Depends(require_shared_write)])
async def put_wu_station(mac: str, body: WUStationIn,
                         authorization: Annotated[str | None,
                                                  Header()] = None) -> JSONResponse:
    """Associate a Weather Underground station ID with a device — the WU
    importer's target mapping and (1.5) the live-upload config. Omitted
    fields are left unchanged; "" clears. Clearing the station ID drops the
    upload key + toggle with it (see db.set_wu_station).

    TIER SPLIT (R12 W1): the route is on the write-share tier for the
    station-ID mapping only. upload_key / upload_enabled are CREDENTIALS —
    a zww_ holder who could set them would redirect the owner's live feed
    to their own WU station, and the redirect would survive revoking the
    share (revocation drops the token, not wu_station_map). Owner only."""
    is_owner = tokens_match(_extract_bearer(authorization),
                            settings.write_tokens)
    if ((body.upload_key is not None or body.upload_enabled is not None)
            and not is_owner):
        raise HTTPException(
            status_code=403,
            detail="the WU upload key and forwarding toggle are owner-only "
                   "— a write share can only set the station-ID mapping")
    norm = format_mac(mac)
    # Known devices only (same check as start_wu_import): a typo'd MAC would
    # otherwise create a wu_station_map row for a nonexistent device that
    # silently attaches to whatever registers under that MAC later.
    if not any(d["mac"] == norm for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail=f"unknown device {norm}")
    # R13 X1: clearing the station ID cascades to deleting the whole row —
    # upload key included (set_wu_station's documented semantics). That's
    # fine for a pure mapping, but when the owner has configured the
    # upload credential, a shared writer's clear would DESTROY it (the key
    # is write-only, so only the owner can re-enter it). Refuse; the
    # mapping stays shared-writable whenever no credential is at stake.
    if not is_owner and body.wu_station_id is not None \
            and not body.wu_station_id.strip():
        prior = await db.get_wu_station(norm)
        if prior and (prior["upload_key"] or prior["upload_enabled"]):
            raise HTTPException(
                status_code=403,
                detail="clearing this station mapping would delete the "
                       "owner's WU upload credential — ask the owner to "
                       "clear it")
    kwargs: dict[str, Any] = {}
    if body.wu_station_id is not None:
        kwargs["station_id"] = body.wu_station_id.strip().upper() or None
    if body.upload_key is not None:
        kwargs["upload_key"] = body.upload_key.strip() or None
    if body.upload_enabled is not None:
        kwargs["upload_enabled"] = body.upload_enabled
    # Upload config without a station to upload to would be silently dropped
    # by the row-deletion semantics — refuse it loudly instead.
    existing = await db.get_wu_station(norm)
    effective_sid = kwargs.get("station_id",
                               existing["station_id"] if existing else None)
    if effective_sid is None and (kwargs.get("upload_key")
                                  or kwargs.get("upload_enabled")):
        raise HTTPException(status_code=400,
                            detail="set a wu_station_id before configuring "
                                   "the WU upload key or enabling forwarding")
    if kwargs:
        await db.set_wu_station(norm, now_ms=int(time.time() * 1000), **kwargs)
    row = await db.get_wu_station(norm)
    return JSONResponse({"ok": True, **_wu_station_view(norm, row)})


class WUKeyIn(BaseModel):
    # Write-only, like the SMTP password: never returned by any endpoint.
    # "" clears back to the WU_API_KEY env fallback.
    api_key: str = Field(max_length=128, pattern=r"^[A-Za-z0-9]*$")


@app.get("/api/config/wu-key", dependencies=[Depends(require_token)])
async def get_wu_key_status() -> JSONResponse:
    stored = await db.get_kv("wu_api_key")
    return JSONResponse({
        "configured": bool(stored or settings.wu_api_key),
        "source": "app" if stored else ("env" if settings.wu_api_key else "none"),
    })


@app.put("/api/config/wu-key", dependencies=[Depends(require_write_token)])
async def put_wu_key(body: WUKeyIn) -> JSONResponse:
    """Store the Weather Underground API key server-side (powers the TWC
    forecast source; the app's Import History screen syncs it here)."""
    key = body.api_key.strip() or None
    if key is not None and len(key) < 8:
        raise HTTPException(status_code=400, detail="api_key too short")
    await db.set_kv("wu_api_key", key)
    stored = await db.get_kv("wu_api_key")
    return JSONResponse({
        "ok": True,
        "configured": bool(stored or settings.wu_api_key),
        "source": "app" if stored else ("env" if settings.wu_api_key else "none"),
    })


@app.get("/api/insights", dependencies=[Depends(require_token)])
async def get_insights(mac: str = Query(...)) -> JSONResponse:
    """Station statistics over the rollup tables (heat ledger, rain seasons,
    normals/anomalies, diurnal grid, calendar). Opt-in: INSIGHTS=1."""
    from . import insights
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    norm = format_mac(mac)
    payload = await insights.assemble(norm)
    if payload["day_count"] == 0:
        # Distinguish "no data" from "flag enabled after data existed".
        payload["hint"] = ("no rollups yet — if this station has history, "
                           "POST /api/insights/rebuild once")
    return JSONResponse(payload)


@app.get("/api/insights/daily", dependencies=[Depends(require_token)])
async def get_insights_daily(mac: str = Query(...),
                             days: int = Query(60, ge=7, le=366)) -> JSONResponse:
    """Per-day temperature series for one station (rollups only) — the
    sensor-drift card fetches this once per visible station and diffs the
    daily means client-side. Opt-in with the rest of Insights."""
    from . import insights
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    return JSONResponse(await insights.daily_series(format_mac(mac), days))


@app.get("/api/devices/{mac}/daily-series",
         dependencies=[Depends(require_token)])
async def get_daily_series(
    mac: str,
    days: int = Query(366, ge=7, le=3700),
    end_day: str | None = Query(None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
) -> JSONResponse:
    """Year-span chart data (1.9): one row per LOCAL DAY from the rollups
    — min/max/mean temp, rain, peak gust — so a year (or a decade) of
    chart never touches raw rows. /history keeps its 745-hour cap for
    raw detail; this is the coarser series above it. Days beyond the
    station's history simply aren't in the result. Opt-in with Insights
    (the rollups ARE the data source)."""
    from . import climate
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    from datetime import date as _date, timedelta as _td
    norm = format_mac(mac)
    try:
        # Default end = today in the STATION timezone (the clock that
        # names rollup days) — a UTC host is a day ahead of Phoenix for
        # part of every evening (CodeRabbit, PR #33).
        end = _date.fromisoformat(end_day) if end_day else climate.local_today()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"bad end_day: {e}")
    first = end - _td(days=days - 1)
    rows = await climate._rollup_rows(norm, first.isoformat(), end.isoformat())
    series = []
    for r in rows:
        d = climate._day_stats(r)
        series.append([d["day"], d["tmin"], d["tmax"],
                       round(d["mean"], 1) if d["mean"] is not None else None,
                       # Three places, as /current's rain buckets: a
                       # counter day is a sum of rises and carries float
                       # dust (0.11999999999999744, 2.7 RC smoke test).
                       round(d["rain"], 3) if d["rain"] is not None else None,
                       d["gust"]])
    return JSONResponse({"mac": norm, "days": days,
                         "end_day": end.isoformat(),
                         # [day, tmin, tmax, mean, rain_in, gust_mph]
                         "series": series})


@app.get("/api/devices/{mac}/climate", dependencies=[Depends(require_token)])
async def get_climate(mac: str,
                      year: int = Query(..., ge=1970, le=2100)) -> JSONResponse:
    """Climate summary (1.9, WeeWX parity): twelve month rows (mean/
    extremes with dates, rain, HDD/CDD/GDD) + annual totals + the running
    water year — all from rollups. Degree days use the NOAA (max+min)/2
    convention, base 65; GDD base 50 cap 86 (computed now, surfaced by
    the agriculture pack later)."""
    from . import climate
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    return JSONResponse(await climate.year_summary(format_mac(mac), year))


@app.get("/api/devices/{mac}/forecast-correction",
         dependencies=[Depends(require_token)])
async def get_forecast_correction(
    mac: str,
    provider: str = Query("open-meteo", pattern="^[a-z0-9-]{1,32}$"),
) -> JSONResponse:
    """What this yard has done to the forecast (2.5, C1): per lead, the
    offset to add to the forecast high and low, learned from the last
    CORRECTION_DAYS of the scorecard. Shown beside the forecast in the
    apps, never in place of it. Empty when there is not enough to learn
    from (a new server, Insights off)."""
    from . import forecast_snapshots, neighbors
    m = format_mac(mac)
    body: dict[str, Any] = {"provider": provider,
                            "window_days": forecast_skill.CORRECTION_DAYS,
                            "leads": [], "supported": True, "reason": None,
                            "coords_station": None}
    if not settings.insights:
        body.update(supported=False, reason="Needs Insights on this server.")
        return JSONResponse(body)
    # Only an archived provider can be corrected (R25-A07): say so rather
    # than answering an empty list the apps cannot explain.
    if provider not in forecast_snapshots.ARCHIVED_PROVIDERS:
        body.update(supported=False,
                    reason="The yard correction is learned from archived forecasts "
                           "(Open-Meteo, and TWC when a Weather Underground key is "
                           "set); this forecast source is not archived.")
        return JSONResponse(body)
    # TWC is archived only while a key exists (2.6): without one the strip
    # has been falling back to Open-Meteo anyway, and a reader asking for
    # TWC deserves the reason, not a list that never fills.
    if provider == "twc" and not await forecast_snapshots.twc_key():
        body.update(supported=False,
                    reason="This server has no Weather Underground key, so TWC "
                           "forecasts are not archived and no TWC correction can "
                           "be learned.")
        return JSONResponse(body)
    # The archive holds ONE sky, at the server's forecast station (R25-A06):
    # a station far from it would be corrected with another place's errors.
    devices = await db.list_devices()
    sky = forecast_snapshots.coords_device(devices)
    if sky is not None:
        body["coords_station"] = sky.get("name") or sky.get("mac")
        here = await _device_coords(m)
        there = await _device_coords(sky["mac"])
        if sky["mac"] != m and (here is None or there is None or
                                neighbors.distance_km(*here, *there) > neighbors.MAX_DISTANCE_KM):
            body["reason"] = (f"The correction is learned at {body['coords_station']}, "
                              "and this station is too far from it to share it.")
            return JSONResponse(body)
    card = await forecast_skill.scorecard(m, provider=provider,
                                          days=forecast_skill.CORRECTION_DAYS)
    body["leads"] = forecast_skill.corrections_from(card) if card.get("available") else []
    return JSONResponse(body)


@app.get("/api/devices/{mac}/forecast-accuracy",
         dependencies=[Depends(require_token)])
async def get_forecast_accuracy(
    mac: str,
    days: int = Query(forecast_skill.DEFAULT_DAYS, ge=7,
                      le=forecast_skill.MAX_DAYS),
    provider: str | None = Query(None, pattern="^[a-z0-9-]{1,32}$"),
) -> JSONResponse:
    """How wrong the forecast tends to be for THIS backyard (2.3).

    `forecast_snapshots` has archived every forecast AS ISSUED since 1.8,
    with its lead time; this scores those calls against the station's own
    daily rollups at lead 1 through 6. Bias is signed forecast minus
    measured in °F, so positive means the model ran warm. `available`
    false means the archive has nothing to grade yet, which on a fresh
    server is simply the truth — verification cannot be done
    retroactively, which is why the collector shipped first.

    2.7 adds `sources`: every archived forecast source graded by the same
    rules, which one this reader uses, and the best of them for this yard
    (docs/2.7/FORECAST_SOURCES.md). Additive: every field above it is the
    `provider` scorecard exactly as before, Open-Meteo when not asked.
    `selected` is the `provider` the app passed, else the server's own
    choice, the /api/session rule (TWC when a WU key is set).
    """
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    selected = provider or ("twc" if await integrations.effective_wu_key() else "open-meteo")
    return JSONResponse(await forecast_skill.accuracy(
        format_mac(mac), provider=provider or "open-meteo", days=days,
        selected=selected))


@app.get("/api/devices/{mac}/storms", dependencies=[Depends(require_token)])
async def get_storms(mac: str,
                     limit: int = Query(10, ge=1, le=50)) -> JSONResponse:
    """Recent closed storm episodes (1.9) — the structured stats behind
    each delivered storm summary, newest first, for the Storm Report
    share card. Only storms recorded since 1.9 appear; older summaries
    live in the alert history as text."""
    return JSONResponse({"storms": await db.list_storms(format_mac(mac),
                                                        limit)})


@app.get("/api/devices/{mac}/lightning/strikes",
         dependencies=[Depends(require_token)])
async def get_lightning_strikes(
    mac: str,
    hours: int = Query(3, ge=1, le=24),
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """The strikes behind the lightning rings (2.6): each distinct strike
    in the window with its distance, newest first, and the point to centre
    the rings on. The detector knows distance, never direction, so there
    is no bearing to send. The owner gets the station's own position; a
    guest or reviewer gets only the point the station map publishes, or
    null (rings with no basemap), the same rule as the public page."""
    from . import lightning_map as _lm, map_beacon as _mb
    mac = format_mac(mac)
    devices = await db.list_devices()
    # format_mac on BOTH sides: it uppercases a MAC and leaves any other
    # device key alone, so a custom id ("Yard-1") matches itself. An
    # .upper() on the stored key alone never did (CodeRabbit, PR #152).
    station = next((d for d in devices
                    if format_mac(str(d.get("mac") or "")) == mac), None)
    if station is None:
        raise HTTPException(status_code=404, detail="no such device")
    mac = station["mac"]          # the row's own key, for the queries below
    now_ms = int(time.time() * 1000)
    window_ms = hours * 3_600_000
    rows = await db.recent_strikes(mac, now_ms - window_ms, limit=_lm.QUERY_CAP)
    # The drawing gets at most MAX_DRAWN reports, thinned evenly, and says
    # so (F26-04). The trend reads only the last hour, from its own query,
    # so neither the drawing nor the query cap can change it (addendum
    # review's note on "every report").
    every = _lm.strikes_in_window(rows, now_ms, window_ms)
    strikes = _lm.thin(every)
    hour = await db.recent_strikes(mac, now_ms - _lm.TREND_WINDOW_MS, limit=_lm.QUERY_CAP)
    trend = _lm.trend(_lm.strikes_in_window(hour, now_ms, _lm.TREND_WINDOW_MS))
    obs = await db.latest_observation(mac) or {}
    if _is_limited_read(authorization):
        center = _mb.published_point(await _mb.get_config(), station, devices)
    else:
        from .share_targets import _coords
        center = _coords(station)
    return JSONResponse({
        "strikes": strikes,
        "band_mi": _lm.BAND_MI,
        "reference_rings_mi": list(_lm.REFERENCE_RINGS_MI),
        "center": ({"lat": center[0], "lon": center[1]} if center else None),
        "window_hours": hours,
        "trend": trend,
        # 2.6 follow-up (F26-04): `strikes` are sampled LAST-strike distance
        # reports, at most one per reading, so their number is not a strike
        # count. The detector's own trailing counts are, and the server's
        # clock lets the app age the reports itself between fetches.
        "now_ms": now_ms,
        "count_1h": _lm._count(obs.get("lightning_last_1hr")),
        "count_3h": _lm._count(obs.get("lightning_last_3hr")),
        # When the station reported those counts: a station gone quiet
        # still has counts from its last reading, and they are that old.
        "counts_ms": (int(obs["dateutc"]) if isinstance(obs.get("dateutc"), (int, float))
                      and not isinstance(obs.get("dateutc"), bool) else None),
        "truncated": len(strikes) < len(every) or len(rows) >= _lm.QUERY_CAP,
    })


@app.get("/api/nowcast", dependencies=[Depends(require_token)])
async def get_nowcast() -> JSONResponse:
    """The rain the nowcast expects, if any (2.5, C12): the dashboard's
    "next few hours" line reads it beside the station's own trend. `rain`
    is null when nothing is expected or the nowcast is off."""
    from . import alerts as _alerts, nowcast
    cfg = await _alerts.effective_config()
    return JSONResponse({"rain": await nowcast.upcoming(
        int(time.time() * 1000), enabled=bool(getattr(cfg, "rain_start", False)))})


# ── The watering call (2.5, C6) ─────────────────────────────────────────

@app.get("/api/devices/{mac}/watering", dependencies=[Depends(require_token)])
async def get_watering(mac: str) -> JSONResponse:
    """Seven days of rain against estimated evapotranspiration, and the
    verdict: water, light, or skip (app/watering.py)."""
    from datetime import datetime as _dt
    from . import watering
    tz = settings.tz
    m = format_mac(mac)
    coords = await _device_coords(m)
    return JSONResponse(await watering.for_station(
        m, _dt.now(tz).date(), coords[0] if coords else None))


# ── Water balance (2.7, docs/2.7/WATER_BALANCE.md) ──────────────────────
# Daily ET (stored, app/daily_et.py) against the day's rain over a window
# of complete local days, with weeks, months, totals and a running
# balance. The Watering card reads the same stored ET.

async def _water_balance_body(mac: str, start: date | None,
                              end: date | None) -> dict[str, Any]:
    from . import daily_et
    m = format_mac(mac)
    if not any(d.get("mac") == m for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail="no such device")
    try:
        first, last = daily_et.window(start, end)
    except daily_et.WindowError as e:
        raise HTTPException(status_code=422, detail=str(e))
    coords = await _device_coords(m)
    return await daily_et.water_balance(m, first, last,
                                        coords[0] if coords else None)


@app.get("/api/devices/{mac}/water-balance",
         dependencies=[Depends(require_token)])
async def get_water_balance(mac: str, start: date | None = None,
                            end: date | None = None) -> JSONResponse:
    return JSONResponse(await _water_balance_body(mac, start, end))


@app.get("/api/devices/{mac}/water-balance.csv",
         dependencies=[Depends(require_token)])
async def get_water_balance_csv(mac: str, start: date | None = None,
                                end: date | None = None) -> Response:
    from . import daily_et
    body = await _water_balance_body(mac, start, end)
    # Quoted Content-Disposition: strip anything that could escape the
    # quotes, as export.csv does (CodeRabbit, PR #32).
    compact = re.sub(r"[^A-Za-z0-9_-]", "", body["mac"].replace(":", ""))[:32]
    fname = f"water-balance-{compact}-{body['start']}-{body['end']}.csv"
    return Response(daily_et.csv_text(body), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="{fname}"'})


# ── Archive coverage (2.5, C10) ─────────────────────────────────────────
# "Which years do I have?" After a WU import (or a CSV / WeeWX one) the
# only way to know what the archive holds was to scroll the charts. Per
# year: days with data, days per month, and how many came from each
# importer, from the daily rollups (one row per station per local day) and
# the import ledger. No scan of the raw observations.

@app.get("/api/devices/{mac}/coverage", dependencies=[Depends(require_token)])
async def get_coverage(mac: str) -> JSONResponse:
    import calendar
    days, imported = await db.coverage_days(format_mac(mac))
    by_year: dict[int, dict[str, Any]] = {}

    def year(y: int) -> dict[str, Any]:
        if y not in by_year:
            by_year[y] = {"year": y, "days": 0,
                          "days_in_year": 366 if calendar.isleap(y) else 365,
                          "months": [0] * 12, "imported": {}}
        return by_year[y]

    for d in days:
        try:
            y, m = int(d[:4]), int(d[5:7])
        except (ValueError, IndexError):
            continue
        row = year(y)
        row["days"] += 1
        row["months"][m - 1] += 1
    for src, ds in imported.items():
        for d in ds:
            try:
                y = int(d[:4])
            except ValueError:
                continue
            row = year(y)
            row["imported"][src] = row["imported"].get(src, 0) + 1
    years = [by_year[y] for y in sorted(by_year, reverse=True)]
    return JSONResponse({"first_day": days[0] if days else None,
                         "last_day": days[-1] if days else None,
                         "years": years})


# ── Sensor checks (2.5, C4) ─────────────────────────────────────────────
# Per field over the last N days: how many readings were stored and how
# many the plausibility bands refused. Refusals used to exist only as a
# log line; a gust sensor sending 255 mph all week looked, in the app,
# like a quiet week.

_SENSOR_HEALTH_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
_SENSOR_HEALTH_TTL_S = 3600.0
# `mac` is an unvalidated path parameter readable with any guest token, and
# every distinct one left a permanent entry (B-04, the 2.6 architecture
# review; the same hole _prune_records_cache closed for records). Far above
# any real device count.
_SENSOR_HEALTH_MAX_ENTRIES = 256


def _prune_sensor_health_cache() -> None:
    """Drop expired entries, then the oldest beyond the cap."""
    now = time.monotonic()
    for k, (ts, _) in list(_SENSOR_HEALTH_CACHE.items()):
        if now - ts >= _SENSOR_HEALTH_TTL_S:
            del _SENSOR_HEALTH_CACHE[k]
    # Runs before the store, so leave room for the entry about to land.
    while len(_SENSOR_HEALTH_CACHE) >= _SENSOR_HEALTH_MAX_ENTRIES:
        oldest = min(_SENSOR_HEALTH_CACHE, key=lambda k: _SENSOR_HEALTH_CACHE[k][0])
        del _SENSOR_HEALTH_CACHE[oldest]


@app.get("/api/devices/{mac}/sensor-health", dependencies=[Depends(require_token)])
async def get_sensor_health(mac: str,
                            days: int = Query(30, ge=1, le=90)) -> JSONResponse:
    from .alerts import _FIELD_LABELS
    from .ingest import _PLAUSIBLE_BANDS
    m = format_mac(mac)
    # One window for both sides (R25-31, the 2.5 detailed review): the
    # refusals are kept per UTC day, so the accepted count starts at the
    # same UTC midnight instead of a rolling instant partway through it.
    since_day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
    since_ms = int(calendar.timegm(time.strptime(since_day, "%Y-%m-%d"))) * 1000
    key = (m, days)
    _prune_sensor_health_cache()
    hit = _SENSOR_HEALTH_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _SENSOR_HEALTH_TTL_S \
            and hit[1].get("since_day") == since_day:
        body = dict(hit[1])
    else:
        fields = list(_PLAUSIBLE_BANDS)
        token = db.cache_token()
        accepted = await db.accepted_counts(m, since_ms, fields)
        body = {"days": days, "accepted": accepted, "since_day": since_day}
        if db.cache_token_current(token):
            _SENSOR_HEALTH_CACHE[key] = (time.monotonic(), body)
        body = dict(body)
    # Refusals are cheap and must be current (a flush a minute ago counts).
    rejected = await db.sensor_rejections(m, since_day)
    rows = []
    for f in sorted(set(body["accepted"]) | set(rejected)):
        a, r = body["accepted"].get(f, 0), rejected.get(f, 0)
        if a == 0 and r == 0:
            continue
        rows.append({"field": f, "label": _FIELD_LABELS.get(f, f),
                     "accepted": a, "rejected": r,
                     "rejected_pct": round(100.0 * r / (a + r), 2) if a + r else 0.0})
    rows.sort(key=lambda x: (-x["rejected"], x["field"]))
    return JSONResponse({"days": body["days"], "fields": rows})


# ── Storm compare (2.5, Doren's 2b) ─────────────────────────────────────
# One storm, recorded at one station, measured at every other station over
# the same window: did the Tempest get what the Davis got? Each station is
# measured by the storm summary's own rules (storm_window_stats with that
# station's own counter; the close capture), so the numbers are the ones
# its own summary would have printed. A station that was not reporting in
# the window says so rather than reading as a dry one.

STORM_COMPARE_MAX_MS = 3 * 86_400_000


@app.get("/api/storms/compare", dependencies=[Depends(require_token)])
async def get_storm_compare(mac: str, started_ms: int = Query(..., ge=0),
                            ended_ms: int = Query(..., ge=0)) -> JSONResponse:
    from . import storm
    home = format_mac(mac)
    if ended_ms < started_ms:
        raise HTTPException(status_code=400, detail="the storm ends before it starts")
    if ended_ms - started_ms > STORM_COMPARE_MAX_MS:
        raise HTTPException(status_code=400, detail="a storm window is at most three days")
    now_ms = int(time.time() * 1000)
    out = []
    for d in await db.list_devices():
        if db.is_air_monitor_device(d):
            continue
        m = d["mac"]
        # Peak rate, gust and temperatures come from the window's rows
        # whatever counter the station kept; the counter column passed
        # here only feeds a total this route does not use.
        stats = await db.storm_window_stats(m, started_ms, ended_ms, "yearlyrainin")
        # The rain total comes from EVERY counter the station posted in
        # the window, each hundredth counted once (storm.stitched_rain):
        # a source that switched counters midway, or posts both, is not
        # measured by one of them alone, and no single counter has to be
        # picked first. Picking one used to be the job (R25-11: the first
        # counter with ANY row, then the one with the most rows), and each
        # rule had a case it got wrong: a stray yearly row beside a daily
        # sequence, then a counter stored garbled (text in a REAL column)
        # counting as coverage (CodeRabbit, PR #70). Only finite values
        # count in the stitch.
        stitched, counted = await db.storm_window_rain_stitched(
            m, started_ms, ended_ms, storm._COUNTER_FIELDS)
        stats["total_in"] = stitched
        count = await db.count_observations_between(m, started_ms, ended_ms)
        capture = await db.storm_close_capture(m, started_ms, ended_ms, now_ms)
        out.append({
            "mac": m,
            "name": d.get("name") or m,
            "is_home": m == home,
            "readings": count,
            # Absent is not zero: no counter readings in the window is "this
            # station was not measuring rain", not a dry 0.00.
            "total_in": round(stats["total_in"], 2) if counted else None,
            "peak_rate_in_hr": stats.get("peak_rate_in_hr"),
            "max_gust_mph": stats.get("max_gust_mph"),
            "min_tempf": stats.get("min_tempf"),
            "max_tempf": stats.get("max_tempf"),
            **capture,
        })
    out.sort(key=lambda r: (not r["is_home"], r["name"].lower()))
    return JSONResponse({"started_ms": started_ms, "ended_ms": ended_ms,
                         "stations": out})


# ── Neighbour stations (2.5, Doren's 2a) ────────────────────────────────
# Nearby Weather Underground stations for the Charts comparison. Fetched
# lazily (when Compare opens), with the owner's WU key; see app/neighbors.py
# for the design rules. A failure is an answer the apps can say out loud,
# never a 500: the comparison still draws your own stations.

async def _device_coords(mac: str) -> tuple[float, float] | None:
    for d in await db.list_devices():
        if d.get("mac") != mac:
            continue
        c = (((d.get("info") or {}).get("coords") or {}).get("coords") or {})
        # Parsed the way forecast_snapshots.coords_device parses them
        # (CodeRabbit, PR #52): a numeric string passed there and failed
        # here, so two nearby stations were refused a shared correction.
        from .ingest import valid_coords
        raw_lat, raw_lon = c.get("lat"), c.get("lon")
        if isinstance(raw_lat, bool) or isinstance(raw_lon, bool):
            return None           # float(True) is 1.0, not a place (CodeRabbit, PR #52)
        try:
            lat, lon = float(raw_lat), float(raw_lon)
        except (TypeError, ValueError):
            return None
        return (lat, lon) if valid_coords(lat, lon) else None
    return None


@app.get("/api/neighbors", dependencies=[Depends(require_token)])
async def get_neighbors(mac: str,
                        refresh: bool = Query(False),
                        authorization: Annotated[str | None, Header()] = None) -> JSONResponse:
    """The WU stations near one of yours, nearest first."""
    from . import neighbors
    # A forced search spends the owner's WU quota, so only the owner's
    # token can force one; a guest or share token is served the stored
    # list (R25-13, the 2.5 detailed review).
    if refresh and not tokens_match(_extract_bearer(authorization), settings.write_tokens):
        refresh = False
    coords = await _device_coords(format_mac(mac))
    body: dict[str, Any] = {"configured": bool(await neighbors.api_key()),
                            "stations": [], "error": None}
    if coords is None:
        body["error"] = "This station has no location, so there is nothing to be near."
        return JSONResponse(body)
    try:
        body["stations"] = await neighbors.stations_near(*coords, refresh=refresh)
    except neighbors.NotConfigured:
        body["error"] = ("Nearby stations come from Weather Underground and need "
                         "your WU API key (Settings, Weather Underground).")
    except neighbors.UpstreamError as e:
        body["error"] = str(e)
    return JSONResponse(body)


@app.get("/api/neighbors/check", dependencies=[Depends(require_token)])
async def get_neighbor_check(mac: str) -> JSONResponse:
    """Does one of this station's sensors run away from the nearby ones
    (2.5, C3)? Only neighbour readings already stored count; nothing is
    fetched here."""
    from . import neighbors
    m = format_mac(mac)
    return JSONResponse(await neighbors.drift(m, await _device_coords(m)))


@app.get("/api/neighbors/{station_id}/history",
         dependencies=[Depends(require_token)])
async def get_neighbor_history(station_id: str,
                               start_ms: int = Query(...),
                               end_ms: int | None = Query(None)) -> JSONResponse:
    """One neighbour's readings in a window (at most the last week), as
    Observation-shaped rows. Only a station a near search found can be
    fetched: this is not a general WU proxy."""
    from . import neighbors
    sid = station_id.upper()
    if not neighbors.valid_station_id(sid):
        raise HTTPException(status_code=400, detail="not a station id")
    st = await neighbors.known_station(sid)
    if st is None:
        raise HTTPException(status_code=404, detail="not a known neighbour")
    now_ms = int(time.time() * 1000)
    end = min(end_ms or now_ms, now_ms)
    body: dict[str, Any] = {"id": sid, "name": st["name"], "rows": [],
                            "error": None}
    if st["qc_status"] == neighbors.QC_FAILED:
        body["error"] = "This station failed Weather Underground's quality checks."
        return JSONResponse(body)
    try:
        await neighbors.refresh(sid, start_ms, now_ms)
    except neighbors.NotConfigured:
        body["error"] = "No Weather Underground API key on this server."
    except neighbors.UpstreamError as e:
        # Serve what is stored; say why it may be short.
        body["error"] = str(e)
    body["rows"] = await neighbors.history(sid, start_ms, end)
    return JSONResponse(body)


@app.get("/api/devices/{mac}/changes", dependencies=[Depends(require_token)])
async def get_changes(mac: str,
                      hours: int = Query(changes.WINDOW_HOURS_DEFAULT,
                                         ge=1,
                                         le=changes.WINDOW_HOURS_MAX)
                      ) -> JSONResponse:
    """The weather-change timeline (2.4): when the weather TURNED over
    the last day, from this station's own readings. Highlights say how
    unusual today is; this says when it changed."""
    return JSONResponse(await changes.assemble(format_mac(mac), hours))


# The most stories one request may ask for. Comfortably above the whole
# registry (21 producers, some of which emit several) so "show me
# everything" is answerable, and low enough that a payload stays sane.
STORY_LIMIT_MAX = 50


# ── Reports (2.1) ───────────────────────────────────────────────────────
#
# The morning report and every storm summary, kept as rows instead of
# notifications that scroll away. `/api/reports` is the Reports pane's
# list; `/api/reports/{id}` is the detail page a push or a Live Activity
# tap deep-links into; `/api/reports/morning/preview` renders today's
# report on demand, so a fresh install has something to open before its
# first 7am and a "run it now" button has something to call.


@app.get("/api/reports", dependencies=[Depends(require_token)])
async def get_reports(
    kind: str | None = Query(None),
    limit: int = Query(30, ge=1, le=100),
    before_ms: int | None = Query(None, ge=0),
    before_id: int | None = Query(None, ge=0),
    temp_unit: str | None = Query(None),
    wind_unit: str | None = Query(None),
    rain_unit: str | None = Query(None),
    pressure_unit: str | None = Query(None),
) -> JSONResponse:
    """Stored reports, newest first. `kind` filters to one family; omit it
    for the mixed list the Reports pane shows. `before_ms` and `before_id`
    page: pass the oldest row's `ts_ms` AND `id` (the keyset, so rows
    written in the same millisecond are never skipped); `before_ms` alone
    still works for older clients. Payloads are NOT included — read one report
    for its numbers. The unit query parameters are the ones
    /api/devices/{mac}/stories takes: with any of them set, each row's
    `summary` is re-rendered in those units (2.1 pre-release review
    BE-3); omit them for the stored API-native text."""
    from . import reports as rp, stories as _st
    if kind is not None and kind not in rp.KINDS:
        raise HTTPException(status_code=400,
                            detail=f"kind must be one of {', '.join(rp.KINDS)}")
    try:
        units = _st.parse_units(temp_unit, wind_unit, rain_unit, pressure_unit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    convert = units != _st.UNITS_NATIVE
    rows = await db.list_reports(kind=kind, limit=limit, before_ms=before_ms,
                                 before_id=before_id, with_payload=convert)
    if convert:
        for row in rows:
            payload = row.pop("payload", None) or {}
            rendered = rp.summary_line(row["kind"], payload, units)
            if rendered:
                row["summary"] = rendered
    return JSONResponse({"reports": rows, "kinds": list(rp.KINDS)})


class ReportRetentionIn(BaseModel):
    """`max_rows` -1 forgets the app override (env, then the default, take
    over). Anything else is clamped to the documented floor/ceiling."""
    max_rows: int = Field(ge=-1, le=100_000)


@app.get("/api/reports/retention", dependencies=[Depends(require_write_token)])
async def get_report_retention() -> JSONResponse:
    """How many reports the server keeps and where that number came from
    (2.1): app, env, or the default. `count` is what it holds now."""
    from . import reports as rp
    eff = await db.effective_report_retention()
    eff.update(count=await db.count_reports(),
               floor=rp.MIN_ROWS, ceiling=rp.MAX_ROWS_CEILING,
               default=rp.MAX_ROWS)
    return JSONResponse(eff)


@app.put("/api/reports/retention", dependencies=[Depends(require_write_token)])
async def put_report_retention(body: ReportRetentionIn) -> JSONResponse:
    """Set the bound. Prunes at once so a smaller number shows at once."""
    from . import reports as rp
    try:
        eff = await db.set_report_retention(
            None if body.max_rows == -1 else body.max_rows)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    eff.update(count=await db.count_reports(),
               floor=rp.MIN_ROWS, ceiling=rp.MAX_ROWS_CEILING,
               default=rp.MAX_ROWS)
    return JSONResponse(eff)


class StormRetentionIn(BaseModel):
    """`max_per_station` -1 forgets the app override (env, then the
    default, take over). Anything else is clamped to the floor/ceiling."""
    max_per_station: int = Field(ge=-1, le=100_000)


def _storm_retention_body(eff: dict[str, Any], count: int) -> dict[str, Any]:
    eff.update(count=count, floor=db.STORM_HISTORY_FLOOR,
               ceiling=db.STORM_HISTORY_CEILING,
               default=db.STORM_HISTORY_DEFAULT)
    return eff


@app.get("/api/storms/retention", dependencies=[Depends(require_write_token)])
async def get_storm_retention() -> JSONResponse:
    """How many closed storms the server keeps per station (2.1) and where
    that number came from: app, env, or the default. `count` is the
    whole ledger's row count now."""
    return JSONResponse(_storm_retention_body(
        await db.effective_storm_retention(), await db.count_storm_history()))


@app.put("/api/storms/retention", dependencies=[Depends(require_write_token)])
async def put_storm_retention(body: StormRetentionIn) -> JSONResponse:
    """Set the bound. Prunes every station at once."""
    try:
        eff = await db.set_storm_retention(
            None if body.max_per_station == -1 else body.max_per_station)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(_storm_retention_body(eff, await db.count_storm_history()))


class ReportRunIn(BaseModel):
    """A report to build and store now. `month` is required for the
    monthly kind and ignored by the yearly one."""
    kind: str = Field(max_length=32)
    mac: str = Field(min_length=1, max_length=64)
    year: int = Field(ge=1970, le=2100)
    month: int | None = Field(default=None, ge=1, le=12)
    # 2.2: the daily kind names its day; year/month are ignored for it.
    day: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


@app.post("/api/reports/run", dependencies=[Depends(require_write_token)])
async def run_report(body: ReportRunIn) -> JSONResponse:
    """Build one of the runnable report kinds for a station and period,
    store it (one row per station and period: a re-run updates), and
    return it as the detail page would (2.1). The NOAA-style climate
    tables come from the same renderer `/reports/noaa` has served since
    1.9; this is what puts them in the Reports pane."""
    from . import climate
    from . import reports as rp
    if body.kind not in rp.RUNNABLE_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"kind must be one of {', '.join(rp.RUNNABLE_KINDS)}")
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    if body.kind == rp.KIND_NOAA_MONTH and body.month is None:
        raise HTTPException(status_code=400,
                            detail="month is required for noaa_month")
    day_obj = None
    if body.kind == rp.KIND_NOAA_DAY:
        if body.day is None:
            raise HTTPException(status_code=400,
                                detail="day (YYYY-MM-DD) is required for noaa_day")
        from datetime import date as _date
        try:
            day_obj = _date.fromisoformat(body.day)
        except ValueError:
            raise HTTPException(status_code=400, detail="day is not a calendar date")
    norm = format_mac(body.mac)
    dev = next((d for d in await db.list_devices() if d["mac"] == norm), None)
    if dev is None:
        raise HTTPException(status_code=404, detail="no such device")
    name = dev.get("name") or norm
    month = body.month if body.kind == rp.KIND_NOAA_MONTH else None
    year = day_obj.year if day_obj else body.year
    if day_obj is not None:
        text = await climate.noaa_day_report(norm, name, day_obj)
        numbers = await climate.noaa_day_numbers(norm, day_obj)
    elif month is not None:
        text = await climate.noaa_month_report(norm, name, body.year, month)
        numbers = await climate.noaa_month_numbers(norm, body.year, month)
    else:
        text = await climate.noaa_year_report(norm, name, body.year)
        numbers = await climate.noaa_year_numbers(norm, body.year)
    day_str = day_obj.isoformat() if day_obj else None
    payload = rp.noaa_payload(body.kind, norm, name, year, month,
                              text, numbers, day=day_str)
    now_ms = int(time.time() * 1000)
    for_date = (day_str if day_str
                else f"{body.year}-{month:02d}-01" if month
                else f"{body.year}-01-01")
    rid = await db.insert_report(
        kind=body.kind, mac=norm, ts_ms=now_ms, for_date=for_date,
        title=rp.noaa_title(body.kind, name, year, month, day=day_str),
        summary=rp.noaa_summary_line(payload), payload=payload,
        dedupe=rp.noaa_key(body.kind, norm, year, month, day=day_str))
    row = await db.get_report(rid) if rid is not None else None
    if row is None:
        raise HTTPException(status_code=500,
                            detail="the report was built but not stored")
    return JSONResponse({"report": row})


@app.get("/api/reports/morning/preview", dependencies=[Depends(require_token)])
async def get_morning_preview() -> JSONResponse:
    """Today's morning report, built NOW and not stored or sent. The same
    builder the 7am job uses, so the preview is the report — this is the
    "run it now" path, and the only thing a brand-new server can show in
    the Reports pane before its first morning."""

    from . import alerts as al
    from . import reports as rp
    tz = settings.tz
    now_ms = int(time.time() * 1000)
    local = datetime.fromtimestamp(now_ms / 1000, tz)
    report, _stations, _rows = await al.build_morning_report(
        await db.list_devices(), now_ms, now_ms - 86_400_000, tz, local)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail="no rollups yet for yesterday; Insights must be on and "
                   "the station must have reported")
    payload = rp.morning_payload(report)
    return JSONResponse({
        "report": {"id": None, "kind": rp.KIND_MORNING, "mac": None,
                   "ts_ms": int(time.time() * 1000), "for_date": None,
                   "title": "Morning report · " + report.date_label,
                   "summary": rp.morning_summary(payload),
                   "payload": payload, "preview": True}})


@app.get("/api/reports/{report_id}", dependencies=[Depends(require_token)])
async def get_report_detail(report_id: int) -> JSONResponse:
    """One stored report with its payload — the detail page."""
    row = await db.get_report(report_id)
    if row is None:
        raise HTTPException(status_code=404, detail="no such report")
    return JSONResponse({"report": row})


@app.get("/api/devices/{mac}/stories", dependencies=[Depends(require_token)])
async def get_stories(
    mac: str,
    # The ceiling is "every card this station can produce", not a page
    # size. 21 producers and several emit more than one story, so 12 was
    # silently hiding cards from a rich archive: Volney's oldest station
    # had 16 candidates and the Reports pane's "every shareable you can
    # run" list could only ever show 12 of them (2.1). Still bounded —
    # each story carries its rendered strings and viz rows.
    limit: int = Query(4, ge=1, le=STORY_LIMIT_MAX),
    family: str | None = Query(None),
    min_score: float = Query(0.0, ge=0.0, le=1.0),
    temp_unit: str | None = Query(None),
    wind_unit: str | None = Query(None),
    rain_unit: str | None = Query(None),
    pressure_unit: str | None = Query(None),
) -> JSONResponse:
    """Ranked stories about this station (2.0) — the Worth Sharing section
    and the share cards behind it. The server decides what is interesting;
    the app renders the template each story names.

    Rollups only, like the rest of the Insights family, so it costs the
    same as one /api/insights call no matter how many producers run. A
    producer with nothing honest to say declines and is named in
    `declined` — an empty `stories` list is a valid answer, not an error.

    THE UNIT PARAMETERS ARE NOT COSMETIC. Every string a card shows is
    written here, and those strings bake the unit into the words ("108 DAYS
    ≥100°F"). A client cannot convert them afterwards: converting the
    numbers alone would put "44°C" next to "≥100°F" in one picture. So the
    caller sends what its user is set to and the whole story comes back in
    that scale. Values are the app's own enum spellings — temp_unit
    fahrenheit|celsius, wind_unit mph|kph|ms|knots|beaufort, rain_unit
    inches|mm, pressure_unit inHg|hPa — and omitting them keeps the
    API-native rendering unchanged."""
    from . import stories
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    if family is not None and family not in stories.FAMILIES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown family {family!r} — one of {list(stories.FAMILIES)}")
    try:
        units = stories.parse_units(temp_unit, wind_unit, rain_unit,
                                    pressure_unit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(await stories.top_stories(
        format_mac(mac), limit=limit,
        families=[family] if family else None, min_score=min_score,
        units=units))


@app.get("/api/devices/{mac}/reports/noaa",
         dependencies=[Depends(require_token)])
async def get_noaa_report(
    mac: str,
    year: int = Query(..., ge=1970, le=2100),
    month: int | None = Query(None, ge=1, le=12),
) -> PlainTextResponse:
    """The classic NOAA-style fixed-width climate report (1.9, the WeeWX
    flagship): month given → day rows; omitted → month rows for the
    year. text/plain by design — it's the report every long-time station
    owner already knows by shape."""
    from . import climate
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    norm = format_mac(mac)
    dev = next((d for d in await db.list_devices() if d["mac"] == norm), None)
    name = (dev or {}).get("name") or norm
    if month is not None:
        text = await climate.noaa_month_report(norm, name, year, month)
    else:
        text = await climate.noaa_year_report(norm, name, year)
    return PlainTextResponse(text)


@app.post("/api/insights/rebuild", dependencies=[Depends(require_write_token)])
async def rebuild_insights(mac: str | None = Query(None)) -> JSONResponse:
    """Recompute rollups from raw history — run once after enabling INSIGHTS
    on existing data, or after importing history while it was disabled."""
    from . import insights
    if not settings.insights:
        raise HTTPException(status_code=404, detail="insights not enabled")
    return JSONResponse(await insights.rebuild(format_mac(mac) if mac else None))


class WUImportIn(BaseModel):
    mac: str
    # Falls back to the device's stored wu_station_map association.
    wu_station_id: str | None = Field(default=None, max_length=32,
                                      pattern=r"^[A-Za-z0-9]+$")
    # Never persisted or logged; lives only in the import task's closure.
    # Optional: when omitted, the server-stored key (PUT /api/config/wu-key,
    # or the WU_API_KEY env var) is used — a LAN user who followed the app's
    # own cleartext-safety advice and configured the key server-side must
    # not be forced to POST it in the body to start an import.
    api_key: str | None = Field(default=None, min_length=8, max_length=128,
                                pattern=r"^[A-Za-z0-9]+$")
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    dry_run: bool = False
    # 1.9: re-import days the ledger says are already done (the default
    # skips them — no quota spent, and thinned history stays thinned).
    force: bool = False


@app.post("/api/import/wu", dependencies=[Depends(require_write_token)])
async def start_wu_import(body: WUImportIn) -> JSONResponse:
    """Begin a day-by-day WU history import into an existing device. One at a
    time; poll GET /api/import/wu/status. dry_run counts without inserting."""
    from datetime import date as _date
    from . import wu_import
    mac = format_mac(body.mac)
    if not any(d["mac"] == mac for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail=f"unknown device {mac}")
    assoc = await db.get_wu_station(mac)
    station = ((body.wu_station_id or "").strip().upper()
               or (assoc["station_id"] if assoc else None))
    if not station:
        raise HTTPException(status_code=400,
                            detail="no wu_station_id given and none associated "
                                   "with this device (PUT .../wu-station first)")
    try:
        start = _date.fromisoformat(body.start_date)
        end = _date.fromisoformat(body.end_date) if body.end_date else _date.today()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"bad date: {e}")
    if start > end:
        raise HTTPException(status_code=400, detail="start_date is after end_date")
    api_key = body.api_key or await integrations.effective_wu_key()
    if not api_key:
        raise HTTPException(status_code=400,
                            detail="no api_key given and no server-stored WU "
                                   "key (PUT /api/config/wu-key first)")
    if not wu_import.start_import(mac, station, api_key, start, end,
                                  body.dry_run, force=body.force):
        raise HTTPException(status_code=409, detail="an import is already running")
    return JSONResponse({"ok": True, "mac": mac, "wu_station_id": station,
                         "days": (end - start).days + 1, "dry_run": body.dry_run})


# ── importing somebody else's archive (2.4, item 4) ───────────────────

class ArchiveImportIn(BaseModel):
    """A CSV import. The file rides in the body as text; the mapping says
    what its columns mean, because there is no standard and every export
    names them differently."""
    mac: str
    # The same number as limits.CSV_IMPORT_MAX: the ASGI cap is what
    # bounds an anonymous body, this is what bounds a parsed one.
    csv: str = Field(max_length=16 * 1024 * 1024)
    # column name → our field name. A column we have no home for is
    # refused at the model rather than quietly dropped, so a typo in a
    # mapping is a 400 and not a silently thinner import.
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    time_column: str = Field(default="", max_length=128)
    # strptime pattern, or empty for an epoch in seconds or milliseconds.
    time_format: str = Field(default="", max_length=64)
    units: str = Field(default="us", pattern="^(us|metric|metricwx)$")
    dry_run: bool = False
    # 2.9: clear what this station has stored between the file's first
    # and last timestamp, and put the file there (archive_import.run_import).
    replace: bool = False


@app.post("/api/import/csv", dependencies=[Depends(require_write_token)])
async def start_csv_import(body: ArchiveImportIn) -> JSONResponse:
    """Import a CSV export into an existing device.

    Everything exports one: a GW3000's microSD card, Cumulus, Weather
    Display, a spreadsheet somebody keeps by hand. Runs in the
    background, paced; poll GET /api/import/archive/status.

    Up to 16 MiB of CSV in the body (limits.CSV_IMPORT_MAX); a bigger
    history comes through the WeeWX door, which streams to disk.
    """
    from . import archive_import
    global _ARCHIVE_IMPORT_TASK
    mac = format_mac(body.mac)
    if not any(d["mac"] == mac for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail=f"unknown device {mac}")
    if not archive_import.reserve():
        raise HTTPException(status_code=409, detail="an import is already running")
    try:
        if not body.time_column:
            raise HTTPException(status_code=400,
                                detail="time_column names the column holding the "
                                       "timestamp")
        unknown = sorted(f for f in body.mapping.values()
                         if f not in archive_import.FIELD_KINDS)
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=("these fields are not readings this server stores: "
                        + ", ".join(unknown)))
        header = archive_import.csv_header(body.csv)
        if body.time_column not in header:
            raise HTTPException(status_code=400,
                                detail=f"the file has no column named {body.time_column!r}")
        problem = archive_import.mapping_problem(body.mapping, header, body.time_column)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        rows = archive_import.csv_rows(
            body.csv, body.mapping,
            system=archive_import.UNIT_SYSTEMS[body.units],
            time_column=body.time_column, time_format=body.time_format)
    except BaseException:
        # Refused or failed before the task took the slot over.
        archive_import.release()
        raise
    job = archive_import.announce(mac, kind="csv", dry_run=body.dry_run,
                                  replace=body.replace)
    _ARCHIVE_IMPORT_TASK = asyncio.create_task(
        archive_import.run_import(mac, rows, kind="csv",
                                  dry_run=body.dry_run, ordered=False,
                                  replace=body.replace,
                                  us_units=body.units == "us", job=job))
    return JSONResponse({"ok": True, "mac": mac, "kind": "csv",
                         "dry_run": body.dry_run, "replace": body.replace,
                         "job": job})


def _limits_weewx_max() -> int:
    from .limits import WEEWX_IMPORT_MAX
    return WEEWX_IMPORT_MAX


@app.get("/api/import/csv/fields", dependencies=[Depends(require_token)])
async def csv_import_fields() -> JSONResponse:
    """The readings a CSV column can be mapped to (2.4 item 4, the app
    half). Served rather than duplicated: the calibration route hands
    the apps its catalogue for the same reason, so a field added here
    is on the mapping screen without a release."""
    from . import archive_import
    return JSONResponse({
        "fields": [{"field": f, "kind": k}
                   for f, k in sorted(archive_import.FIELD_KINDS.items())],
        "units": sorted(archive_import.UNIT_SYSTEMS),
        # 2.5: POST /api/import/csv/file takes the file itself, streamed,
        # up to this many bytes; the JSON door stays for older apps.
        "file_door_max_bytes": _limits_weewx_max(),
        # 2.9: both CSV doors take `replace`, and the job's status carries
        # first_ms/last_ms, in_span (a dry run), replaced, and the
        # celsius_suspected warning with temp_lo/temp_hi.
        # Every CSV door's answer names its `job`, and so does the
        # status: act only on the status of the job you started.
        "replace": True,
        "note": ("Map each column to one reading, or leave it out. The time "
                 "column is separate; an epoch needs no format, anything "
                 "else needs a strptime pattern and is read in the "
                 "server's zone."),
    })


async def _stream_upload_to_temp(request: Request, *, suffix: str, prefix: str,
                                 sort_copies: int = 0) -> "Path":
    """An archive upload, streamed to a temp file rather than held in
    memory (the WeeWX door's since 2.4, shared with the CSV file door in
    2.5). Room for it is checked before a byte lands (R24-02); an empty
    body is a 400; a failure removes the partial file. `sort_copies`
    reserves room for that many more copies of the upload: the CSV door
    sorts through a second file beside it (Greptile, PR #48), and the sort
    itself still stops at archive_import.SORT_MIN_FREE_BYTES."""
    import shutil as _shutil
    import tempfile
    from pathlib import Path as _Path
    from .limits import WEEWX_IMPORT_MAX as _MAX
    tmp = _Path(tempfile.gettempdir()) / f"{prefix}{secrets.token_hex(8)}{suffix}"
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    # No usable length (chunked, or a malformed header) reserves the whole
    # limit: the middleware still lets that much through (CodeRabbit, PR #40).
    need = ((min(declared, _MAX) if declared > 0 else _MAX) * (1 + sort_copies)
            + 64 * 1024 * 1024)
    try:
        free = _shutil.disk_usage(tmp.parent).free
    except OSError as e:
        raise HTTPException(status_code=507, detail=f"cannot measure free disk: {e}")
    if free < need:
        raise HTTPException(
            status_code=507,
            detail=f"not enough free disk for the upload: it needs about "
                   f"{need // 2**20} MB and {tmp.parent} has {free // 2**20} MB free")
    total = 0
    try:
        with open(tmp, "wb") as f:
            # Written from a worker thread a megabyte at a time: a slow
            # volume must not stall ingest behind a 512 MiB upload
            # (CodeRabbit, PR #48).
            pending: list[bytes] = []
            size = 0
            async for chunk in request.stream():
                total += len(chunk)
                if declared > 0 and total > declared:
                    # The room above was reserved from the declared length;
                    # a body longer than it declared is refused rather than
                    # trusted to fit (CodeRabbit, PR #48). Reserving the
                    # whole limit for every upload instead would ask a
                    # 1 KB CSV for 1.6 GB free.
                    raise HTTPException(
                        status_code=400,
                        detail="the upload is longer than its Content-Length")
                pending.append(chunk)
                size += len(chunk)
                if size >= 1 << 20:
                    await asyncio.to_thread(f.write, b"".join(pending))
                    pending, size = [], 0
            if pending:
                await asyncio.to_thread(f.write, b"".join(pending))
        if total == 0:
            raise HTTPException(status_code=400, detail="no file was uploaded")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


@app.post("/api/import/csv/file", dependencies=[Depends(require_write_token)])
async def start_csv_file_import(
    mac: str,
    request: Request,
    time_column: str,
    mapping: str,
    time_format: str = "",
    units: str = "us",
    dry_run: bool = False,
    replace: bool = False,
) -> JSONResponse:
    """A CSV import from the raw request body, streamed to disk (2.5, a 2.4
    review follow-up). The JSON door holds up to 16 MiB of text in memory
    and sorts it there; this one takes up to limits.WEEWX_IMPORT_MAX, reads
    it a row at a time and sorts it through a throwaway SQLite file beside
    it, so a decade of spreadsheet never sits in memory. `mapping` is the
    column → field object as JSON, the same shape the JSON door takes."""
    from . import archive_import
    global _ARCHIVE_IMPORT_TASK
    formatted = format_mac(mac)
    if not any(d["mac"] == formatted for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail=f"unknown device {formatted}")
    if not archive_import.reserve():
        raise HTTPException(status_code=409, detail="an import is already running")
    try:
        try:
            cols = json.loads(mapping)
            assert isinstance(cols, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in cols.items())
        except Exception:
            raise HTTPException(status_code=400, detail="mapping must be a JSON object of column to field")
        unknown = sorted(f for f in cols.values() if f not in archive_import.FIELD_KINDS)
        if unknown:
            raise HTTPException(status_code=400,
                                detail="these fields are not readings this server stores: "
                                       + ", ".join(unknown))
        if units not in archive_import.UNIT_SYSTEMS:
            raise HTTPException(status_code=400, detail="unknown units")
            # The sort's copy is compact JSON per row plus its index: about twice
        # a wide CSV's bytes, but 5.65x for a narrow one (R25-06, the 2.5
        # detailed review, measured). Reserve for the narrow case so a file
        # that cannot sort is refused here, before the upload, rather than
        # at the spill's floor after it; the floor still backs this up.
        tmp = await _stream_upload_to_temp(request, suffix=".csv", prefix=".csv-",
                                           sort_copies=5)
        try:
            try:
                # Off the loop (R25-03, the 2.5 detailed review): the header
                # read decodes the file's first lines, which on a 512 MiB
                # upload is still a blocking read every other request waits
                # behind.
                header = await asyncio.to_thread(archive_import.csv_file_header, str(tmp))
            except Exception:
                raise HTTPException(status_code=400, detail="that does not read as a UTF-8 CSV")
        except BaseException:
            # The WeeWX door's shape: a client that hangs up during the
            # read cancels the request task, and CancelledError is not an
            # Exception, so the upload outlived the request (CodeRabbit,
            # PR #71). The read was synchronous before R25-03 and had no
            # point at which to be cancelled.
            tmp.unlink(missing_ok=True)
            raise
        if time_column not in header:
            tmp.unlink(missing_ok=True)
            raise HTTPException(status_code=400,
                                detail=f"the file has no column named {time_column!r}")
        problem = archive_import.mapping_problem(cols, header, time_column)
        if problem:
            tmp.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=problem)

        job = archive_import.new_job_id()

        async def _run() -> None:
            try:
                rows = archive_import.csv_file_rows(
                    str(tmp), cols, system=archive_import.UNIT_SYSTEMS[units],
                    time_column=time_column, time_format=time_format)
                await archive_import.run_import(formatted, rows, kind="csv",
                                                dry_run=dry_run, ordered=False,
                                                spill_dir=str(tmp.parent),
                                                replace=replace,
                                                us_units=units == "us", job=job)
            finally:
                tmp.unlink(missing_ok=True)

    except BaseException:
        # Refused or failed before the task took the slot over.
        archive_import.release()
        raise
    archive_import.announce(formatted, kind="csv", dry_run=dry_run, replace=replace,
                            job=job)
    _ARCHIVE_IMPORT_TASK = asyncio.create_task(_run())
    return JSONResponse({"ok": True, "mac": formatted, "kind": "csv",
                         "dry_run": dry_run, "replace": replace, "job": job,
                         "columns": len(header)})


@app.post("/api/import/weewx", dependencies=[Depends(require_write_token)])
async def start_weewx_import(
    mac: str,
    request: Request,
    dry_run: bool = False,
) -> JSONResponse:
    """Import a `weewx.sdb` uploaded as the raw request body.

    Streamed to a temp file rather than held in memory: people arrive
    with years of archive, and a decade of five minute records is a file
    of hundreds of megabytes. Bounded at limits.WEEWX_IMPORT_MAX by the
    ASGI layer and by free disk here (R24-02).
    """
    from . import archive_import
    global _ARCHIVE_IMPORT_TASK
    formatted = format_mac(mac)
    if not any(d["mac"] == formatted for d in await db.list_devices()):
        raise HTTPException(status_code=404, detail=f"unknown device {formatted}")
    if not archive_import.reserve():
        raise HTTPException(status_code=409, detail="an import is already running")
    try:
        tmp = await _stream_upload_to_temp(request, suffix=".sdb", prefix=".weewx-")
        try:
            try:
                # Off the loop (R25-03): the summary opens the SQLite file
                # and counts its archive, seconds on a decade of WeeWX.
                summary = await asyncio.to_thread(archive_import.weewx_summary, str(tmp))
            except Exception as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"that does not look like a weewx.sdb ({e})")
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

        job = archive_import.new_job_id()

        async def _run() -> None:
            try:
                await archive_import.run_import(
                    formatted, archive_import.read_weewx(str(tmp)),
                    kind="weewx", dry_run=dry_run, job=job)
            finally:
                tmp.unlink(missing_ok=True)

    except BaseException:
        # Refused or failed before the task took the slot over.
        archive_import.release()
        raise
    archive_import.announce(formatted, kind="weewx", dry_run=dry_run, job=job)
    _ARCHIVE_IMPORT_TASK = asyncio.create_task(_run())
    return JSONResponse({"ok": True, "mac": formatted, "kind": "weewx",
                         "dry_run": dry_run, "job": job, **summary})


@app.get("/api/import/archive/status", dependencies=[Depends(require_token)])
async def archive_import_status() -> JSONResponse:
    from . import archive_import
    return JSONResponse(archive_import.status())


@app.post("/api/import/archive/cancel",
          dependencies=[Depends(require_write_token)])
async def archive_import_cancel() -> JSONResponse:
    from . import archive_import
    return JSONResponse({"ok": archive_import.cancel()})


@app.get("/api/import/wu/status", dependencies=[Depends(require_token)])
async def wu_import_status() -> JSONResponse:
    from . import wu_import
    return JSONResponse(wu_import.status())


@app.post("/api/import/wu/cancel", dependencies=[Depends(require_write_token)])
async def wu_import_cancel() -> JSONResponse:
    from . import wu_import
    return JSONResponse({"ok": wu_import.cancel()})


# Test-email throttle (R2-111 second half): /api/alerts/test is a real SMTP
# send to every configured recipient, so an unthrottled write-token holder
# could pump unlimited email through the operator's SMTP account (and trip
# provider abuse lockouts with failed logins). One send attempt per process
# per minute is plenty for the app's setup screen. Process-global like
# _AUTH_FAIL_LOG_TS.
# The archive import's task handle (2.4 item 4), so a fire and forget
# task is not garbage collected mid-import.
_ARCHIVE_IMPORT_TASK: "asyncio.Task | None" = None

_TEST_ALERT_TS: float | None = None
_TEST_ALERT_MIN_INTERVAL_S = 60.0


@app.post("/api/alerts/test", dependencies=[Depends(require_shared_write)])
async def test_alert() -> JSONResponse:
    """Send a one-off test email to the current recipients — lets the app's
    setup screen verify delivery end to end. Throttled to one attempt per
    minute (429 on repeats)."""
    import asyncio as _asyncio
    from .alerts import effective_config, _send_sync
    global _TEST_ALERT_TS
    cfg = await effective_config()
    if not cfg.transport_configured:
        raise HTTPException(status_code=400,
                            detail="SMTP transport not configured (set SMTP_HOST + creds as secrets)")
    if not cfg.recipients:
        raise HTTPException(status_code=400, detail="no recipients configured")
    now = time.monotonic()
    if _TEST_ALERT_TS is not None and now - _TEST_ALERT_TS < _TEST_ALERT_MIN_INTERVAL_S:
        raise HTTPException(status_code=429,
                            detail="a test email was just sent — wait a "
                                   "minute before sending another")
    # Marked before the attempt: a FAILED send still hit the SMTP server
    # (repeated bad logins can lock the operator's account), so it counts.
    _TEST_ALERT_TS = now
    try:
        await _asyncio.to_thread(
            _send_sync, "[Zasder Weather] Test alert",
            "This is a test from your Zasder Weather backend — device-down "
            "alerts are wired up correctly.", cfg.recipients, cfg)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"send failed: {e}")
    return JSONResponse({"ok": True, "sent_to": cfg.recipients})


# ───────────────────────── push notifications (APNs) ─────────────────────────

# Test push (2.4, D6). Doren spent 2026-09-19 unable to tell a broken
# push channel from quiet weather — the only way to prove delivery was to
# invent a temporary alert rule with a threshold the weather would cross,
# wait, and delete it afterwards. Email has had `/api/alerts/test` since
# 1.4; push had nothing.
#
# Owner-gated, not shared-write: push follows the DEFAULT site and guests
# never receive it, so a guest token asking for a test push is asking to
# ring somebody else's phone. Throttled exactly like the test email, and
# for the same reason — one attempt per process per minute, marked BEFORE
# the attempt so a failed send still counts against the window.
_TEST_PUSH_TS: float | None = None
_TEST_PUSH_MIN_INTERVAL_S = 60.0
# The wire name of the Live Activity the push-to-start test starts. Its
# own type on purpose: reusing a real card would mean a test that says
# rain is coming. Like every attributes type, this string IS the Swift
# type name and is never renamed.
PUSH_TEST_ACTIVITY = "PushTestActivityAttributes"


class PushTestIn(BaseModel):
    # "alert" proves the plain push path (token, key/relay, the phone's
    # notification settings); "live_activity" proves the separate
    # push-to-start token path, which fails on its own and silently.
    kind: str = "alert"
    # 2.4 item 1: which of the app's two tones to play, so the button
    # that exists to PROVE push also lets someone hear what a warning
    # will sound like against a watch without waiting for weather.
    # Absent means the ordinary notification sound, which is what a test
    # should default to.
    tier: str | None = None


@app.post("/api/push/test", dependencies=[Depends(require_write_token)])
async def push_test(body: PushTestIn | None = None) -> JSONResponse:
    """Send a one-off test notification to this server's registered
    devices — the push half of `/api/alerts/test`."""
    global _TEST_PUSH_TS
    from . import apns
    kind = (body.kind if body else "alert")
    if kind not in ("alert", "live_activity"):
        raise HTTPException(status_code=400,
                            detail="kind must be 'alert' or 'live_activity'")
    if not await apns.push_configured():
        raise HTTPException(
            status_code=400,
            detail="no push channel is configured on this server — add an "
                   "APNs key or a push relay first")
    tier = body.tier if body else None
    if tier is not None and tier not in apns.SOUND_FOR_TIER:
        raise HTTPException(
            status_code=400,
            detail="tier must be one of " + "|".join(sorted(apns.SOUND_FOR_TIER)))
    if kind == "alert":
        targets = len(await db.list_push_tokens())
        what = "device"
    else:
        targets = len(await db.list_live_activity_tokens("start"))
        what = "device with Live Activities"
    if not targets:
        raise HTTPException(
            status_code=400,
            detail=f"no {what} is registered with this server yet — open the "
                   f"app, allow notifications, and try again")
    now = time.monotonic()
    if (_TEST_PUSH_TS is not None
            and now - _TEST_PUSH_TS < _TEST_PUSH_MIN_INTERVAL_S):
        raise HTTPException(status_code=429,
                            detail="a test push was just sent — wait a "
                                   "minute before sending another")
    _TEST_PUSH_TS = now
    now_ms = int(time.time() * 1000)
    title = "Test notification"
    body_text = ("Push from your Zasder Weather server is working. "
                 "Nothing is wrong — you asked for this one.")
    if tier:
        title = f"Test notification ({tier} tone)"
    try:
        if kind == "alert":
            res = await apns.send_to_all(title, body_text, tier=tier)
        else:
            station = "Zasder Weather"
            try:
                devices = await db.list_devices()
                if devices:
                    station = (db.effective_device_name(devices[0])
                               or station)
            except Exception:
                log.warning("test push: device name lookup failed",
                            exc_info=True)
            # Short-lived by construction: the card greys out in two
            # minutes and dismisses itself in five, so a test never needs
            # the operator to clear it. (A start event ignores the
            # dismissal date on some iOS builds — five minutes of a card
            # that says TEST is the worst case, 2.0.1.)
            payload = apns.build_live_activity_start(
                PUSH_TEST_ACTIVITY, {"stationName": station},
                {"sentMs": now_ms}, title, body_text,
                now_s=now_ms // 1000,
                stale_s=(now_ms + 2 * 60_000) // 1000,
                dismiss_s=(now_ms + 5 * 60_000) // 1000)
            res = await apns.send_live_activity_start(payload, title,
                                                      body_text)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"push failed: {e}")
    sent = int(res.get("sent") or 0)
    out = {"ok": sent > 0, "kind": kind, "sent": sent, "registered": targets,
           "sound": apns.sound_for(tier),
           "failed": int(res.get("failed") or 0),
           "pruned": len(res.get("dead") or [])}
    if not sent:
        # Never a 5xx: the channel answered, it just had nothing it could
        # deliver to. The app shows the reason rather than a red error.
        out["detail"] = ("nothing was delivered — every registered token "
                         "was refused by the push service. Reconnect the "
                         "app's notifications to register a fresh one.")
    return JSONResponse(out)


class PushRegisterIn(BaseModel):
    # Real APNs tokens are 64 hex chars and FCM registration tokens are
    # printable ASCII (base64url + ':') — but neither is multi-KB or carries
    # whitespace/control chars. Bound + shape-check so junk can't accumulate
    # as fake "device tokens" up to the body cap.
    token: str = Field(min_length=8, max_length=512, pattern=r"^[\x21-\x7e]+$")
    env: str | None = None            # "sandbox" (dev build) | "production"
    platform: str = "ios"


@app.post("/api/push/register", dependencies=[Depends(require_shared_write)])
async def push_register(body: PushRegisterIn) -> JSONResponse:
    """The iOS app posts its APNs device token here after the user grants
    notification permission. Idempotent (upsert)."""
    env = body.env if body.env in ("sandbox", "production") else None
    await db.register_push_token(body.token, body.platform, env)
    return JSONResponse({"ok": True})


class PushUnregisterIn(BaseModel):
    token: str | None = Field(default=None, min_length=8, max_length=512,
                              pattern=r"^[\x21-\x7e]+$")
    # R10 U2: the Live Activity tokens this device remembers minting —
    # unregistering only the APNs token left the old server able to start
    # storm/heat Activities on a device that moved on.
    live_activity_tokens: list[str] = Field(default_factory=list,
                                            max_length=64)


@app.post("/api/push/unregister",
          dependencies=[Depends(require_shared_write)])
async def push_unregister(body: PushUnregisterIn) -> JSONResponse:
    """Best-effort mirror of the register endpoints: the app's Disconnect
    & reset calls this before forgetting the server, so the old server
    stops pushing at a device that moved on. Idempotent — unknown tokens
    still answer ok (nothing to stop)."""
    removed = False
    if body.token:
        removed = await db.delete_push_token(body.token)
    la_removed = 0
    for t in body.live_activity_tokens[:64]:
        if isinstance(t, str) and 8 <= len(t) <= 512:
            if await db.delete_live_activity_token(t):
                la_removed += 1
    return JSONResponse({"ok": True, "removed": removed,
                         "live_activity_removed": la_removed})


# The Activities the server drives with per-activity update tokens: the
# 1.7 rain-start countdown, the 1.8 storm and heat cards, and the 2.3
# lightning / wind-ramp / freeze-night cards (item 5).
_LIVE_ACTIVITIES = ("rain", "storm", "heat", "lightning", "wind", "freeze")


class LiveActivityTokenIn(BaseModel):
    # Same bound + shape rationale as PushRegisterIn: ActivityKit tokens
    # are hex, but Apple documents no fixed length — printable ASCII with
    # sane bounds keeps junk out without betting on today's format.
    token: str = Field(min_length=8, max_length=512, pattern=r"^[\x21-\x7e]+$")
    env: str | None = None
    kind: str = "start"
    # 1.8: which Activity an 'update' token belongs to.
    activity: str | None = None
    # 2.8: the station an 'update' token's card belongs to (its attributes'
    # mac), so a station's updates reach only its own cards.
    # Any station id custom ingest stores (a hub's MAC, or an id like
    # "ST-00012345" passed through as-is): printable, bounded, and never
    # '|', which ingest refuses too. A MAC-only pattern answered 422 for
    # those stations and their cards missed every update (CodeRabbit,
    # PR #146).
    mac: str | None = Field(default=None, min_length=1, max_length=64,
                            pattern=r"^[\x21-\x7b\x7d\x7e]+$")


@app.post("/api/push/live-activity-token",
          dependencies=[Depends(require_shared_write)])
async def live_activity_token_register(body: LiveActivityTokenIn) -> JSONResponse:
    """Push-to-start token for the rain-start Live Activity (1.7, nowcast
    phase 2). The app re-posts whenever iOS rotates it; idempotent upsert,
    same lifecycle as /api/push/register."""
    if body.kind not in ("start", "update", "widgets"):
        raise HTTPException(status_code=400,
                            detail="kind must be 'start', 'update' or 'widgets'")
    activity = None
    if body.kind == "update":
        # 1.8: per-activity update tokens for the live-tracking Activities.
        if body.activity not in _LIVE_ACTIVITIES:
            raise HTTPException(
                status_code=400,
                detail="update tokens need activity "
                       + "|".join(_LIVE_ACTIVITIES))
        activity = body.activity
    elif body.kind == "widgets":
        # iOS 26 push-updated widgets: an extension-wide reload token, no
        # activity dimension.
        activity = None
    else:
        # Push-to-start tokens are APP-WIDE — one per device, every
        # attributes type hands the app the same token, so the activity
        # label here is observability only (the lookup ignores it for
        # starts; see db.list_live_activity_tokens, proven live
        # 2026-08-27). "morning" joined in 1.9.
        if body.activity is not None and body.activity not in (
                _LIVE_ACTIVITIES + ("morning",)):
            raise HTTPException(status_code=400, detail="unknown activity")
        activity = body.activity or "rain"
    env = body.env if body.env in ("sandbox", "production") else None
    mac = None
    if body.kind == "update" and body.mac:
        mac = format_mac(body.mac)
    await db.register_live_activity_token(body.token, body.kind, env,
                                          activity=activity, mac=mac)
    return JSONResponse({"ok": True})


# Shown back by an ALLOW-list (round-three review, SEC info): a field that
# is not named here is treated as a secret whatever it is called, so a
# future `token` or `secret` field cannot leak by default.
_SHARE_SHOWN = {"station_id", "wid", "station"}
_SHARE_FIELDS = {
    "pwsweather": ("station_id", "api_key"),
    # Windy's 2026 API wants the station's own id and password; api_key and
    # station index are the legacy account key, still merged and honoured
    # until Windy retires that path.
    "windy": ("station_id", "password", "api_key", "station"),
    "weathercloud": ("wid", "key"),
    "cwop": ("station_id",),
    # 2.4 item 8. Each one's own two names, and only `station_id` is ever
    # shown back: WOW's key is a six digit PIN and AWEKAS's is an account
    # password, which are exactly the kind of thing the allow-list above
    # exists to keep out of a GET.
    "wow": ("station_id", "api_key"),
    "awekas": ("station_id", "api_key"),
    "openweathermap": ("station_id", "api_key"),
}


@app.get("/api/sharing", dependencies=[Depends(require_write_token)])
async def sharing_status() -> JSONResponse:
    """1.8 upload fan-out: per-target enabled + health. Credentials are
    write-only — the response says whether each is SET, never its value
    (the integrations-sheet rule)."""
    from . import share_targets as st
    out = {}
    for t in st.TARGETS:
        cfg = await st.get_config(t)
        status = await st.get_status(t)
        out[t] = {
            "enabled": bool(cfg.get("enabled")),
            "fields": {f: bool((str(cfg.get(f) or "")).strip())
                       for f in _SHARE_FIELDS[t]},
            "last_ok_ms": status.get("last_ok_ms"),
            "last_error": status.get("last_error"),
            "last_error_ms": status.get("last_error_ms"),
            "interval_min": st.interval_min(t, cfg),
            "min_interval_min": st.MIN_INTERVAL_MIN[t],
            "mac": cfg.get("mac"),
            # The non-secret settings, shown back so the sheet reads as
            # filled in; secrets stay write-only (Volney, 2026-09-06).
            "values": {f: str(cfg.get(f)) for f in _SHARE_FIELDS[t]
                       if f in _SHARE_SHOWN and cfg.get(f) not in (None, "")},
        }
    # Weather Underground is forwarded per station (its own page), but the
    # networks list shows it beside the four, and "sent 3 minutes ago"
    # belongs there too (Doren, 2026-09-06: "is there a notation of a
    # successful send for WU?"). One summary row: on if any station
    # forwards, the newest acceptance, the newest error.
    from . import wu_upload
    wu = {"enabled": False, "fields": {}, "last_ok_ms": None,
          "last_error": None, "last_error_ms": None}
    for assoc in await db.list_wu_stations():
        if not assoc["upload_enabled"]:
            continue
        wu["enabled"] = True
        stats = wu_upload.stats(assoc["mac"])
        ok = stats.get("last_ok_ms")
        if ok is not None and (wu["last_ok_ms"] is None or ok > wu["last_ok_ms"]):
            wu["last_ok_ms"] = ok
        if stats.get("last_error") and wu["last_error"] is None:
            wu["last_error"] = stats["last_error"]
    out["wu"] = wu
    return JSONResponse(out)


class SharePut(BaseModel):
    enabled: bool | None = None
    station_id: str | None = Field(default=None, max_length=64)
    api_key: str | None = Field(default=None, max_length=128)
    # -1 = clear (R8 S2): an int field can never arrive as the "" the
    # merge loop treats as clear, so a set station index was un-removable.
    station: int | None = Field(default=None, ge=-1, le=255)
    wid: str | None = Field(default=None, max_length=64)
    key: str | None = Field(default=None, max_length=128)
    password: str | None = Field(default=None, max_length=128)
    # Minutes between sends; clamped to the network's floor server-side.
    # -1 clears the setting (back to the network's default), like `station`.
    interval_min: int | None = Field(default=None, ge=-1, le=60)
    # Which station this network publishes; "" = the first weather station.
    mac: str | None = Field(default=None, max_length=32)


@app.put("/api/sharing/{target}", dependencies=[Depends(require_write_token)])
async def sharing_put(target: str, body: SharePut) -> JSONResponse:
    """Merge-per-field like the integrations PUT: omitted = unchanged,
    "" clears. Enabling with missing credentials is refused loudly —
    a target that can only fail is worse than one that is off."""
    from . import share_targets as st
    if target not in st.TARGETS:
        raise HTTPException(status_code=404, detail="unknown target")
    cfg = await st.get_config(target)
    for f in _SHARE_FIELDS[target]:
        v = getattr(body, f, None)
        if v is not None:
            if f == "station" and v == -1:
                cfg.pop(f, None)
                continue
            sv = str(v).strip()
            if sv:
                cfg[f] = v if f == "station" else sv
            else:
                cfg.pop(f, None)
    if body.mac is not None:
        if body.mac.strip():
            norm = format_mac(body.mac)
            # Both sides through format_mac, and the matched row's own
            # key is what is saved (see get_lightning_strikes).
            device = next((d for d in await db.list_devices()
                           if format_mac(str(d.get("mac") or "")) == norm), None)
            if device is None:
                raise HTTPException(status_code=400,
                                    detail=f"{norm} is not a station this server knows")
            if db.is_air_monitor_device(device):
                raise HTTPException(status_code=400,
                                    detail="an air monitor's readings are not outdoor "
                                           "weather; pick a weather station")
            cfg["mac"] = device["mac"]
        else:
            cfg.pop("mac", None)
    if body.interval_min is not None:
        if body.interval_min == -1:
            cfg.pop("interval_min", None)
        elif body.interval_min == 0:
            raise HTTPException(status_code=422, detail="interval_min must be 1..60, or -1 to clear")
        else:
            cfg["interval_min"] = max(st.MIN_INTERVAL_MIN[target],
                                      min(st.MAX_INTERVAL_MIN, int(body.interval_min)))
    if body.enabled is not None:
        if body.enabled:
            if target == "windy":
                # Either credential shape enables: id + password (2026
                # API) or the legacy account key.
                missing = ([] if st.windy_is_v2(cfg) or str(cfg.get("api_key") or "").strip()
                           else ["station_id", "password"])
            else:
                missing = [f for f in _SHARE_FIELDS[target]
                           if f != "station" and not str(cfg.get(f) or "").strip()]
            if missing:
                raise HTTPException(
                    status_code=400,
                    detail=f"missing credentials: {', '.join(missing)}")
        cfg["enabled"] = body.enabled
    await st.set_config(target, cfg)
    return JSONResponse({"ok": True, "enabled": bool(cfg.get("enabled"))})


# Save-and-verify sends per target: one every SHARE_TEST_EVERY_S, so a
# held-down button cannot hammer a network that feeds NOAA (round-three
# review SEC-G6). Reset per test in conftest.
_SHARE_TEST_LAST: dict[str, float] = {}
SHARE_TEST_EVERY_S = 30.0


@app.post("/api/sharing/{target}/test", dependencies=[Depends(require_write_token)])
async def sharing_test(target: str) -> JSONResponse:
    """Send one report now and say what the network answered (the Save
    and verify button). Cadence is ignored for this one send; the
    staleness gate is not (a dead station's last reading is never
    "verified" onto a network); the status row is stamped so the list
    agrees with the sheet."""
    from . import share_targets as st
    if target not in st.TARGETS:
        raise HTTPException(status_code=404, detail="unknown target")
    cfg = await st.get_config(target)
    if not cfg.get("enabled"):
        raise HTTPException(status_code=400, detail="turn the upload on first")
    now_mono = time.monotonic()
    if now_mono - _SHARE_TEST_LAST.get(target, -1e9) < SHARE_TEST_EVERY_S:
        raise HTTPException(status_code=429,
                            detail=f"one verify per {int(SHARE_TEST_EVERY_S)} s per network")
    _SHARE_TEST_LAST[target] = now_mono
    devices = await db.list_devices()
    result = await st.send_once(target, devices, int(time.time() * 1000))
    return JSONResponse(result)


class WebhookIn(BaseModel):
    url: str = Field(min_length=12, max_length=500)


@app.post("/api/webhooks", dependencies=[Depends(require_write_token)])
async def webhook_create(body: WebhookIn) -> JSONResponse:
    """1.8 outbound webhooks. The secret is returned ONCE, at creation —
    the row never reveals it again (same one-shot rule as tokens)."""
    from . import webhooks as wh
    try:
        # Threadpool: the validator resolves DNS (socket.getaddrinfo, a
        # blocking call with no timeout) — on the event loop it would stall
        # every request behind a slow resolver (CodeRabbit, PR #32).
        # Starlette's pool, NOT asyncio.to_thread: the default executor's
        # worker outlives the TestClient loop and interpreter shutdown then
        # joins it forever — the suite hung at exit ~half the time.
        from starlette.concurrency import run_in_threadpool
        await run_in_threadpool(wh.validate_webhook_url, body.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    row = await db.create_webhook(body.url)
    return JSONResponse(row)


class WebhookPatch(BaseModel):
    enabled: bool


@app.patch("/api/webhooks/{hook_id}",
           dependencies=[Depends(require_write_token)])
async def webhook_patch(hook_id: str, body: WebhookPatch) -> JSONResponse:
    if not await db.set_webhook_enabled(hook_id, body.enabled):
        raise HTTPException(status_code=404, detail="webhook not found")
    return JSONResponse({"ok": True, "id": hook_id, "enabled": body.enabled})


@app.get("/api/webhooks", dependencies=[Depends(require_write_token)])
async def webhook_list() -> JSONResponse:
    rows = await db.list_webhooks()
    return JSONResponse({"webhooks": [
        {"id": r["id"], "url": r["url"], "enabled": bool(r["enabled"]),
         "created_ms": r["created_ms"], "last_ok_ms": r["last_ok_ms"],
         "last_error": r["last_error"]} for r in rows]})


@app.delete("/api/webhooks/{wid}", dependencies=[Depends(require_write_token)])
async def webhook_delete(wid: str) -> JSONResponse:
    if not await db.delete_webhook(wid):
        raise HTTPException(status_code=404, detail="unknown webhook")
    return JSONResponse({"ok": True})


class StormWatchStartIn(BaseModel):
    mac: str = Field(min_length=1, max_length=64)


@app.post("/api/storm/watch/start",
          dependencies=[Depends(require_shared_write)])
async def storm_watch_start(body: StormWatchStartIn) -> JSONResponse:
    """1.8 Storm Watch manual trigger (Volney: light onset sits below the
    rain threshold exactly when you're watching the sky). Opens a real
    storm episode at NOW — the summary covers from this mark, the Live
    Activity starts on the next monitor tick, and the normal quiet-window
    machinery closes it (a false alarm self-cleans as a silent close)."""
    devices = await db.list_devices()
    device = next((d for d in devices if d["mac"] == body.mac), None)
    if device is None:
        raise HTTPException(status_code=404, detail="unknown device")
    # Global toggle first: with storm summaries off, on_open_tick and the
    # summary checker both no-op — the endpoint would 200, open an episode,
    # and nothing would ever start or close it (R7 watch finding 6).
    from .alerts import effective_config
    if not (await effective_config()).storm_summary:
        raise HTTPException(
            status_code=409,
            detail="storm summaries are turned off — enable them under "
                   "Alerts & Notifications first")
    # Honor the per-station opt-out: a station whose storm summaries are
    # switched off must not be startable by hand either — the summary and
    # Live Activity machinery would run for a station the user silenced
    # (CodeRabbit, PR #32).
    prefs = await db.get_device_alert_prefs()
    if (prefs.get(body.mac) or {}).get("storm_summary") is False:
        raise HTTPException(
            status_code=409,
            detail="storm summaries are turned off for this station")
    from . import storm_watch
    res = await storm_watch.manual_start(body.mac, device)
    return JSONResponse(res)


class PushRelayIn(BaseModel):
    # Both optional: omit a field to leave it unchanged, send "" to clear it.
    relay_url: str | None = None
    relay_token: str | None = None


def _validate_relay_url(url: str) -> None:
    """Reject relay URLs that could be used to exfiltrate APNs device tokens
    via SSRF (reviewer P3). https only; refuse loopback/private/link-local IP
    literals. Hostnames pass through — DNS-rebinding mitigation belongs at the
    egress layer, not here."""
    import ipaddress
    from urllib.parse import urlparse
    try:
        u = urlparse(url)
    except Exception:
        raise HTTPException(status_code=400, detail="relay_url is not a valid URL")
    if u.scheme != "https":
        raise HTTPException(status_code=400, detail="relay_url must be https://")
    host = (u.hostname or "").lower()
    if not host:
        raise HTTPException(status_code=400, detail="relay_url is missing a host")
    if host in ("localhost", "ip6-localhost", "broadcasthost"):
        raise HTTPException(status_code=400,
                            detail="relay_url cannot point at a local address")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return                                    # hostname (not an IP) → OK
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        raise HTTPException(status_code=400,
                            detail="relay_url cannot point at a private/local address")


@app.get("/api/push/relay", dependencies=[Depends(require_token)])
async def get_push_relay() -> JSONResponse:
    """Report the app-managed relay config. The token is WRITE-ONLY — never
    returned; only whether one is set + the effective enabled state."""
    from .apns import effective_relay
    cfg = await db.get_push_relay() or {}
    url, token = await effective_relay()
    return JSONResponse({"relay_url": cfg.get("url"),
                         "relay_token_set": bool(cfg.get("token")),
                         "relay_configured": bool(url and token)})


@app.put("/api/push/relay", dependencies=[Depends(require_write_token)])
async def put_push_relay(body: PushRelayIn) -> JSONResponse:
    """The iOS app stores the relay token it obtained (via App Attest against
    the relay) here so this backend can push through the relay. Write-only
    token, same pattern as SMTP creds."""
    cur = await db.get_push_relay() or {}
    url = cur.get("url")
    if body.relay_url is not None:
        if body.relay_url:
            _validate_relay_url(body.relay_url)
        url = body.relay_url or None
    token = cur.get("token")
    if body.relay_token is not None:
        token = body.relay_token or None
    await db.set_push_relay(url, token)
    return JSONResponse({"ok": True, "relay_url": url,
                         "relay_configured": bool(url and token)})


# ───────────────────────── threshold alert rules ─────────────────────────

class AlertRuleIn(BaseModel):
    field: str
    comparator: str
    threshold: float
    target_mac: str | None = None     # None = any device
    severity: str = "minor"           # minor | standard | major | urgent (major 1.9)
    # 2.3: a line the owner types, appended to the push ("Park the 115H").
    note: str | None = Field(default=None, max_length=400)
    # 2.9: a season, two "MM-DD" days that repeat every year (inclusive,
    # the server's local day). Both or neither; neither = all year.
    season_start: str | None = Field(default=None, max_length=5)
    season_end: str | None = Field(default=None, max_length=5)


def _rule_season(start: str | None, end: str | None) -> tuple[str | None, str | None] | None:
    """The season a rule body asks for. None = the body does not mention
    one; (None, None) = all year (both sent empty); otherwise two valid
    days. Half a season, or a day that is not on the calendar, is a 400:
    storing it as "all year" would make a rule loud that was meant quiet."""
    from . import rule_season
    if start is None and end is None:
        return None
    # Both EMPTY, not one empty and one missing: half a pair is the 400
    # below, never "all year" (CodeRabbit, PR #173: a PATCH carrying only
    # season_start "" cleared an April to October rule).
    if start == "" and end == "":
        return (None, None)
    s, e = rule_season.clean_day(start), rule_season.clean_day(end)
    if s is None or e is None:
        raise HTTPException(
            status_code=400,
            detail="a season needs season_start and season_end as MM-DD "
                   "(both empty for all year)")
    return (s, e)


@app.get("/api/alerts/rules", dependencies=[Depends(require_token)])
async def list_rules() -> JSONResponse:
    return JSONResponse(await db.list_alert_rules())


@app.post("/api/alerts/rules", dependencies=[Depends(require_shared_write)])
async def create_rule(body: AlertRuleIn) -> JSONResponse:
    from .alerts import THRESHOLD_FIELDS, THRESHOLD_COMPARATORS
    if body.field not in THRESHOLD_FIELDS:
        raise HTTPException(status_code=400,
                            detail=f"unknown field {body.field!r}; allowed: {sorted(THRESHOLD_FIELDS)}")
    if body.comparator not in THRESHOLD_COMPARATORS:
        raise HTTPException(status_code=400,
                            detail=f"comparator must be one of {sorted(THRESHOLD_COMPARATORS)}")
    # R6: same guard PATCH has. Starlette's JSON parser accepts the
    # non-standard Infinity/NaN literals and pydantic's float admits them;
    # an Infinity threshold STORED (sqlite keeps inf as REAL) and then
    # 500'd every GET /api/alerts/rules forever — JSONResponse serializes
    # with allow_nan=False, and the list is the only way to learn the id
    # to delete. One bad authenticated request bricked the alerts screen.
    if not math.isfinite(body.threshold):
        raise HTTPException(status_code=400,
                            detail="threshold must be a finite number")
    from .alerts import RULE_SEVERITIES
    if body.severity not in RULE_SEVERITIES:
        raise HTTPException(status_code=400,
                            detail=f"severity must be one of {list(RULE_SEVERITIES)}")
    from .alerts import clean_rule_note
    mac = format_mac(body.target_mac) if body.target_mac else None
    season = _rule_season(body.season_start, body.season_end) or (None, None)
    rule = await db.create_alert_rule(mac, body.field, body.comparator,
                                      body.threshold, severity=body.severity,
                                      note=clean_rule_note(body.note),
                                      season_start=season[0],
                                      season_end=season[1])
    return JSONResponse(rule)


class AlertRulePatch(BaseModel):
    # All optional (1.7): omit = leave unchanged. Pre-1.7 clients that send
    # only {"enabled": …} keep working; a 1.7 app editing a rule sends
    # threshold and/or target_mac ("" = back to all devices).
    enabled: bool | None = None
    threshold: float | None = None
    target_mac: str | None = None
    severity: str | None = None       # minor | standard | major | urgent (major 1.9)
    note: str | None = Field(default=None, max_length=400)   # "" clears (2.3)
    # 2.9: send both to set a season, both "" for all year, neither to
    # leave it alone.
    season_start: str | None = Field(default=None, max_length=5)
    season_end: str | None = Field(default=None, max_length=5)


@app.get("/api/alerts/rules/overlaps", dependencies=[Depends(require_token)])
async def get_rule_overlaps() -> JSONResponse:
    """Rules the alert history shows firing alongside a matching built-in
    watch (2.5, C5), so the apps can offer to retire them. Suggests only;
    turning a rule off is the ordinary PATCH."""
    from . import rule_overlap
    return JSONResponse({"overlaps": await rule_overlap.find(int(time.time() * 1000))})


@app.patch("/api/alerts/rules/{rule_id}", dependencies=[Depends(require_shared_write)])
async def patch_rule(rule_id: int, body: AlertRulePatch) -> JSONResponse:
    import math
    if body.threshold is not None and not math.isfinite(body.threshold):
        raise HTTPException(status_code=400, detail="threshold must be finite")
    if body.severity is not None:
        from .alerts import RULE_SEVERITIES
        if body.severity not in RULE_SEVERITIES:
            raise HTTPException(status_code=400,
                                detail=f"severity must be one of {list(RULE_SEVERITIES)}")
    season = _rule_season(body.season_start, body.season_end)
    set_target = body.target_mac is not None
    tgt = (format_mac(body.target_mac)
           if set_target and body.target_mac != "" else None)
    from .alerts import clean_rule_note
    rule = await db.update_alert_rule(rule_id, enabled=body.enabled,
                                      threshold=body.threshold,
                                      target_mac=tgt, set_target=set_target,
                                      severity=body.severity,
                                      note=clean_rule_note(body.note),
                                      set_note=body.note is not None,
                                      season=season)
    if rule is None:
        raise HTTPException(status_code=404, detail="rule not found")
    return JSONResponse(rule)


@app.delete("/api/alerts/rules/{rule_id}", dependencies=[Depends(require_shared_write)])
async def delete_rule(rule_id: int) -> JSONResponse:
    if not await db.delete_alert_rule(rule_id):
        raise HTTPException(status_code=404, detail="rule not found")
    return JSONResponse({"ok": True, "deleted": rule_id})


@app.delete("/api/devices/{mac}", dependencies=[Depends(require_write_token)])
async def delete_device(mac: str) -> JSONResponse:
    """Remove a device + all its observations + alert state. Useful after
    retiring a source (e.g. you stopped polling a cloud feed) so a stale
    device doesn't sit on the dashboard. Returns a count summary."""
    m = format_mac(mac)
    counts = await db.delete_device(m)
    if counts["devices"] == 0:
        raise HTTPException(status_code=404, detail="device not found")
    # The per-station caches go with it (R25-10): a MAC re-added within the
    # hour must not be served the deleted station's strip or checks.
    _ARRIVAL_CACHE.pop(m, None)
    for key in [k for k in _SENSOR_HEALTH_CACHE if k[0] == m]:
        _SENSOR_HEALTH_CACHE.pop(key, None)
    readings.forget_records(m)
    # And the older per-station caches (Greptile, PR #50): a MAC re-added
    # before they expired showed the deleted station's count and rain. The
    # db-side rain caches are evicted by db.delete_device itself (2.6).
    readings.forget_counts(m)
    return JSONResponse({"ok": True, "deleted_mac": format_mac(mac), **counts})


@app.get("/api/devices/{mac}/current", dependencies=[Depends(require_token)])
async def get_current(
    mac: str,
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    # Read-side MAC normalization: storage keys are the uppercase colonized
    # form. Write endpoints already normalize; without the same here a
    # lowercase/compact MAC from a script 404s while the uppercase works.
    mac = format_mac(mac)
    obs = await db.latest_observation(mac)
    if not obs:
        raise HTTPException(status_code=404, detail="no data for device")
    await readings.fill_rain_periods(mac, obs)
    if _is_limited_read(authorization):
        obs = readings.strip_observation_pii(obs)
    return JSONResponse(obs)


class CalibrationIn(BaseModel):
    """A station's corrections, replaced wholesale. An empty object
    clears them, which is the only way to undo one and has to be
    possible."""
    calibration: dict[str, float] = Field(default_factory=dict, max_length=64)


@app.get("/api/devices/{mac}/calibration",
         dependencies=[Depends(require_token)])
async def get_calibration(mac: str) -> JSONResponse:
    """What this station's readings are being corrected by (2.4 item 7).

    The catalogue rides along so an app never keeps its own copy of which
    fields can be corrected or by how much.
    """
    from . import calibration as _cal
    formatted = format_mac(mac)
    table = await db.get_calibration(formatted)
    return JSONResponse({
        "mac": formatted,
        "calibration": table,
        "applied": [_cal.describe(f, v) for f, v in sorted(table.items())],
        "fields": [{"field": f, "kind": kind} for f, kind
                   in sorted(_cal.CALIBRATABLE.items())],
        "offset_limit": _cal.OFFSET_LIMIT,
        "scale_range": [_cal.SCALE_MIN, _cal.SCALE_MAX],
        # Said out loud on the route itself, because it is the one thing
        # about this feature somebody can be surprised by.
        "note": ("Corrections apply to readings from now on. History "
                 "already stored keeps the numbers it was stored with."),
    })


@app.put("/api/devices/{mac}/calibration",
         dependencies=[Depends(require_write_token)])
async def put_calibration(mac: str, body: CalibrationIn) -> JSONResponse:
    from . import calibration as _cal
    formatted = format_mac(mac)
    # A field nobody can correct, or a correction out of bounds, is a 400
    # rather than a silent drop: a typo that quietly does nothing is
    # worse than one that says so.
    bad = []
    for field, value in body.calibration.items():
        kind = _cal.CALIBRATABLE.get(field)
        if kind is None:
            bad.append(f"{field} is not a correctable reading")
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            bad.append(f"{field} is not a number")
            continue
        if kind == "offset" and abs(v) > _cal.OFFSET_LIMIT:
            bad.append(f"{field} offset must be within "
                       f"±{_cal.OFFSET_LIMIT:g}")
        elif kind == "scale" and not (_cal.SCALE_MIN <= v <= _cal.SCALE_MAX):
            bad.append(f"{field} scale must be between {_cal.SCALE_MIN:g} "
                       f"and {_cal.SCALE_MAX:g}")
    if bad:
        raise HTTPException(status_code=400, detail="; ".join(bad))
    if not await db.set_calibration(formatted, body.calibration):
        raise HTTPException(status_code=404, detail=f"unknown device {formatted}")
    await _logbook_changed()            # 2.7: the save may have logged
    table = await db.get_calibration(formatted)
    return JSONResponse({"ok": True, "mac": formatted, "calibration": table,
                         "applied": [_cal.describe(f, v)
                                     for f, v in sorted(table.items())]})


# ── Station logbook (2.7, app/logbook.py, docs/2.7/LOGBOOK.md) ──────────
# Why a chart jumps: per-station notes the apps draw as markers. Reads on
# require_token like every chart read (a guest's charts get the markers);
# writes on the write-share tier, beside the location and name editors in
# station settings (a write link may annotate the station it may relocate,
# and every such write is audited). Automatic entries are written by
# db.set_calibration and db.set_device_location, not here.

class LogbookEntryIn(BaseModel):
    # The model bounds the body; the 280-character rule is logbook.clean_note
    # (a 400 that says so), so a long note is refused, never cut.
    note: str = Field(max_length=10_000)
    ts_ms: int | None = None              # default: now
    field: str | None = Field(default=None, max_length=64)


class LogbookEntryPatch(BaseModel):
    note: str | None = Field(default=None, max_length=10_000)
    ts_ms: int | None = None
    field: str | None = Field(default=None, max_length=64)


async def _logbook_station(mac: str) -> str:
    from . import logbook
    m = format_mac(mac)
    if not await logbook.device_known(m):
        raise HTTPException(status_code=404, detail="no such device")
    return m


async def _logbook_changed() -> None:
    """The public history page shows the logbook when its owner turned
    that on; a cached copy must not keep a deleted note up for ten
    minutes (the publish_policy generation, F26-01)."""
    from . import logbook, publish_policy as _pp
    if await logbook.public_enabled():
        _pp.bump()


def _logbook_window(start_ms: int | None, end_ms: int | None) -> None:
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        raise HTTPException(status_code=400,
                            detail="start_ms must not be after end_ms")


@app.get("/api/devices/{mac}/logbook", dependencies=[Depends(require_token)])
async def get_logbook(mac: str,
                      start_ms: int | None = Query(None, ge=0),
                      end_ms: int | None = Query(None, ge=0)) -> JSONResponse:
    from . import logbook
    m = await _logbook_station(mac)
    _logbook_window(start_ms, end_ms)
    return JSONResponse({"mac": m,
                         "entries": await logbook.list_entries(m, start_ms, end_ms),
                         "note_max": logbook.NOTE_MAX,
                         "entries_max": logbook.ENTRIES_MAX})


@app.get("/api/devices/{mac}/logbook.csv", dependencies=[Depends(require_token)])
async def get_logbook_csv(mac: str,
                          start_ms: int | None = Query(None, ge=0),
                          end_ms: int | None = Query(None, ge=0)) -> Response:
    from . import logbook
    m = await _logbook_station(mac)
    _logbook_window(start_ms, end_ms)
    entries = await logbook.list_entries(m, start_ms, end_ms)
    # Quoted Content-Disposition: strip anything that could escape the
    # quotes, as export.csv does (CodeRabbit, PR #32).
    compact = re.sub(r"[^A-Za-z0-9_-]", "", m.replace(":", ""))[:32]
    return Response(logbook.csv_text(entries), media_type="text/csv",
                    headers={"Content-Disposition":
                             f'attachment; filename="logbook-{compact}.csv"'})


@app.post("/api/devices/{mac}/logbook",
          dependencies=[Depends(require_shared_write)])
async def create_logbook_entry(mac: str, body: LogbookEntryIn) -> JSONResponse:
    from . import logbook
    m = await _logbook_station(mac)
    now = int(time.time() * 1000)
    try:
        note = logbook.clean_note(body.note)
        ts = logbook.check_ts(body.ts_ms if body.ts_ms is not None else now, now)
        field = logbook.check_field(body.field)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        entry = await logbook.create(m, note, ts, field, now)
    except logbook.Full:
        raise HTTPException(status_code=409,
                            detail=f"this station's logbook is full "
                                   f"({logbook.ENTRIES_MAX} entries); "
                                   "delete some to add more")
    await _logbook_changed()
    return JSONResponse(entry)


@app.patch("/api/devices/{mac}/logbook/{entry_id}",
           dependencies=[Depends(require_shared_write)])
async def edit_logbook_entry(mac: str, entry_id: int,
                             body: LogbookEntryPatch) -> JSONResponse:
    """Partial: only the keys sent change. `field` null or "" clears it;
    `note` and `ts_ms` cannot be cleared."""
    from . import logbook
    m = await _logbook_station(mac)
    current = await logbook.get(m, entry_id)
    if current is None:
        raise HTTPException(status_code=404, detail="no such logbook entry")
    if current["source"] != "user":
        raise HTTPException(status_code=409,
                            detail="an automatic entry records what the "
                                   "server changed and cannot be edited; "
                                   "add a note of your own beside it")
    sent = body.model_fields_set
    if not sent:
        raise HTTPException(status_code=400, detail="nothing to change")
    now = int(time.time() * 1000)
    changes: dict[str, Any] = {}
    try:
        if "note" in sent:
            changes["note"] = logbook.clean_note(body.note)
        if "ts_ms" in sent:
            if body.ts_ms is None:
                raise ValueError("ts_ms cannot be cleared")
            changes["ts_ms"] = logbook.check_ts(body.ts_ms, now)
        if "field" in sent:
            changes["field"] = logbook.check_field(body.field)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    entry = await logbook.update(m, entry_id, changes, now)
    if entry is None:                       # deleted in between
        raise HTTPException(status_code=404, detail="no such logbook entry")
    await _logbook_changed()
    return JSONResponse(entry)


@app.delete("/api/devices/{mac}/logbook/{entry_id}",
            dependencies=[Depends(require_shared_write)])
async def delete_logbook_entry(mac: str, entry_id: int) -> JSONResponse:
    from . import logbook
    m = await _logbook_station(mac)
    if not await logbook.delete(m, entry_id):
        raise HTTPException(status_code=404, detail="no such logbook entry")
    await _logbook_changed()
    return JSONResponse({"ok": True, "deleted": entry_id})


@app.get("/api/devices/{mac}/derived", dependencies=[Depends(require_token)])
async def get_derived(mac: str) -> JSONResponse:
    """Derived metrics from the latest observation (1.8, Pillar C): wet
    bulb, Delta-T, frost point, fire-weather indices, density altitude,
    the WMO pressure tendency, and what the barometer thinks (Zambretti).
    Fields appear only when their inputs exist — absent is not zero."""
    from . import derived
    mac = format_mac(mac)
    obs = await db.latest_observation(mac)
    if not obs:
        raise HTTPException(status_code=404, detail="no data for device")

    def n(key):
        v = obs.get(key)
        try:
            f = float(v)
            return f if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    t, rh = n("tempf"), n("humidity")
    out: dict[str, Any] = {}

    def put(key, v, digits=1):
        if v is not None:
            out[key] = round(v, digits)

    # ── 2.4 item 6 ────────────────────────────────────────────────
    # Instantaneous first, from the reading already in hand.
    put("vapourPressureDeficitKpa",
        derived.vapour_pressure_deficit_kpa(t, rh), 2)
    put("humidex", derived.humidex(t, rh))
    put("apparentTemperatureF",
        derived.apparent_temperature_f(t, rh, n("windspeedmph")))
    aqi = derived.aqi_pm25(n("pm25"))
    if aqi is not None:
        # The EPA's breakpoints are defined on a 24 HOUR average and this
        # is one reading, which is what every consumer monitor shows and
        # is NOT what the EPA publishes. The window is named so whatever
        # draws it cannot quietly imply otherwise.
        out["aqiPm25"] = {"aqi": aqi[0], "category": aqi[1],
                          "window": "instant"}
    put("wetBulbF", derived.wet_bulb_f(t, rh))
    put("deltaTC", derived.delta_t_c(t, rh))
    put("frostPointF", derived.frost_point_f(t, rh))
    put("fosbergFwi", derived.fosberg_fwi(t, rh, n("windspeedmph")), 0)
    put("chandlerBurningIndex", derived.chandler_burning_index(t, rh), 0)
    dew = n("dewPoint") if obs.get("dewPoint") is not None \
        else derived.dew_point_f(t, rh)
    put("densityAltitudeFt",
        derived.density_altitude_ft(t, dew, n("baromabsin")), 0)
    # Fair weather cumulus only, which is why the key says what it is
    # rather than calling itself "cloud height".
    put("cumulusBaseFt", derived.cloud_base_ft(t, dew), 0)

    # Barometer story: 3h tendency + Zambretti from sea-level pressure.
    slp = n("baromrelin")
    obs_ms = obs.get("dateutc")
    if slp is not None and isinstance(obs_ms, (int, float)):
        # Freshness floor (R7 R4): a "3h" tendency whose anchor predates a
        # multi-hour outage is mislabeled and feeds Zambretti garbage.
        past = await db.value_at_or_before(mac, "baromrelin",
                                           int(obs_ms) - 3 * 3_600_000,
                                           max_age_ms=3 * 3_600_000)
        if past is not None:
            delta = slp - past
            tend = derived.pressure_tendency_code(delta)
            if tend is not None:
                code, word = tend
                out["pressureTendency"] = {
                    "code": code, "word": word,
                    "delta3hInHg": round(delta, 3),
                }
                says = derived.zambretti(slp * 33.8639, word)
                if says is not None:
                    out["barometerSays"] = says

    # ── the ones that accumulate (2.4 item 6) ─────────────────────────
    #
    # Wind run, sunshine, chill hours and evapotranspiration are not
    # readings, they are the day so far added up. Computed from TODAY in
    # the station's own zone, from the raw window so the numbers are the
    # station's own samples rather than an average of averages.
    #
    # Every one of them is omitted rather than reported as zero when the
    # sensor it needs is absent: a station with no solar head has no
    # sunshine hours, which is not the same as a day with no sun.
    try:
        await _accumulated_today(mac, obs, out)
    except Exception:
        log.exception("accumulated derived metrics failed for %s", mac)
    return JSONResponse(out)


async def _accumulated_today(mac: str, obs: dict[str, Any],
                             out: dict[str, Any]) -> None:
    from datetime import datetime as _dt
    # Bound HERE, like get_derived binds it: this function is module
    # level and never had it, so the first reference raised NameError,
    # the caller's except swallowed it, and windRunMiToday, chillHours-
    # Today, sunshineHoursToday and evapotranspirationInToday never
    # appeared for any station while the route answered 200. The test
    # only checked that keys were ABSENT for a station without the
    # sensor, which a broken function also satisfies (CodeRabbit, PR #40).
    from . import derived
    tz = settings.tz
    now_ms = int(time.time() * 1000)
    local = _dt.fromtimestamp(now_ms / 1000, tz)
    midnight = int(local.replace(hour=0, minute=0, second=0,
                                 microsecond=0).timestamp() * 1000)
    # RAW rows, paged, the way changes.assemble reads its window:
    # db.history buckets any window over six hours into 1-minute
    # averages keyed `dateutc` rather than `dateutc_ms`, so from 06:00 on
    # every accumulation below found nothing to sum (CodeRabbit, PR #40,
    # and the 2.4 review).
    # Paged to the end of the day (R24-04): a 20 000-row stop summed
    # twelve hours of two-second posts to 111 miles of a 120-mile run.
    rows = await db.observation_window(mac, midnight, now_ms)
    if not rows:
        return

    def num(row, key):
        v = row.get(key)
        try:
            f = float(v)
            return f if math.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    # Raw rows carry `dateutc_ms`; the bucketed history this read before
    # carried `dateutc`, and nothing here ever matched.
    winds = [(int(r["dateutc_ms"]), num(r, "windspeedmph")) for r in rows
             if r.get("dateutc_ms") is not None
             and num(r, "windspeedmph") is not None]
    run = derived.wind_run_mi(winds)
    if run is not None:
        out["windRunMiToday"] = round(run, 1)

    # Sunshine wants the sun's elevation for the sample's own moment.
    lat, lon = None, None
    device = next((d for d in await db.list_devices() if d["mac"] == mac), None)
    coords = (((device or {}).get("info") or {}).get("coords") or {}).get("coords") or {}
    try:
        lat, lon = float(coords.get("lat")), float(coords.get("lon"))
    except (TypeError, ValueError):
        lat = lon = None

    sunshine_ms = 0
    saw_solar = False
    chill = 0.0
    saw_chill = False
    previous_ms = None
    for row in rows:
        ts = row.get("dateutc_ms")
        if not isinstance(ts, (int, float)):
            continue
        ts = int(ts)
        gap_h = 0.0 if previous_ms is None else (ts - previous_ms) / 3_600_000
        previous_ms = ts
        if gap_h <= 0 or gap_h > 1.0:
            gap_h = 0.0

        temp = num(row, "tempf")
        if temp is not None and gap_h:
            hour = derived.chill_hours_utah(temp)
            if hour is not None:
                chill += hour * gap_h
                saw_chill = True

        solar = num(row, "solarradiation")
        if solar is not None and lat is not None and lon is not None:
            clear = derived.clear_sky_wm2(ts, lat, lon)
            lit = derived.is_sunshine(solar, clear)
            if lit is not None:
                saw_solar = True
                if lit and gap_h:
                    sunshine_ms += int(gap_h * 3_600_000)

    if saw_chill:
        out["chillHoursToday"] = round(chill, 1)
    if saw_solar:
        out["sunshineHoursToday"] = round(sunshine_ms / 3_600_000, 1)
    # Penman-Monteith over the same rows, through the one integration the
    # stored daily ET runs too (derived.evapotranspiration_over, 2.7), so
    # tonight's stored value for today is this row's last reading. Gated
    # on the location as it always was: ET needs the station's place.
    et = (derived.evapotranspiration_over(rows)
          if lat is not None and lon is not None else None)
    if et is not None:
        # A Davis console computes its own ET and that one wins where it
        # exists; this is the estimate for everybody else, and it says so.
        out["evapotranspirationInToday"] = round(et[0], 3)
        out["evapotranspirationSource"] = "penman-monteith"
@app.get("/api/devices/{mac}/export.csv",
         dependencies=[Depends(require_token)])
async def export_csv(mac: str, start_ms: int | None = None,
                     end_ms: int | None = None) -> StreamingResponse:
    """CSV export (1.8, Pillar B) — the non-negotiable data-ownership
    baseline: every stored column for a station over a date range,
    streamed so a decade of rows never has to fit in memory. Defaults to
    the last 30 days; empty cells are empty, never zero."""
    mac_n = format_mac(mac)
    now_ms = int(time.time() * 1000)
    end = int(end_ms) if end_ms is not None else now_ms
    start = int(start_ms) if start_ms is not None else end - 30 * 86_400_000
    if start >= end:
        raise HTTPException(status_code=400, detail="start_ms must precede end_ms")

    cols = await db.observation_columns()

    async def rows():
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["timestamp_utc"] + cols)
        yield buf.getvalue()
        cursor = start
        while True:
            batch = await db.observation_rows(mac_n, cursor, end, limit=5000)
            if not batch:
                break
            buf = _io.StringIO()
            w = _csv.writer(buf)
            for r in batch:
                ts = datetime.fromtimestamp(
                    r["dateutc_ms"] / 1000, tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                w.writerow([ts] + [
                    "" if r.get(c) is None else r[c] for c in cols])
            yield buf.getvalue()
            cursor = batch[-1]["dateutc_ms"] + 1

    # The filename lands in a quoted Content-Disposition header, and
    # _format_mac passes non-MAC input through unchanged — strip anything
    # that could escape the quotes (CodeRabbit, PR #32).
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", mac_n.replace(":", ""))[:32]
    fname = f"zasder-{safe_id}-{start}-{end}.csv"
    return StreamingResponse(rows(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{fname}"'})


@app.get("/api/devices/{mac}/history", dependencies=[Depends(require_token)])
async def get_history(
    mac: str,
    # 31 days + 1 h, not 30: Explore requests whole calendar months and July
    # is 744 hours — the 720 cap 422'd every 31-day month. The extra hour is
    # for a 31-day month spanning a DST fall-back transition (US November,
    # EU October), which is 745 ABSOLUTE hours; at exactly 744 the app's
    # whole-month request 422'd every year in those zones.
    hours: int = Query(24, ge=1, le=24 * 31 + 1),
    limit: int = Query(2000, ge=1, le=10_000),
    # Optional window END (epoch ms). Default = now, preserving the original
    # trailing-window behavior; the History/Explore browser passes a past
    # month's end to page through imported archives.
    end_ms: int | None = Query(None, ge=0),
) -> JSONResponse:
    mac = format_mac(mac)              # read-side key normalization
    end = end_ms if end_ms is not None else int(time.time() * 1000)
    start = end - hours * 3600 * 1000
    rows = await db.history(mac, start, end, limit=limit)
    return JSONResponse({"start": start, "end": end, "count": len(rows), "rows": rows})


# ───────────────────────── the shared station map (2.3) ─────────────────

class MapSharePut(BaseModel):
    enabled: bool | None = None
    mac: str | None = None                 # "" = the first weather station
    name_visible: bool | None = None
    # exact | area | city (09-14). No typed link: the only visit link is
    # the server's own public page, and only while that page is on.
    location_precision: str | None = None
    visit_public_page: bool | None = None
    # direct | id | none — how the map may reach this server from its pin.
    link_mode: str | None = None
    # 2.5 (C14): the owner's own point for "custom", within 100 miles of
    # the station's true one. Both or neither.
    custom_lat: float | None = None
    custom_lon: float | None = None


@app.get("/api/map", dependencies=[Depends(require_write_token)])
async def get_map_share() -> JSONResponse:
    """The owner's map switch, its status, and a preview of exactly what a
    stranger would see, so the choice is made with the beacon in view."""
    from . import map_beacon as mb, share_targets as st
    cfg = await mb.get_config()
    status = await mb.get_status()
    devices = await db.list_devices()
    station = st.station_for(cfg, devices)
    preview = None
    page_on = await mb.public_page_enabled()
    page_url = mb.public_page_url() if page_on else None
    if station is not None:
        preview = mb.build(server_id=await ensure_server_id(), station=station,
                           cfg=cfg, now_ms=int(time.time() * 1000),
                           visit_url=await mb.resolved_visit_url(cfg),
                           region=await mb.region_hint())
    return JSONResponse({
        "enabled": bool(cfg.get("enabled")),
        "mac": cfg.get("mac"),
        "name_visible": bool(cfg.get("name_visible")),
        "location_precision": mb.precision_of(cfg),
        "precisions": list(mb.PRECISIONS),
        # 2.5 (C14): the owner's placed point, when one is set, and the
        # city the gazetteer names for the shared station.
        "custom_lat": cfg.get("custom_lat"),
        "custom_lon": cfg.get("custom_lon"),
        "custom_max_km": mb.CUSTOM_MAX_KM,
        "city_label": (preview or {}).get("place") if mb.precision_of(cfg) == "city"
                      else _city_label(station),
        # The public page: whether it is on, its address if the server
        # can know it, and whether the owner chose to link it. The app
        # shows the link switch only when the page is on AND addressable.
        "public_page_enabled": page_on,
        "public_page_url": page_url,
        "visit_public_page": bool(cfg.get("visit_public_page")),
        # How the pin may reach this server, the id the directory assigned
        # for `id` mode, and the link it actually shows. The id arrives on
        # the directory's reply to a beacon, so it is None until the first
        # one lands.
        "link_mode": mb.link_mode_of(cfg),
        "link_modes": list(mb.LINK_MODES),
        "public_id": status.get("public_id"),
        "public_visit_url": status.get("visit"),
        "region_hint": await mb.region_hint(),
        "directory_url": mb.directory_url(),
        "fuzz_km": mb.FUZZ_KM,
        "city_km": mb.CITY_KM,
        "last_ok_ms": status.get("last_ok_ms"),
        "last_error": status.get("last_error"),
        "last_error_ms": status.get("last_error_ms"),
        "preview": preview,
        # The server's map signing key (public half) and whether a
        # rotation is still waiting for the directory's acknowledgement.
        "pubkey": mb.public_key_b64(await mb.ensure_key()),
        "rotation_pending": await mb.rotation_pending(),
        # F06: withdrawals the directory has not taken yet, retried from
        # the tick. PUT says so once in a sentence; this is the durable
        # state, so reopening the app still sees the old pin may stand.
        "pending_withdraw": [p["mac"] for p in await mb.pending_withdrawals()
                             if isinstance(p.get("mac"), str)],
    })


def _city_label(station: dict[str, Any] | None) -> str | None:
    """The gazetteer's name for where a station is, for the picker's
    "City (Chandler, AZ)" row whatever precision is chosen."""
    from . import map_beacon as mb
    from .share_targets import _coords
    c = _coords(station) if station else None
    hit = mb.nearest_place(c[0], c[1]) if c else None
    return hit["label"] if hit else None


# Serializes PUT /api/map (R23): the handler reads the config, awaits
# the device list, then writes the whole dict back, so two overlapping
# partial updates lost whichever field the earlier one set. Lazy, and
# reset per test, like the public dashboard's build lock.
_MAP_CFG_LOCK: asyncio.Lock | None = None


@app.put("/api/map", dependencies=[Depends(require_write_token)])
async def put_map_share(body: MapSharePut) -> JSONResponse:
    global _MAP_CFG_LOCK
    if _MAP_CFG_LOCK is None:            # no await between test and assignment
        _MAP_CFG_LOCK = asyncio.Lock()
    async with _MAP_CFG_LOCK:
        return await _put_map_share_locked(body)


async def _put_map_share_locked(body: MapSharePut) -> JSONResponse:
    from . import map_beacon as mb
    cfg = await mb.get_config()
    was_on = bool(cfg.get("enabled"))
    devices = await db.list_devices()
    # The mac the directory currently lists us under, resolved BEFORE the
    # edit. Beacons are keyed by station, so switching station A -> B only
    # ever ADDED B: A sat on the map under its own pin until its three-hour
    # TTL ran out, and the owner saw the station they had just switched away
    # from (2026-09-14, two live pins for one server). The switch has to
    # carry a tombstone for the station it leaves behind.
    prev_mac = mb.effective_mac(cfg, devices) if was_on else None
    if body.enabled is not None:
        cfg["enabled"] = bool(body.enabled)
    if body.mac is not None:
        cfg["mac"] = format_mac(body.mac) if body.mac.strip() else None
    if body.name_visible is not None:
        cfg["name_visible"] = bool(body.name_visible)
    if body.location_precision is not None:
        if body.location_precision not in mb.PRECISIONS:
            raise HTTPException(status_code=400,
                                detail="location_precision must be exact, area, city or custom")
        cfg["location_precision"] = body.location_precision
        cfg.pop("exact_location", None)
    if (body.custom_lat is None) != (body.custom_lon is None):
        raise HTTPException(status_code=400,
                            detail="custom_lat and custom_lon go together")
    if body.custom_lat is not None:
        from .share_targets import _coords
        station = mb.shared_device(cfg, devices)
        true = _coords(station) if station else None
        if true is None:
            raise HTTPException(status_code=400,
                                detail="the shared station has no location to measure from")
        if not (-90 <= body.custom_lat <= 90 and -180 <= body.custom_lon <= 180):
            raise HTTPException(status_code=400, detail="not a point on Earth")
        if mb._km(true[0], true[1], body.custom_lat, body.custom_lon) > mb.CUSTOM_MAX_KM:
            raise HTTPException(status_code=400,
                                detail="a placed pin must stay within 100 miles of the station")
        cfg["custom_lat"] = round(body.custom_lat, 4)
        cfg["custom_lon"] = round(body.custom_lon, 4)
        cfg["custom_mac"] = station["mac"]
    if body.visit_public_page is not None:
        cfg["visit_public_page"] = bool(body.visit_public_page)
    if body.link_mode is not None:
        if body.link_mode not in mb.LINK_MODES:
            raise HTTPException(status_code=400,
                                detail="link_mode must be direct, id or none")
        cfg["link_mode"] = body.link_mode
    cfg.pop("visit_url", None)             # typed links are gone (09-14)
    now_ms = int(time.time() * 1000)
    # A withdrawal the directory did not take is queued and retried from
    # the tick (R23: the old pin stayed public for up to three hours and
    # nothing retried, since the switch was already off). The save still
    # succeeds; the response says so in a sentence.
    withdraw_notice: str | None = None
    if was_on and not cfg.get("enabled"):
        # Off: the config write and the tombstone go out together under
        # the publication lock (S1, 2026-09-16 review): a Save and verify
        # that had passed its switch check and was awaiting the device
        # list used to resume after this withdrawal and put the pin
        # straight back. Now nothing signs once the switch is off.
        res = await mb.turn_off(cfg, prev_mac, now_ms)
        if prev_mac and not res.get("ok"):
            withdraw_notice = mb.WITHDRAW_PENDING
    else:
        await mb.set_config(cfg)
    if cfg.get("enabled"):
        new_mac = mb.effective_mac(cfg, devices)
        if prev_mac and prev_mac != new_mac:
            # Best-effort: a directory that is down must not fail the save.
            try:
                res = await mb.withdraw_mac(prev_mac, now_ms)
            except Exception:                # noqa: BLE001
                log.exception("map: could not withdraw the previous station")
                res = {"ok": False}
            if not res.get("ok"):
                withdraw_notice = mb.WITHDRAW_PENDING
        if new_mac:
            # Back on (or back to this station) while its withdrawal was
            # still queued from an earlier off: that tombstone is obsolete
            # and would take down the pin the next beacon renews (S3).
            await mb.drop_pending_withdrawal(new_mac)
        mb._last_publish_ms.clear()          # the next tick sends fresh
    out = await get_map_share()
    if withdraw_notice is None:
        return out
    payload = json.loads(out.body)
    payload["withdraw_notice"] = withdraw_notice
    return JSONResponse(payload)


async def _require_map_share_on() -> None:
    """R23: Save and verify and Rotate published while the switch was
    off (API only; the app hides both), putting a pin on the map the
    owner had said no to."""
    from . import map_beacon as mb
    if not (await mb.get_config()).get("enabled"):
        raise HTTPException(status_code=409,
                            detail="Map sharing is off. Turn it on before "
                                   "sending a beacon or rotating the key.")


@app.post("/api/map/test", dependencies=[Depends(require_write_token)])
async def test_map_share() -> JSONResponse:
    """One beacon right now: the Save and verify button."""
    from . import map_beacon as mb
    await _require_map_share_on()
    result = await mb.publish_once(await db.list_devices(), int(time.time() * 1000))
    return JSONResponse(result)


@app.post("/api/map/rotate", dependencies=[Depends(require_write_token)])
async def rotate_map_key() -> JSONResponse:
    """Mint a new map signing key and send the old key's blessing of it
    to the directory now. Until the directory acknowledges, every beacon
    carries the proof. A key that is LOST cannot bless anything; that is
    the directory operator's forget action."""
    from . import map_beacon as mb
    await _require_map_share_on()
    try:
        out = await mb.rotate(await db.list_devices(), int(time.time() * 1000))
    except mb.RotationRefused as e:
        # A rotation the directory has not acknowledged is resolved with a
        # beacon first; when that cannot land, nothing rotates (S2).
        raise HTTPException(status_code=409, detail=str(e))
    return JSONResponse(out)


@app.get("/api/devices/{mac}/highlights", dependencies=[Depends(require_token)])
async def get_highlights(mac: str) -> JSONResponse:
    """Today's highlights (2.3): the readings that make today unusual for
    THIS station, ranked against its own daily rollups for the same time
    of year. Empty (never invented) under two years of record."""
    from . import highlights
    return JSONResponse(await highlights.assemble(format_mac(mac)))


@app.get("/api/devices/{mac}/normals", dependencies=[Depends(require_token)])
async def get_normals(mac: str) -> JSONResponse:
    """Today's NOAA 1991-2020 climate normals for this station's location
    (1.7 "today vs normal"). {"available": false} when the station has no
    coordinates or no U.S. normals coverage — the app renders nothing then,
    never a made-up comparison. Exposes only the NCEI station NAME (coarse,
    city-level — same exposure class as the public location label), never
    the device's coordinates."""
    from . import normals
    mac = format_mac(mac)
    for d in await db.list_devices():
        if d["mac"] != mac:
            continue
        coords = ((d.get("info") or {}).get("coords") or {}).get("coords") or {}
        lat, lon = coords.get("lat"), coords.get("lon")
        if lat is None or lon is None:
            break
        result = await normals.today(float(lat), float(lon))
        if result:
            return JSONResponse({"available": True, **result})
        break
    return JSONResponse({"available": False})


@app.get("/api/devices/{mac}/summary", dependencies=[Depends(require_token)])
async def get_summary(
    mac: str,
    field: str = Query("tempf"),
    hours: int = Query(24, ge=1, le=24 * 30),
    # Optional bucket-averaged series over the same window, sized for
    # sparklines (the widgets' 2x2 face). Bounded small on purpose: a
    # client that wants real resolution should use /history's buckets.
    points: int | None = Query(None, ge=2, le=200),
) -> JSONResponse:
    mac = format_mac(mac)              # read-side key normalization
    end = int(time.time() * 1000)
    start = end - hours * 3600 * 1000
    try:
        agg = await db.aggregate(mac, field, start, end)
        if points is not None:
            agg["series"] = await db.field_series(mac, field, start, end, points)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse(agg)


@app.get("/api/devices/{mac}/records", dependencies=[Depends(require_token)])
async def get_records(mac: str) -> JSONResponse:
    """All-time / yearly / monthly / today highs & lows per metric, with the
    local time each record was set. Cached 15 min per device."""
    mac = format_mac(mac)              # read-side key normalization
    # 404 unknown MACs: db.records() returns an empty skeleton for any string,
    # so without this each bogus MAC burned 40 aggregate queries and left a
    # permanent cache entry.
    known = {d["mac"] for d in await db.list_devices()}
    if mac not in known:
        raise HTTPException(status_code=404, detail="unknown device")
    return JSONResponse(await readings._cached_records(mac))


@app.get("/api/captures/{slug}", dependencies=[Depends(require_write_token)])
async def get_captures(slug: str, tail: int = Query(50, ge=1, le=10_000)) -> JSONResponse:
    """Read recent capture-endpoint hits for a slug. Gated on the PRIMARY
    api_token only (require_write_token) — the read-only reviewer/demo token
    must NOT be able to read raw captured request bodies/headers, which can
    contain other sources' secrets. Random folks on the internet can't
    enumerate someone else's traffic either."""
    from .capture import _log_path
    path = _log_path(slug)
    if not path.exists():
        return JSONResponse({"slug": slug, "rows": []})
    import json as _json
    from collections import deque

    # Read only the requested tail into memory (bounded by `tail`, not the
    # whole file) so a large append-only capture log can't be turned into a
    # memory-exhaustion read. Off the event loop: the deque still SCANS the
    # whole file, and an ever-growing capture log would otherwise block every
    # other request for the duration.
    def _read_tail() -> deque[str]:
        # The exists() check above ran on the event loop; log rotation or
        # cleanup can remove the file before this thread opens it. Missing
        # then == missing now: same empty result, not a 500.
        try:
            with path.open("r", encoding="utf-8") as f:
                return deque(f, maxlen=tail)
        except FileNotFoundError:
            return deque()

    last_lines = await asyncio.to_thread(_read_tail)
    # Tolerate corrupt/partial JSONL — older log lines from a crashed
    # write can have a truncated trailing line. Skip rather than 500.
    rows: list[dict] = []
    skipped = 0
    for line in last_lines:
        try: rows.append(_json.loads(line))
        except _json.JSONDecodeError: skipped += 1
    out: dict[str, Any] = {"slug": slug, "count": len(rows), "rows": rows}
    if skipped:
        out["skipped_malformed"] = skipped
    return JSONResponse(out)


@app.get("/api/forecast/hourly", dependencies=[Depends(require_token)])
async def get_forecast_hourly(
    mac: str | None = None,
    hours: int = Query(48, ge=1, le=168),
) -> JSONResponse:
    """The next hours of Open-Meteo's hourly model at a station, in the
    station's own units and keyed by its own field names, for the charts'
    dashed continuation (2.6) and, since 2.9, the forecast strip's hours
    per day (up to a week; `precipProbability`, `weatherCode`,
    `windDirection` and `isDay` ride along for it). `mac` picks the station; without
    it the server's forecast location, then the first located station.
    Answers no coordinates (the times and values only), so a guest can
    draw it."""
    from . import forecast_hourly
    coords: tuple[float, float] | None = None
    if mac:
        coords = await _device_coords(format_mac(mac))
        if coords is None:
            raise HTTPException(status_code=404, detail="that station has no location")
    elif settings.forecast_lat is not None and settings.forecast_lon is not None:
        coords = (float(settings.forecast_lat), float(settings.forecast_lon))
    else:
        from . import forecast_snapshots as fs
        coords = fs.coords(await db.list_devices())
    if coords is None:
        raise HTTPException(status_code=400, detail="no station has a location")
    try:
        return JSONResponse(await forecast_hourly.fetch(coords[0], coords[1], hours))
    except httpx.HTTPError as e:
        log.warning("hourly forecast upstream failed: %s", type(e).__name__)
        raise HTTPException(status_code=502, detail="forecast upstream unavailable")
    except ValueError:
        raise HTTPException(status_code=502, detail="forecast upstream unavailable")


@app.get("/api/sunset-outlook", dependencies=[Depends(require_token)])
async def get_sunset_outlook(
    lat: float | None = Query(None, ge=-90, le=90),
    lon: float | None = Query(None, ge=-180, le=180),
) -> JSONResponse:
    """2.8 (Doren 10-17): how good the next sunset looks, 0-100%. At `lat`/`lon` when both are given (the
    app's dashboard passes the station it is showing), else at the server's
    forecast station. `outlook` is null when there is no cloud forecast to
    judge by (absent, never a zero)."""
    from . import forecast_snapshots as fs
    from . import sunset as ss
    if lat is not None and lon is not None:
        coords = (lat, lon)
    else:
        coords = fs.coords(await db.list_devices())
    if coords is None and settings.forecast_lat is not None \
            and settings.forecast_lon is not None:
        coords = (settings.forecast_lat, settings.forecast_lon)
    if coords is None:
        return JSONResponse({"outlook": None})
    tz = settings.tz
    sets = ss.next_sunset(coords[0], coords[1], datetime.now(tz), tz)
    if sets is None:
        return JSONResponse({"outlook": None})
    try:
        out = await asyncio.wait_for(
            ss.outlook_at(coords[0], coords[1], sets, tz, settings.timezone), timeout=20)
    except Exception:
        out = None
    return JSONResponse({"outlook": out})


@app.get("/api/forecast", dependencies=[Depends(require_token)])
async def get_forecast(
    lat: float | None = None, lon: float | None = None,
    source: str | None = Query(None, pattern="^(open-meteo|twc)$"),
    authorization: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Forecast. Default: 7-day Open-Meteo (free, no key). source=twc asks
    for The Weather Company's 5-day (needs the WU_API_KEY secret — free for
    PWS owners); ANY TWC failure falls back to Open-Meteo for this response
    only, marked with fallback_from so the app can label the strip. The
    preference itself lives in the app and is never flipped here."""
    flat = lat if lat is not None else settings.forecast_lat
    flon = lon if lon is not None else settings.forecast_lon
    if flat is None or flon is None:
        # Fallback: use the first device's known lat/lon if available
        devs = await db.list_devices()
        for d in devs:
            info = d.get("info") or {}
            coords = (info.get("coords") or {}).get("coords") or {}
            if "lat" in coords and "lon" in coords:
                flat, flon = coords["lat"], coords["lon"]
                break
    if flat is None or flon is None:
        raise HTTPException(status_code=400, detail="no lat/lon available; pass ?lat=&lon=")
    # The device-info fallback pulls from a JSON blob a custom ingest source
    # controls — coords stored as STRINGS would make the range comparison
    # below raise TypeError, i.e. a bare 500 for a bad-data condition.
    try:
        flat, flon = float(flat), float(flon)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="device coordinates are not numeric")
    # Same range check as put_device_location. Open-Meteo answers an
    # out-of-range coordinate with a 400, which used to surface here as a bare
    # 500 — the app then showed "server error" for what is a bad request.
    if not (-90.0 <= flat <= 90.0) or not (-180.0 <= flon <= 180.0):
        raise HTTPException(status_code=400, detail="lat/lon out of range")
    params = {
        "latitude": flat,
        "longitude": flon,
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max,wind_direction_10m_dominant",
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,wind_direction_10m",
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "auto",
        "forecast_days": 7,
    }
    fallback_from: str | None = None
    # Why TWC did not answer (2.8): "no_key" is a setup gap that lasts until
    # an owner adds a WU key, "failed" a dead key or a WU outage. The app's
    # strip said "didn't answer" for both, forever on a keyless server
    # (Mesa, 2026-10-15).
    fallback_reason: str | None = None
    if source == "twc":
        from . import forecast_twc
        wu_key = await integrations.effective_wu_key()
        if wu_key:
            try:
                return JSONResponse(await forecast_twc.fetch(
                    flat, flon, wu_key))
            except Exception:
                # Dead key (WU deactivates them when a station stops
                # uploading), WU outage, transform surprise — all routine.
                # forecast_twc.fetch logs the failure once, where the key's
                # rest starts, whichever caller hit it (CodeRabbit, PR #178).
                fallback_from = "twc"
                fallback_reason = "failed"
        else:
            fallback_from = "twc"          # asked for TWC, no key configured
            fallback_reason = "no_key"
    # A third-party API that times out, 500s or returns an HTML error page is
    # routine, not a bug in this server — report it as an upstream failure so
    # the app can say "forecast unavailable" instead of "server error".
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
            r.raise_for_status()
        body = r.json()
        if _is_limited_read(authorization):
            # Guests get the forecast (the family-sharing strip needs it)
            # but not the operator's home location: Open-Meteo echoes back
            # the grid-snapped lat/lon it was asked for, which on the
            # no-args call is the first device's stored coordinates — the
            # exact fields _strip_device_pii hides on /api/devices
            # (CODE_REVIEW_R5 R5-03 / R3-06).
            for k in ("latitude", "longitude", "elevation"):
                body.pop(k, None)
        body["source"] = "open-meteo"
        # Always present so the client decodes one shape from both sources.
        # Empty because Open-Meteo has no written forecast to give — only TWC
        # ships prose, which is why the app hides the card rather than
        # inventing one (see forecast_twc.transform).
        body["narrative"] = []
        if fallback_from:
            body["fallback_from"] = fallback_from
            body["fallback_reason"] = fallback_reason
        return JSONResponse(body)
    except httpx.HTTPError as e:
        log.warning("forecast upstream failed: %s", e)
        raise HTTPException(status_code=502, detail="forecast upstream unavailable")
    except ValueError:
        log.warning("forecast upstream returned non-JSON")
        raise HTTPException(status_code=502, detail="forecast upstream unavailable")


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    global _DB_BACKUP_JOB, _DB_BACKUP_TASK
    global _STORAGE_JOB, _STORAGE_TASK, _STORAGE_EPOCH, _MAP_CFG_LOCK
    global _TEST_PUSH_TS, _TEST_ALERT_TS, _ARCHIVE_IMPORT_TASK
    global _TEST_HEADSUP_TS
    _TEST_HEADSUP_TS = None       # 2.9 heads-up test throttle
    _SHARE_TEST_LAST.clear()
    _ARRIVAL_CACHE.clear()
    _SENSOR_HEALTH_CACHE.clear()
    _DB_BACKUP_JOB = {"state": "idle"}
    _DB_BACKUP_TASK = None
    _STORAGE_JOB = {"state": "idle"}      # 2.0 /api/storage job
    _STORAGE_TASK = None
    _STORAGE_EPOCH = 0
    _DB_BUSY_LOG_TS.clear()       # 2.0 503 handler's log throttle
    _MAP_CFG_LOCK = None          # 2.3 PUT /api/map (rebound per loop)
    # 2.4 (D6): the test-push and test-email throttles. One test's send
    # must not 429 the next one's.
    _TEST_PUSH_TS = None
    _TEST_ALERT_TS = None
    _ARCHIVE_IMPORT_TASK = None
