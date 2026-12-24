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


# Reloaded per `client` test, leaves first, app.main last. A module belongs
# here when it binds `settings` at import (`from .config import settings`)
# or registers something at import; tests/test_state_sweep.py fails when a
# module binds `settings` and is missing from this list (2.9). Everything
# else reads `config.settings` at call time and needs no reload. The
# modules of app/private/ (not mirrored) are found by name instead, so
# this list is the same in the mirror; they reload after the public
# leaves and before app.main.
RELOAD_MODULES = ["app.config", "app.maintenance",
                  "app.db", "app.insights", "app.wu_upload",
                  "app.capture", "app.ingest", "app.discovery",
                  "app.alerts", "app.apns", "app.integrations",
                  "app.main"]


@pytest.fixture
def temp_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Set the env vars the app needs and point DATABASE_PATH at a temp file
    inside a per-test directory that's torn down at the end of the test.
    Per-test directory isolation matters for siblings of the DB file like
    /captures (capture logs) and the private package's own directories —
    they're derived from DATABASE_PATH's parent."""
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
    # Every process-global in app/ is reset by its OWN module's
    # _reset_for_tests() (2.9; tests/test_state_sweep.py proves each module
    # with a cache, lock, job table or counter has one that names every
    # such variable). Until 2.8 this block reset them by hand, module by
    # module, attribute by attribute: 190 lines, 21 modules, every entry
    # added AFTER a test leaked. Reset only a module that is ALREADY
    # imported: a module nobody imported yet holds no state to leak, and
    # importing it here would bind app.main to this test's env ahead of the
    # deliberate re-import in the `client` fixture.
    for _name, _mod in list(sys.modules.items()):
        if _name.startswith("app.") and _mod is not None:
            _reset = getattr(_mod, "_reset_for_tests", None)
            if _reset is not None:
                _reset()
    # The stubs below import their modules NOW, on purpose: the tick imports
    # them lazily, so a sys.modules.get missed the first test and let one
    # real network call through per run (an intermittent hang). A module
    # imported here for the first time starts with fresh state anyway.
    #
    # Forecast snapshots run on EVERY tick regardless of alert transport
    # (R7 R1) — without this stub, any tick-running test whose device
    # carries coords makes a REAL Open-Meteo call (15s timeout × many tests
    # = the suite "hanging"). Tests that want the fetch monkeypatch it back.
    import app.forecast_snapshots as _fs

    async def _no_fetch(lat, lon):  # noqa: ANN001
        return None
    _fs._fetch_daily = _no_fetch
    _fs._fetch_twc = _no_fetch      # 2.6: TWC is archived on the same beat
    _fs._fetch_models = _no_fetch   # 2.7: the Open-Meteo models, one call
    # 2.8 station display: the two upstream calls (forecast, weather-service
    # alerts) stubbed like the snapshots'.
    import app.station_display as _sdisp
    _sdisp._fetch_forecast = _no_fetch
    _sdisp._fetch_alerts = _no_fetch
    # 2.8 sunset outlook: the morning report, the outlook and the display
    # all ask Open-Meteo for the sunset hour; no test reaches the network.
    import app.sunset as _sunset

    async def _no_json(url, params):  # noqa: ANN001
        return None
    _sunset._fetch_json = _no_json
    # Disk watch (1.9) reads the HOST machine's real volume — a developer
    # laptop past 85% used makes every tick fire disk_low and skews any
    # test that counts _deliver calls. Pin a healthy fake; disk tests
    # monkeypatch their own stats back in.
    import app.disk_watch as _dw
    _dw.snapshot = lambda: {"total_bytes": 8 * 1024**3,
                            "free_bytes": 4 * 1024**3,
                            "used_pct": 50.0}
    import app.copy_jobs  # noqa: F401  (its in-flight table joins the loop above)
    # A test that reaches ingest without `client` (a poller driven by hand)
    # may be the first to import it, after the autouse lift already ran.
    import app.ingest  # noqa: F401
    _lift_past_horizon()
    yield db_path
    shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def client(temp_env: str, monkeypatch: pytest.MonkeyPatch):
    """FastAPI TestClient with a freshly-imported app + isolated DB."""
    # Force re-import so settings + app pick up the env we just set.
    # app.apns (and the private package's modules) hold `from .config import settings` at import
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
    for mod in RELOAD_MODULES[:-1] + sorted(
            m for m in importlib.sys.modules if m.startswith("app.private.")) + RELOAD_MODULES[-1:]:
        if mod in importlib.sys.modules: importlib.reload(importlib.sys.modules[mod])
    from fastapi.testclient import TestClient
    from app.main import app
    _check_story_wire_contract(monkeypatch)
    with TestClient(app) as c:
        yield c


# A century: no literal date in the suite ages out of ingest.
_LIFTED_PAST_HORIZON_MS = 36_500 * 86_400_000


def _lift_past_horizon() -> None:
    """Ingest drops a reading older than 400 days by the wall clock, and
    tests across the suite post readings stamped May 2026 onward. They are
    not about that limit, yet each would start failing 400 days after its
    literal date (the first in June 2027). Set on the module directly, not
    with monkeypatch: `client` RELOADS app.ingest, which puts the real
    value back, so this runs again after that reload. Never imports the
    module itself (the import needs the env `temp_env` sets)."""
    ingest = sys.modules.get("app.ingest")
    if ingest is None or ingest._PAST_HORIZON_MS == _LIFTED_PAST_HORIZON_MS:
        return
    ingest._REAL_PAST_HORIZON_MS = ingest._PAST_HORIZON_MS
    ingest._PAST_HORIZON_MS = _LIFTED_PAST_HORIZON_MS


@pytest.fixture(autouse=True)
def _fixed_dates_never_age_out() -> None:
    _lift_past_horizon()


# Several tests reload app.ingest by hand (test_ecowitt_cloud's _fresh_db,
# test_review_21_backend), and every reload puts the real limit back. One
# wrapper here covers them all, and any written later.
_real_reload = importlib.reload


def _reload_and_lift(module):
    out = _real_reload(module)
    _lift_past_horizon()
    return out


importlib.reload = _reload_and_lift


@pytest.fixture
def real_past_horizon(request: pytest.FixtureRequest,
                      monkeypatch: pytest.MonkeyPatch) -> int:
    """For a test that IS about the age limit: the module's own value,
    after any reload `client` does."""
    if "client" in request.fixturenames:
        request.getfixturevalue("client")
    import app.ingest as ingest
    _lift_past_horizon()
    ms = ingest._REAL_PAST_HORIZON_MS
    monkeypatch.setattr(ingest, "_PAST_HORIZON_MS", ms)
    return ms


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
