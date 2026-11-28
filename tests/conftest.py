"""Pytest fixtures.

The app and config modules read environment variables at import time, so
every fixture sets env vars *before* the first import.  Tests that need a
fresh app (with new env / fresh DB) use the `client` fixture which builds
a TestClient against a fully-reloaded app instance.
"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
from collections.abc import Iterator

import pytest


@pytest.fixture
def temp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Set the env vars the app needs and point DATABASE_PATH at a temp file
    inside a per-test directory that's torn down at the end of the test.
    Per-test directory isolation matters for siblings of the DB file like
    /captures (capture logs) — they're
    derived from DATABASE_PATH's parent."""
    import shutil
    tmpdir = tempfile.mkdtemp(prefix="zw-test-")
    db_path = os.path.join(tmpdir, "weather.db")
    monkeypatch.setenv("DATABASE_PATH", db_path)
    monkeypatch.setenv("API_TOKEN", "test-api-token")
    monkeypatch.setenv("INGEST_TOKEN", "test-ingest-token")
    # Insights defaults ON since 1.9; the suite pins it OFF so the many
    # tick/route tests keep their deterministic pre-1.9 world, and tests
    # that want rollups opt in explicitly (monkeypatch settings.insights).
    monkeypatch.setenv("INSIGHTS", "0")
    monkeypatch.setenv("CAPTURE_TOKEN", "test-capture-token")
    monkeypatch.setenv("REVIEWER_API_TOKEN", "test-reviewer-token")
    # Deterministic local-time math (insights rollups, records periods):
    # without this a developer's .env TIMEZONE leaks in and moves values
    # across day/hour boundaries between machines.
    monkeypatch.setenv("TIMEZONE", "UTC")
    # Disable the AWN poller. Must be setenv("") NOT delenv(): Settings reads
    # env_file=".env", so merely deleting the process env let pydantic fall back
    # to the developer's real .env keys — every test then booted the poller and
    # hit the live AWN API (slow, rate-limited, flaky, and it printed the keys
    # into pytest output on a 429). An explicit empty value overrides the file
    # and reads as "not configured" (see Settings.aw_configured).
    monkeypatch.setenv("AW_APPLICATION_KEY", "")
    monkeypatch.setenv("AW_API_KEY", "")
    # Same reasoning for the other credential-bearing pollers/integrations, so
    # the suite never reaches the network.
    # (WEATHERLINK_STATION_ID is typed int — blanking the key/secret is enough
    # to disable that poller, and "" would fail Settings validation.)
    for var in ("WEATHERLINK_API_KEY", "WEATHERLINK_API_SECRET", "MQTT_HOST",
                "ALERT_EMAIL_TO", "SMTP_HOST",
                # Push: without these a developer .env would let a test run send
                # REAL notifications to real devices via APNs/FCM or the relay.
                "APNS_KEY_ID", "APNS_TEAM_ID", "APNS_KEY_P8", "APNS_TOPIC",
                "APNS_RELAY_URL", "APNS_RELAY_TOKEN",
                "FCM_SERVICE_ACCOUNT_JSON", "FCM_SERVICE_ACCOUNT_FILE",
                # 1.6 (2026-08-20 review): the Tempest poller and guest
                # tokens joined config AFTER this list. A developer .env
                # carrying the live TEMPEST_TOKEN booted a real poller
                # against the WeatherFlow API in every client-fixture test —
                # and the token rides the polled URL, so a logged failure
                # prints it. A .env GUEST_API_TOKENS silently joined
                # valid_api_tokens in every auth test. (TEMPEST_STATION_ID
                # is typed int like WEATHERLINK_STATION_ID — blanking the
                # token alone disables the poller, and "" would fail
                # Settings validation.)
                # 1.8: AirGradient joined config — same live-poller trap
                # as TEMPEST_TOKEN, and the token also rides the polled URL.
                # 2.0: the Ecowitt cloud poller — both keys ride the polled
                # URL, same trap.
                "TEMPEST_TOKEN", "AIRGRADIENT_TOKEN", "GUEST_API_TOKENS",
                "ECOWITT_APP_KEY", "ECOWITT_API_KEY", "GOVEE_API_KEY",
                # 2.1: the Fly deploy token drives self-update and the
                # server-advice card (Machines API); FLY_APP_NAME and
                # FLY_MACHINE_ID are what makes the code believe it is on
                # Fly (relay edge trust, origin fallback, advice). A shell
                # that exports them — deploy.sh does — made every "off Fly"
                # test depend on the shell (round two, I4).
                "FLY_API_TOKEN", "FLY_APP_NAME", "FLY_MACHINE_ID",
                # 2.5: the off-Fly update request file. A developer shell
                # that sets it would have every update test write there.
                "UPDATE_REQUEST_FILE",
                # Found by tests/test_env_sweep.py the day it was written:
                # the WU key powers the TWC forecast fetch and the WU import,
                # and the two passwords ride transports whose hosts are
                # blanked above — blank the credential too, so a host set
                # by a test never pairs with the developer's real password.
                "WU_API_KEY", "SMTP_PASSWORD", "MQTT_PASSWORD"):
        monkeypatch.setenv(var, "")
    # Module-level caches must not leak across tests (the public dashboard HTML
    # and the per-MAC records cache are process-global by design). Reset only a
    # module that is ALREADY imported: a module nobody imported yet holds no
    # state to leak, and importing it here would bind app.main to this test's
    # env ahead of the deliberate re-import in the `client` fixture. Deliberately
    # unguarded — renaming a cache should fail the suite loudly, not silently
    # stop isolating tests.
    _m = sys.modules.get("app.main")
    if _m is not None:
        _m._PUBLIC_DASH_CACHE = None
        _m._PUBLIC_PAGE_CACHE.clear()   # 2.6 public pages
        _m._PUBLIC_PAGE_INFLIGHT.clear()
        _m._PUBLIC_PAGE_SEM = None      # rebound to each test's event loop
        _m._PUBLIC_DASH_LOCK = None     # rebound to each test's event loop
        _m._PUBLIC_DASH_REFRESHING = False   # a test's leaked flag would
        _m._PUBLIC_DASH_REFRESH_TASK = None  # silently disable SWR forever
        _m._PUBLIC_DASH_KEEPWARM_TASK = None
        _m._PUBLIC_DASH_LAST_BUILD_S = 0.0   # paces the keep-warm task
        _m._OBS_COUNT_CACHE.clear()
        _m._OBS_COUNT_TASKS.clear()
        # The health probe's answer and its single-flight lock (round-three
        # review SEC-G4), and the verify throttle, must not cross tests.
        _m._HEALTHZ_CACHE = None
        _m._HEALTHZ_LOCK = None
        _m._SHARE_TEST_LAST.clear()
        _m._RECORDS_CACHE.clear()
        _m._ARRIVAL_CACHE.clear()
        _m._SENSOR_HEALTH_CACHE.clear()
        _m._RECORDS_LOCKS.clear()
        _m._DB_BACKUP_JOB = {"state": "idle"}
        _m._DB_BACKUP_TASK = None
        _m._STORAGE_JOB = {"state": "idle"}      # 2.0 /api/storage job
        _m._STORAGE_TASK = None
        _m._DB_BUSY_LOG_TS.clear()       # 2.0 503 handler's log throttle
        _m._MAP_CFG_LOCK = None          # 2.3 PUT /api/map (rebound per loop)
        # 2.4 (D6): the test-push throttle. One test's send must not 429
        # the next one's — and the test-EMAIL throttle beside it has the
        # same shape, so it goes too.
        _m._TEST_PUSH_TS = None
        _m._TEST_ALERT_TS = None
    # 2.5 neighbour fetch locks: an asyncio.Lock binds to its first loop.
    _nb = sys.modules.get("app.neighbors")
    if _nb is not None:
        _nb._LOCKS.clear()
    # 2.7 daily ET: the retry memory of days that had no ET, and the
    # per-station background fills (tasks bound to a previous test's loop).
    _det = sys.modules.get("app.daily_et")
    if _det is not None:
        _det._ATTEMPTED.clear()
        _det._FILL_TASKS.clear()
        # R27-03's invalidation generations: an invalidation a test left
        # open would refuse every later test's stores for that station.
        _det._OPEN.clear()
        _det._CLOSED.clear()
        _det._SEQ = 0
    # 1.8 modules keep small process-global throttles; same isolation rule.
    _wp = sys.modules.get("app.widget_push")
    if _wp is not None:
        _wp._reset_for_tests()
    _st = sys.modules.get("app.share_targets")
    if _st is not None:
        _st._reset_for_tests()
    _nw = sys.modules.get("app.nws_watch")
    if _nw is not None:
        _nw._reset_for_tests()
    # 2.3 map beacon: the publish cadence and the mint/sign/post lock,
    # which binds to the first loop that awaits it.
    _mb = sys.modules.get("app.map_beacon")
    if _mb is not None:
        _mb._reset_for_tests()
    # Forecast snapshots now run on EVERY tick regardless of alert
    # transport (R7 R1) — without this stub, any tick-running test whose
    # device carries coords makes a REAL Open-Meteo call (15s timeout ×
    # many tests = the suite "hanging"). Tests that want the fetch
    # monkeypatch it back explicitly.
    import app.forecast_snapshots as _fs   # import NOW: the tick imports
    # it lazily, so a sys.modules.get here missed the first test and let
    # one real Open-Meteo call through per run (intermittent hang).

    async def _no_fetch(lat, lon):  # noqa: ANN001
        return None
    _fs._fetch_daily = _no_fetch
    _fs._fetch_twc = _no_fetch      # 2.6: TWC is archived on the same beat
    _fs._fetch_models = _no_fetch   # 2.7: the Open-Meteo models, one call
    # 2.8 station display: its 20 s payload cache, and the two upstream
    # calls (forecast, weather-service alerts) stubbed like the snapshots'.
    import app.station_display as _sdisp
    _sdisp._reset_for_tests()
    _sdisp._fetch_forecast = _no_fetch
    _sdisp._fetch_alerts = _no_fetch
    # 2.8 sunset outlook: the morning report, the outlook and the display
    # all ask Open-Meteo for the sunset hour; no test reaches the network.
    import app.sunset as _sunset
    _sunset.reset_cache()

    async def _no_json(url, params):  # noqa: ANN001
        return None
    _sunset._fetch_json = _no_json
    # Disk watch (1.9) reads the HOST machine's real volume — a developer
    # laptop past 85% used makes every tick fire disk_low and skews any
    # test that counts _deliver calls. Pin a healthy fake; disk tests
    # monkeypatch their own stats back in. Import NOW for the same lazy-
    # import reason as forecast_snapshots above.
    import app.disk_watch as _dw
    _dw.snapshot = lambda: {"total_bytes": 8 * 1024**3,
                            "free_bytes": 4 * 1024**3,
                            "used_pct": 50.0}
    # 2.4 (D2): the half-confirmed rise and the in-flight copy table are
    # process-global too — one test's pending tier must not confirm the
    # next test's first tick, and a wrapped copy that died mid-test must
    # not silence every later disk tick.
    _dw._reset_for_tests()
    import app.copy_jobs as _cj
    _cj._reset_for_tests()
    _hw = sys.modules.get("app.health_watch")
    if _hw is not None:
        _hw._reset_for_tests()
    # 2.8: tonight's-low correction is cached per station and day.
    _fsk = sys.modules.get("app.forecast_skill")
    if _fsk is not None:
        _fsk._reset_for_tests()
    # 2.1 modules with process-global job/cache state (2.1 pre-release
    # review BE-10): a restore left "swapping" by one test must not make
    # the next test's restore refuse, and cached advice must not leak.
    # 2.5: the archive import slot. A task a test's shutdown reaped before
    # it ran never reaches run_import's release, and the next test's
    # import would be refused as "already running".
    _ai = sys.modules.get("app.archive_import")
    if _ai is not None:
        _ai.release()
    _rs = sys.modules.get("app.restore")
    if _rs is not None:
        _rs.JOB.clear()
        _rs.JOB["state"] = "idle"
        _rs._TASK = None
        # Round two (I4): a challenge minted by one test must not satisfy
        # the next test's upload, and app.relay appends its post-swap hook
        # at import — the `client` fixture reloads it per test, so without
        # this clear the list grew by one duplicate hook every test.
        _rs._CHALLENGE = None
        _rs.POST_SWAP_HOOKS.clear()
    # OAuth's rate limiter and last-used stamp cache are process-global
    # (round two, I4): only test_oauth.py reset them, so an authorize burst
    # in one file could 429 the first request of the next.
    _oa = sys.modules.get("app.oauth")
    if _oa is not None:
        _oa.reset_state()
    _ma = sys.modules.get("app.machine_advice")
    if _ma is not None:
        _ma.reset_cache()
    # app.db's guest last-used stamps are process-global for the same reason
    # (written by the sync auth dep, flushed on list) — a stale stamp from
    # one test must not flush into another test's database.
    _d = sys.modules.get("app.db")
    if _d is not None:
        _d._GUEST_LAST_USED.clear()
        _d._INGEST_LAST_USED.clear()
        _d._QC_PENDING.clear()
        _d._QC_LOCK = None     # rebound to each test's event loop
        # R5-33 rollup cache: a value computed against one test's DB must
        # not answer for the next test's — same isolation rule as above.
        _d._DAILY_ROLLUP_CACHE.clear()
        from app import forecast_hourly as _fh
        _fh._CACHE.clear()
        _d._YEAR_PRIOR_CACHE.clear()
        _d._CACHE_EPOCH = 0            # 2.6 cache epoch
        # 1.9 write-audit buffer + auth-time label cache (R12): a pending
        # audit row from one test must not flush into another test's
        # database, and a stale token→label entry must not attribute it.
        _d._WRITE_AUDIT_PENDING.clear()
        _d._GUEST_LABEL_CACHE.clear()
        # 2.0 chart-index rebuild state: a test that patches the build
        # in-progress flag (ingest write-behind) must not leave it set,
        # or every later ingest test queues instead of storing.
        _d._CHART_INDEX_BUILDING = False
        _d._CHART_INDEX_REBUILD_NEEDED = False
        # 2.1 maintenance lease (restore): a test that held or timed a
        # lease must not leave the gate closed or the counter off.
        _d._GATE_CLOSED = False
        _d._GATE_HELD = None
        _d._GATE_EVENT = None
        _d._GATE_LOOP = None
        _d._ACTIVE_CONNECTIONS = 0
    _i = sys.modules.get("app.ingest")
    if _i is not None:
        _i._WRITE_BEHIND.clear()
        _i._WRITE_BEHIND_SIZE.clear()
        _i._WRITE_BEHIND_FAILURES.clear()
        _i._WRITE_BEHIND_BYTES = 0
        _i._WRITE_BEHIND_DROP_LOG_TS = 0.0
    yield db_path
    shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def client(temp_env: str, monkeypatch: pytest.MonkeyPatch):
    """FastAPI TestClient with a freshly-imported app + isolated DB."""
    # Force re-import so settings + app pick up the env we just set.
    # app.apns and app.relay hold `from .config import settings` at import
    # time — leaving them out kept them bound to the FIRST test's Settings
    # instance (a stale-object trap that only passed because every test uses
    # identical tokens). app.fcm reads env at call time and needs no reload.
    # app.wu_upload holds process-global throttle/health dicts (and must be
    # reloaded BEFORE app.ingest, which imports it at module top) — the
    # app.insights precedent for modules with per-test state.
    # app.maintenance holds `from .config import settings` and (1.9) runs
    # against settings.database_path — left out of this list it kept the
    # FIRST test's (deleted) tmpdir path, the same stale-object trap the
    # apns/relay entries document.
    for mod in ["app.config", "app.maintenance",
                "app.db", "app.insights", "app.wu_upload",
                "app.capture", "app.ingest", "app.discovery", "app.wu_pressure_sync",
                "app.alerts", "app.apns", "app.relay", "app.integrations",
                "app.main"]:
        if mod in importlib.sys.modules: importlib.reload(importlib.sys.modules[mod])
    from fastapi.testclient import TestClient
    from app.main import app
    _check_story_wire_contract(monkeypatch)
    with TestClient(app) as c:
        yield c


def _check_story_wire_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every story payload the suite produces — through the endpoint or a
    direct `stories.top_stories` call — is checked against the wire
    contract in tests/story_contract.py. Wrapped HERE, after `app.main`
    has imported `app.stories`, so the first story test of a session is
    covered too (an autouse fixture would run before the import). A test
    that patches `stories.top_stories` itself replaces the wrapper for
    that test, which is the right precedence."""
    import app.stories as stories
    from tests.story_contract import check_response
    real = stories.top_stories

    async def checked(*args, **kwargs):
        return check_response(await real(*args, **kwargs))

    monkeypatch.setattr(stories, "top_stories", checked)
