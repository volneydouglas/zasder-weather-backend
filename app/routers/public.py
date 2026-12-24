"""The anonymous tier: every route that needs no token (2.9).

Exactly the set tests/test_security_invariants.py::PUBLIC_BY_DESIGN pins,
less the OAuth documents that app/oauth.py owns: the status page on `/`
and `/status`, `/healthz`, `/metrics` and `/api/version`, the embeddable
public dashboard `/embed`, the seven `/weather/*` pages, and the station
display's shell and public data. Everything else under /api/* takes a
bearer dependency from app/auth.py and stays in main.py for now (the
/api/devices family is the next cut, 3.0).

The caches travel with their routes: the rendered dashboard with its
stale-while-revalidate refresh and keep-warm task, the per-address page
cache with its in-flight table and build semaphore, and the health
probe's answer with its single-flight lock. main.py keeps `app`, the
lifespan, the middleware (the CSP hash of EMBED_HEIGHT_SCRIPT is computed
there, from the constant exported here) and the `include_router` lines,
and reaches this module's state only through the functions at the end
(forget_dashboard, invalidate_dashboard_cache, start_keepwarm,
owned_tasks, version_payload). Nothing here imports main
(tests/test_import_graph.py), and `config.settings` is read at call time.

Until 2.9 all of this sat in a 7,900-line main.py with the owner routes,
the scheduler and the process caches (2.9 architecture review, backend
A1); the cut by auth surface is the one a reviewer can prove changed
nothing, because the route set is pinned by name.
"""
from __future__ import annotations

import asyncio
import html as _html
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from .. import config, db, readings
from .. import public_dashboard as _pd
from ..coerce import finite
from ..server_identity import effective_server_name, ensure_server_id
from ..version import CAPABILITIES, __version__

log = logging.getLogger("api")

router = APIRouter()


EMBED_HEIGHT_SCRIPT = """
/* Auto-height (1.7): tell the embedding page how tall this content really
   is, so its iframe can fit exactly instead of guessing a magic number.
   scrolling="no" clips anything below the frame's bottom edge, and a
   clipped bottom looks identical to content that never loaded — the
   50/50 missing-cards report (Doren, 2026-08-23). Fires on load and on
   every content resize; a no-op when the page isn't framed. The height
   is not sensitive, so the wildcard target is fine; the companion
   listener verifies the SOURCE frame before trusting the number. */
(function () {
  if (window.parent === window) return;
  var last = 0;
  /* Measure the CONTENT, never the frame (2026-09-23): inside an iframe
     documentElement.scrollHeight is at least the frame's own height, so
     it echoed the embedding page's fallback (1750px) straight back and a
     frame could grow but never shrink, leaving a tall empty band under
     the cards. The body's box is its content plus padding, whatever the
     frame's size; the corner spinner is position:fixed and adds nothing. */
  function contentHeight() {
    var b = document.body;
    var cs = getComputedStyle(b);
    return Math.ceil(b.getBoundingClientRect().height +
                     (parseFloat(cs.marginTop) || 0) +
                     (parseFloat(cs.marginBottom) || 0));
  }
  function post() {
    var h = contentHeight();
    if (Math.abs(h - last) < 2) return;
    last = h;
    window.parent.postMessage({ type: "zasder-embed-height", height: h }, "*");
  }
  if (window.ResizeObserver) {
    new ResizeObserver(post).observe(document.body);
  }
  window.addEventListener("load", post);
  post();
  /* Re-broadcast on a timer (field test 2026-08-28): WordPress/Divi
     "delay JS until interaction" optimizers attach the parent's
     listener LATE, after every post above already fired — and with
     static content ResizeObserver never fires again, so the iframe
     stayed at its fallback height forever (Doren's blank band under
     the records). Re-posting is a few bytes; the parent ignores
     repeats. Every 3s for the first 30s catches late listeners, then
     every 60s as a keep-alive until the page's own auto-refresh. */
  var ticks = 0;
  var timer = setInterval(function () {
    ticks += 1;
    last = 0;
    post();
    if (ticks === 10) {
      clearInterval(timer);
      setInterval(function () { last = 0; post(); }, 60000);
    }
  }, 3000);
})();
"""


@router.get("/healthz")
async def healthz() -> JSONResponse:
    """Liveness for Fly's checks and deploy.sh. Two additions in 2.1:
    `uid` (the effective uid, so a container whose entrypoint fell back
    to root is visible from outside -- deploy.sh's VERIFY asserts it) and
    a one-statement READ of the database with a short timeout, so a
    server whose SQLite file has gone away or whose connection hangs
    drops out of rotation instead of answering "ok" forever. It is a
    read: a held WRITE lock does not fail it (WAL readers never wait on
    the writer), and it must not, or a long rebuild would look like an
    outage."""
    import os as _os
    db_ok = await _database_healthy()
    body = {"status": "ok" if db_ok else "degraded", "version": __version__,
            "uid": _os.geteuid(), "db": db_ok}
    return JSONResponse(body, status_code=200 if db_ok else 503)


# (path, expires_monotonic, ok): the route is unauthenticated, so one
# probe answers every caller for a few seconds. Keyed by path so a test
# that swaps the database between calls is not answered from the last one.
_HEALTHZ_CACHE: tuple[str, float, bool] | None = None


HEALTHZ_CACHE_S = 5.0


# Single-flight (round-three review SEC-G4): the route is unauthenticated
# and the cache was written AFTER the probe, so concurrent anonymous hits
# during a slow probe each took a thread on the shared executor. Built
# lazily like _PUBLIC_DASH_LOCK (a Lock binds to the loop that first
# awaits it) and reset per test in conftest.
_HEALTHZ_LOCK: asyncio.Lock | None = None


def _probe_database(path: str) -> bool:
    """One READ of the schema table through a read-only URI. `mode=ro`
    refuses to create a file, so a volume that remounted empty answers
    "missing" instead of gaining a schemaless weather.db from the
    liveness check; reading sqlite_master touches the file, so a corrupt
    one fails here instead of passing a SELECT 1 that never opened it
    (round-two review, SEC-F2)."""
    import os as _os
    import sqlite3 as _sqlite3
    from urllib.parse import quote as _quote
    uri = "file:" + _quote(_os.path.abspath(path)) + "?mode=ro"
    conn = _sqlite3.connect(uri, uri=True, timeout=2.0)
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        conn.close()
    return True


def _healthz_cached(path: str, now: float) -> bool | None:
    hit = _HEALTHZ_CACHE
    if hit is not None and hit[0] == path and now < hit[1]:
        return hit[2]
    return None


async def _database_healthy() -> bool:
    global _HEALTHZ_CACHE, _HEALTHZ_LOCK
    path = config.settings.database_path
    cached = _healthz_cached(path, time.monotonic())
    if cached is not None:
        return cached
    if _HEALTHZ_LOCK is None:
        _HEALTHZ_LOCK = asyncio.Lock()
    async with _HEALTHZ_LOCK:
        # Whoever held the lock may have answered for everyone.
        now = time.monotonic()
        cached = _healthz_cached(path, now)
        if cached is not None:
            return cached
        try:
            ok = bool(await asyncio.wait_for(
                asyncio.to_thread(_probe_database, path), timeout=3.0))
        except Exception:
            ok = False
        _HEALTHZ_CACHE = (path, now + HEALTHZ_CACHE_S, ok)
        return ok


@router.get("/metrics")
async def prometheus_metrics() -> PlainTextResponse:
    """Prometheus exposition of every device's latest reading. Opt-in via
    PROMETHEUS_METRICS=1 (404 otherwise); open when enabled — same data class
    as the public dashboard. Point Prometheus/Grafana here for dashboards +
    alerting. See app/metrics.py."""
    if not config.settings.prometheus_metrics:
        raise HTTPException(status_code=404, detail="metrics not enabled")
    from .. import metrics as _metrics
    devices = await db.list_devices()
    text = _metrics.render_prometheus(devices, int(time.time() * 1000))
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")


@router.get("/api/version")
async def api_version(request: Request) -> JSONResponse:
    """Running version + (if the daily check has run) the latest published
    release and whether an update is available. Open — version info is not a
    secret in an open-source project, and the app / monitoring read it to
    surface an update hint. See app/updates.py (opt-out with UPDATE_CHECK=0)."""
    info = getattr(request.app.state, "update_info", {"version": __version__,
                                              "latest": None,
                                              "update_available": False,
                                              "checked_ms": None, "enabled": False})
    # 1.9: volume used/free for the disk holding the database, so the apps
    # can put "· 2.1 GB free" next to the version and tint it when space
    # runs short. Same openness class as the version itself — how full a
    # disk is says nothing about the weather data on it. Computed per
    # request (one statvfs); null when the path can't be statted.
    return JSONResponse(version_payload(info))


def version_payload(info: dict[str, Any]) -> dict[str, Any]:
    """The /api/version body, shared with /api/update/check: the apps
    REPLACE their version info with the check's answer, so a field only
    one of them carries reads as absent after "Check for updates now".
    2.5 (mirror issue #5): `one_tap` says how the Update button can act on
    this box and `update_request` is a request still waiting on the
    operator's updater, so the apps can show the button, the manual
    command, or "requested" honestly."""
    from .. import disk_watch, self_update
    # 2.7: `capabilities` is the stable API's feature check (API.md). It
    # rides here and not on update_info so the seeded and the checked
    # payloads both carry it.
    return {**info, "capabilities": list(CAPABILITIES),
            "disk": disk_watch.snapshot(),
            "one_tap": self_update.one_tap_mode(),
            "update_request": self_update.pending_request(__version__)}


@router.get("/embed", response_class=HTMLResponse)
async def embed_page(
    theme: str | None = Query(None, pattern="^(light|dark|auto)$"),
) -> HTMLResponse:
    """The public dashboard ALONE — no status chrome — served with framing
    allowed, so an operator can put their weather inline on their own site
    with one iframe (the way WeatherLink's embeddablePage works; asked for
    by the first user who did exactly that with WeatherLink). Exists only
    when the operator opted into PUBLIC_DASHBOARD; 404s otherwise, so a
    non-public instance exposes nothing new. Same 100s-cached fragment the
    front page uses — an embedded page adds no extra load."""
    now_ms = int(time.time() * 1000)
    from .. import public_pages as _pages
    built = await _dashboard_if_published(now_ms)
    if built is None:
        raise HTTPException(status_code=404, detail="public dashboard is off")
    dash = _pages.for_embed(built)
    # ?theme=light|dark pins the palette (an embedding page's theme matters
    # more than the visitor's OS); auto/absent follows prefers-color-scheme.
    attr = f' data-theme="{theme}"' if theme in ("light", "dark") else ""
    page = f"""<!doctype html>
<html lang="en"{attr}>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="300">
  <title>Zasder Weather</title>
  <style>
{_pd.THEME_CSS}
    body {{ font-family: system-ui, -apple-system, sans-serif;
            margin: 0; padding: 16px; line-height: 1.4; }}
    .wrap {{ max-width: 720px; margin: 0 auto; }}
{_pd.DASHBOARD_CSS}
  </style>
</head>
<body><div class="wrap">
{dash}
</div>
<script>{EMBED_HEIGHT_SCRIPT}</script>
{_pd.SPINNER_HTML}
</body>
</html>"""
    return HTMLResponse(page)


_PUBLIC_PAGE_CACHE: dict[str, tuple[float, Any, int]] = {}


_PUBLIC_PAGE_TTL_S = 600


_PUBLIC_PAGE_MAX = 64


# One build per (address, publishing generation), shared by every visitor
# who arrives while it runs (addendum review A26-03): a burst of cold
# visitors or a crawler costs one aggregation, not one each.
_PUBLIC_PAGE_INFLIGHT: dict[tuple[str, int], "asyncio.Task"] = {}


# And at most this many DIFFERENT pages build at once, so a crawler walking
# every address cannot stack aggregations on a small box. Built lazily per
# event loop (the suite runs a loop per test; see _PUBLIC_DASH_LOCK).
_PUBLIC_PAGE_BUILDS = 3


_PUBLIC_PAGE_SEM: "tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None" = None


def _public_page_sem() -> asyncio.Semaphore:
    global _PUBLIC_PAGE_SEM
    loop = asyncio.get_running_loop()
    if _PUBLIC_PAGE_SEM is None or _PUBLIC_PAGE_SEM[0] is not loop:
        _PUBLIC_PAGE_SEM = (loop, asyncio.Semaphore(_PUBLIC_PAGE_BUILDS))
    return _PUBLIC_PAGE_SEM[1]


async def _public_page(key: str, op) -> Any:
    """Run `op`, the WHOLE authorized operation (choose the public station,
    then read and render), at most once per address and publishing
    generation, and hand its result only to visitors whose request it can
    still answer.

    If the publishing policy changes while `op` runs (sharing turned off, a
    station removed from the public set), its result is thrown away and the
    operation starts again from the station check, so a revoked station
    gets a 404, never the page built for it a moment before (A26-01). A
    policy that keeps changing gets a short "updating" answer instead."""
    from .. import publish_policy as _pp
    for _ in range(3):
        gen = _pp.generation()
        hit = _PUBLIC_PAGE_CACHE.get(key)
        if hit is not None and hit[2] == gen and time.time() - hit[0] < _PUBLIC_PAGE_TTL_S:
            return hit[1]
        task = _PUBLIC_PAGE_INFLIGHT.get((key, gen))
        if task is None or task.get_loop() is not asyncio.get_running_loop():
            async def run(key: str = key) -> Any:
                async with _public_page_sem():
                    t0 = time.monotonic()
                    out = await op()
                    took = time.monotonic() - t0
                    if took >= _PUBLIC_DASH_SLOW_S:
                        log.warning("public page %s took %.1fs to build",
                                    key, took)
                    return out
            task = asyncio.get_running_loop().create_task(run())
            _PUBLIC_PAGE_INFLIGHT[(key, gen)] = task
            task.add_done_callback(
                lambda t, k=(key, gen): _PUBLIC_PAGE_INFLIGHT.pop(k, None)
                if _PUBLIC_PAGE_INFLIGHT.get(k) is t else None)
        # shield: one visitor hanging up must not cancel everyone's build.
        out = await asyncio.shield(task)
        if gen != _pp.generation():
            continue                    # built under a policy no longer in force
        if len(_PUBLIC_PAGE_CACHE) >= _PUBLIC_PAGE_MAX and key not in _PUBLIC_PAGE_CACHE:
            oldest = min(_PUBLIC_PAGE_CACHE, key=lambda k: _PUBLIC_PAGE_CACHE[k][0])
            _PUBLIC_PAGE_CACHE.pop(oldest, None)
        _PUBLIC_PAGE_CACHE[key] = (time.time(), out, gen)
        return out
    raise HTTPException(status_code=503, detail="This page is updating. Try again in a moment.")


async def _public_station(station: str | None) -> tuple[list[tuple[str, str]], str, dict]:
    """(every public weather station as (public id, name), the chosen id,
    its device). 404 when the public pages are off, nothing is public, or
    the id names no public station."""
    eff = await _pd.effective_config()
    if not eff["enabled"]:
        raise HTTPException(status_code=404, detail="public pages are off")
    from .. import map_beacon as _mb
    devices = await db.list_devices()
    by_mac = {d["mac"]: d for d in devices}
    server_id = await ensure_server_id()
    stations = []
    for mac in _public_macs(devices, eff):
        d = by_mac.get(mac)
        if d is None or db.is_air_monitor_device(d):
            continue
        stations.append((_mb.station_id(server_id, mac), d.get("name") or "Station", d))
    if not stations:
        raise HTTPException(status_code=404, detail="no public station")
    if station:
        hit = next((s for s in stations if s[0] == station), None)
        if hit is None:
            raise HTTPException(status_code=404, detail="no such public station")
    else:
        hit = stations[0]
    return [(s, n) for s, n, _ in stations], hit[0], hit[2]


def _sid_param(station: str | None) -> str | None:
    if station is not None and not re.fullmatch(r"[0-9a-f]{16}", station):
        raise HTTPException(status_code=404, detail="no such public station")
    return station


def _local_noon_ms(day: str) -> int:
    """A station-local calendar day as the instant its noon falls on: where
    daily values sit on a time axis."""
    from datetime import date as _date
    tz = config.settings.tz
    d = _date.fromisoformat(day)
    return int(datetime(d.year, d.month, d.day, 12, tzinfo=tz).timestamp() * 1000)


async def _public_days(mac: str, first: str, last: str) -> list[dict[str, Any]]:
    from .. import climate
    out = []
    for r in await climate._rollup_rows(mac, first, last):
        d = climate._day_stats(r)
        d["ms"] = _local_noon_ms(d["day"])
        out.append(d)
    return out


async def _public_shown(mac: str, fields: list[str] | tuple[str, ...],
                        series: dict[str, list] | None = None) -> set[str]:
    """The fields of `fields` this station has ever reported: the public
    dashboard's rule (`public_dashboard.shown_fields`, mirror #8) for the
    deeper public pages, 2.7. The same inputs the dashboard uses: the
    station's latest observation, the page's own series and the all-time
    records (the records page already reads them through this cache). A
    field quiet now but reported once stays; no records yet hides
    nothing. Rain also counts the derived daily ledger (F27-02): a
    lifetime-counter gauge has no daily figure in the records, only
    there.

    The records are read NON-blocking, as the dashboard reads them
    (CodeRabbit, PR #113): these pages are open, and a cold all-time
    compute can take minutes on a big archive while holding a
    _PUBLIC_PAGE_SEM slot. A cold cache hides nothing this time and
    starts a background warm; the next build filters."""
    recs = readings._records_cached_or_warm(mac)
    obs = await db.latest_observation(mac)
    return set(_pd.shown_fields(list(fields), obs, series or {}, recs,
                                measured=await _public_measured(mac, fields)))


async def _public_rain(mac: str) -> bool:
    """Whether the station has ever reported rain, by the public pages'
    rule (counter-derived rain included)."""
    from .. import public_pages as pp
    return pp.RAIN_CARD_FIELD in await _public_shown(mac, [pp.RAIN_CARD_FIELD])


async def _public_hide(mac: str, rain: bool | None = None,
                       has_storm: bool | None = None) -> set[str]:
    """The nav entries a station has nothing for (Storms without a rain
    gauge, 2.7 RC smoke test)."""
    from .. import public_pages as pp
    if rain is None:
        rain = await _public_rain(mac)
    if has_storm is None:
        has_storm = bool(await db.list_storms(mac, 1))
    return pp.storms_hidden(rain, has_storm)


async def _public_measured(mac: str, fields: list[str] | tuple[str, ...]) -> set[str]:
    """The page fields with derived history in the daily ledger: rain,
    whatever counter it came from. Asked only when a rain field is on
    the page."""
    if _pd.FIELD_RAIN in fields and await db.has_rain_ledger(mac):
        return {_pd.FIELD_RAIN}
    return set()


@router.get("/weather/history", response_class=HTMLResponse)
async def public_history(station: str | None = Query(None),
                         range: str = Query("7d", pattern="^(7d|30d|1y)$")) -> HTMLResponse:
    from .. import climate, public_pages as pp
    _sid_param(station)
    range_key = range

    async def op() -> str:
        stations, sid, dev = await _public_station(station)
        mac = dev["mac"]
        days_n = pp.RANGES[range_key][0]
        # The window the page claims to show, end to end, for every chart
        # (A26-02): data that starts late or stops early leaves its side of
        # the chart empty instead of stretching to fill the labels.
        end = int(time.time() * 1000)
        domain = (end - days_n * 86_400_000, end)
        series: dict[str, list[tuple[int, float]]] = {}
        if range_key != "1y":
            rows = await db.history(mac, domain[0], domain[1], limit=2000)
            for key in pp.HISTORY_FIELDS:
                series[key] = [(int(r["dateutc"]), v) for r in rows
                               if (v := finite(r.get(key))) is not None]
        days = None
        day_domain = None
        if config.settings.insights:
            from datetime import timedelta as _td
            today = climate.local_today()
            first = (today - _td(days=days_n - 1)).isoformat()
            days = await _public_days(mac, first, today.isoformat())
            day_domain = (_local_noon_ms(first), _local_noon_ms(today.isoformat()))
        # 2.7: the station logbook, only when the owner published it
        # (Settings > Sharing, off by default). The notes and times only:
        # an automatic location entry carries no coordinates.
        log_entries = None
        from .. import logbook as _lb
        if await _lb.public_enabled():
            lo = min(domain[0], day_domain[0] if day_domain else domain[0])
            log_entries = [{"id": e["id"], "ts_ms": e["ts_ms"],
                            "note": e["note"], "field": e["field"]}
                           for e in await _lb.list_entries(mac, lo, domain[1])]
        # 2.7: no card for a field the station has never reported.
        shown = await _public_shown(mac, pp.HISTORY_CARD_FIELDS, series)
        body = (pp.station_picker(stations, sid, "/weather/history", range=range_key)
                + pp.render_history(range_key, series, days, config.settings.insights, sid,
                                    domain=domain, day_domain=day_domain,
                                    log=log_entries, tz_name=config.settings.timezone,
                                    shown=shown))
        return pp.page("History", "history", sid, body, dev.get("name") or "",
                       hide=await _public_hide(mac, rain=pp.RAIN_CARD_FIELD in shown))
    return HTMLResponse(await _public_page(f"history:{station}:{range_key}", op))


@router.get("/weather/records", response_class=HTMLResponse)
async def public_records(station: str | None = Query(None),
                         year: int | None = Query(None, ge=1970, le=2100)) -> HTMLResponse:
    from .. import climate, public_pages as pp
    _sid_param(station)

    async def op() -> str:
        stations, sid, dev = await _public_station(station)
        mac = dev["mac"]
        recs = await readings._cached_records(mac)
        body = pp.station_picker(stations, sid, "/weather/records")
        normal = None
        coords = ((dev.get("info") or {}).get("coords") or {}).get("coords") or {}
        if coords.get("lat") is not None and coords.get("lon") is not None:
            try:
                from .. import normals
                normal = await asyncio.wait_for(
                    normals.today(float(coords["lat"]), float(coords["lon"])), 8)
            except Exception:                    # noqa: BLE001
                normal = None
        body += pp.render_normals(normal, None, (recs.get("periods") or {}).get("today"))
        body += '<h2 class="pp-h2">Highs and lows</h2>' + pp.render_records(recs, config.settings.timezone)
        if config.settings.insights:
            cov = await db.rollup_coverage(mac)
            years = sorted({int(m[:4]) for m in cov})
            y = year or (years[-1] if years else climate.local_today().year)
            if years and y not in years:
                raise HTTPException(status_code=404, detail="no such year")
            summary = await climate.year_summary(mac, y) if years else None
            body += (f'<h2 class="pp-h2">Climate, {y}</h2>'
                     + pp.render_climate(summary, y, years, sid, climate.local_today(),
                                         rain=await _public_rain(mac)))
        return pp.page("Records & climate", "records", sid, body, dev.get("name") or "",
                       hide=await _public_hide(mac))
    return HTMLResponse(await _public_page(f"records:{station}:{year}", op))


@router.get("/weather/storms", response_class=HTMLResponse)
async def public_storms(station: str | None = Query(None)) -> HTMLResponse:
    from .. import public_pages as pp
    _sid_param(station)

    async def op() -> str:
        stations, sid, dev = await _public_station(station)
        storms = await db.list_storms(dev["mac"], 50)
        gust = bool(storms) and pp.GUST_CARD_FIELD in await _public_shown(
            dev["mac"], [pp.GUST_CARD_FIELD])
        rain = await _public_rain(dev["mac"])
        body = (pp.station_picker(stations, sid, "/weather/storms")
                + pp.render_storms(storms, config.settings.timezone, sid, gust=gust, rain=rain))
        return pp.page("Storms", "storms", sid, body, dev.get("name") or "",
                       hide=pp.storms_hidden(rain, bool(storms)))
    return HTMLResponse(await _public_page(f"storms:{station}", op))


@router.get("/weather/storms/latest", response_class=HTMLResponse)
async def public_latest_storm(station: str | None = Query(None)) -> HTMLResponse:
    from .. import public_pages as pp
    _sid_param(station)

    async def op() -> str:
        _stations, sid, dev = await _public_station(station)
        storms = await db.list_storms(dev["mac"], 1)
        gust = bool(storms) and pp.GUST_CARD_FIELD in await _public_shown(
            dev["mac"], [pp.GUST_CARD_FIELD])
        rain = await _public_rain(dev["mac"])
        body = (pp.render_storm_detail(storms[0], config.settings.timezone, gust) if storms
                else pp.unavailable("No storms recorded yet." if rain
                                    else pp.NO_RAIN_STORMS_NOTE))
        return pp.page("Latest storm", "storms", sid, body, dev.get("name") or "",
                       hide=pp.storms_hidden(rain, bool(storms)))
    return HTMLResponse(await _public_page(f"storm-latest:{station}", op))


@router.get("/weather/reports", response_class=HTMLResponse)
async def public_reports(station: str | None = Query(None)) -> HTMLResponse:
    from .. import public_pages as pp
    _sid_param(station)

    async def op() -> str:
        stations, sid, dev = await _public_station(station)
        cov = await db.rollup_coverage(dev["mac"]) if config.settings.insights else {}
        has_storm = bool(await db.list_storms(dev["mac"], 1))
        body = (pp.station_picker(stations, sid, "/weather/reports")
                + pp.render_reports(sid, cov, has_storm))
        return pp.page("Reports", "reports", sid, body, dev.get("name") or "",
                       hide=await _public_hide(dev["mac"], has_storm=has_storm))
    return HTMLResponse(await _public_page(f"reports:{station}", op))


def _noaa_period(name: str) -> tuple[str, int | None, int | None]:
    """('latest-month'|'latest-year'|'period', year, month) for a report
    file name, or 404. Parsed before any data is read."""
    if name == "latest-month.txt":
        return "latest-month", None, None
    if name == "latest-year.txt":
        return "latest-year", None, None
    mt = re.fullmatch(r"(\d{4})(?:-(\d{2}))?\.txt", name)
    if not mt:
        raise HTTPException(status_code=404, detail="no such report")
    m = int(mt.group(2)) if mt.group(2) else None
    if m is not None and not 1 <= m <= 12:
        raise HTTPException(status_code=404, detail="no such month")
    return "period", int(mt.group(1)), m


@router.get("/weather/reports/noaa/{name}", response_class=PlainTextResponse)
async def public_noaa(name: str, station: str | None = Query(None)) -> PlainTextResponse:
    """latest-month.txt, latest-year.txt, YYYY.txt or YYYY-MM.txt: the
    NOAA-format summary, the same text the apps' Reports pane holds.
    "Latest" is the newest month or year this station has summaries for."""
    from .. import climate
    _sid_param(station)
    kind, y, m = _noaa_period(name)
    if not config.settings.insights:
        raise HTTPException(status_code=404, detail="no daily summaries on this server")

    async def op() -> str:
        _stations, _sid, dev = await _public_station(station)
        cov = await db.rollup_coverage(dev["mac"])
        if not cov:
            raise HTTPException(status_code=404, detail="no daily summaries yet")
        newest = max(cov)
        yy, mm = y, m
        if kind == "latest-month":
            yy, mm = int(newest[:4]), int(newest[5:7])
        elif kind == "latest-year":
            yy, mm = int(newest[:4]), None
        if (mm is None and not any(k.startswith(f"{yy}-") for k in cov)) or \
                (mm is not None and f"{yy}-{mm:02d}" not in cov):
            raise HTTPException(status_code=404, detail="no daily summaries for that period")
        stn = dev.get("name") or "Station"
        if mm is None:
            return await climate.noaa_year_report(dev["mac"], stn, yy)
        return await climate.noaa_month_report(dev["mac"], stn, yy, mm)
    return PlainTextResponse(await _public_page(f"noaa:{station}:{name}", op))


@router.get("/weather/data/{name}")
async def public_daily_csv(name: str, station: str | None = Query(None)) -> Response:
    """YYYY.csv: one row per local day of that year, the station's own
    daily summary (high, low, mean, rain, peak gust, degree days)."""
    from .. import public_pages as pp
    _sid_param(station)
    mt = re.fullmatch(r"(\d{4})\.csv", name)
    if not config.settings.insights or not mt:
        raise HTTPException(status_code=404, detail="no such file")
    y = int(mt.group(1))

    async def op() -> str:
        _stations, _sid, dev = await _public_station(station)
        cov = await db.rollup_coverage(dev["mac"])
        if not any(k.startswith(f"{y}-") for k in cov):
            raise HTTPException(status_code=404, detail="no daily summaries for that year")
        return pp.daily_csv(await _public_days(dev["mac"], f"{y}-01-01", f"{y}-12-31"))
    body = await _public_page(f"csv:{station}:{y}", op)
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'inline; filename="weather-{y}.csv"'})


_DISPLAY_HTML: str | None = None


def _display_html() -> str:
    global _DISPLAY_HTML
    if _DISPLAY_HTML is None:
        _DISPLAY_HTML = (Path(__file__).parents[1] / "static" / "display" / "index.html").read_text()
    return _DISPLAY_HTML


@router.get("/display", response_class=HTMLResponse)
async def station_display_page() -> HTMLResponse:
    """The display's shell. Open on every server because it carries no
    readings, settings or names: what it shows comes from /display/data
    (public stations, opt-in) or /api/display (a read token)."""
    return HTMLResponse(_display_html(), headers={"Cache-Control": "no-cache"})


@router.get("/display/data")
async def station_display_public_data() -> JSONResponse:
    """The display's readings for anonymous viewers. 404 unless the public
    dashboard is on; only the stations the public pages show, by public id;
    no coordinates and no indoor readings (station_display.build)."""
    from .. import map_beacon as _mb, station_display as _sd
    eff = await _pd.effective_config()
    if not eff["enabled"]:
        raise HTTPException(status_code=404, detail="public pages are off")
    devices = await db.list_devices()
    by_mac = {d["mac"]: d for d in devices}
    macs = [m for m in _public_macs(devices, eff) if m in by_mac]
    server_id = await ensure_server_id()
    weather = [(_mb.station_id(server_id, m), by_mac[m]) for m in macs
               if not db.is_air_monitor_device(by_mac[m])]
    if not weather:
        raise HTTPException(status_code=404, detail="no public station")
    air = next((by_mac[m] for m in macs if db.is_air_monitor_device(by_mac[m])), None)
    place = (eff.get("location") or (await effective_server_name())["name"]
             or "Weather")
    coords = _sd.place_coords([d for _, d in weather])
    # Keyed by what is public RIGHT NOW (stations, air monitor, label), so
    # a station the owner just made private never rides a cached payload
    # for the rest of its 5 s (CodeRabbit, PR #129).
    key = "public:" + ",".join(m for m in macs) + "|" + place
    payload = await _sd.cached(key, lambda: _sd.build(
        weather, air, public=True, place=place, coords=coords))
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/", response_class=HTMLResponse)
@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request) -> HTMLResponse:
    """Public read-only status page. No secrets exposed — just enough to
    verify the deploy is alive and ingesting data. Anyone can hit this; we
    only show device names + counts + last-poll timestamp."""
    devices = await db.list_devices()
    now_ms = int(time.time() * 1000)
    rows = []
    total_obs = 0
    # (Counts served via _cached_observation_count below — the raw COUNT(*)
    # per device cost ~6s of cold index I/O on a 1.7GB DB, on EVERY
    # anonymous hit of `/`. Live-measured on Volney's box, 2026-08-26.)
    # Find the freshest non-null tempf across all devices for the sanity-check
    # tile. "Freshest" = highest dateutc_ms in the observations table, scoped
    # to rows that actually have a tempf value (a few SDR-coalesced posts can
    # land without it if the message-type cycle hasn't seen temp yet).
    latest_temp: dict | None = None
    for d in devices:
        n = await readings._cached_observation_count(d["mac"])
        total_obs += n
        last_seen_ms = d.get("lastSeen")
        last_seen_label = "—"
        last_seen_class = "stale"
        if last_seen_ms:
            age = (now_ms - last_seen_ms) / 1000
            last_seen_label = _humanize_age(age)
            last_seen_class = "fresh" if age < 600 else ("warm" if age < 3600 else "stale")
        # Latest observation may or may not include tempf — pick best.
        # Coerce through pd._num, never bare float(): stored values are not
        # guaranteed numeric (rows written before the ingest-boundary scrub
        # can hold strings), and a ValueError here 500s the ANONYMOUS `/`
        # page — same hardening the wind-rose loop already has.
        obs = await db.latest_observation(d["mac"])
        tval = finite(obs.get("tempf")) if obs else None
        if tval is not None:
            obs_ms = obs.get("dateutc")
            if obs_ms and (latest_temp is None or obs_ms > latest_temp["ts_ms"]):
                latest_temp = {
                    "tempf": tval,
                    "ts_ms": obs_ms,
                    "device": d.get("name") or d["mac"],
                }
        # Public page: mask the MAC to its last 2 bytes and DON'T publish the
        # operator's free-text location label (it can name a home). Device
        # name + counts + freshness stay — enough to eyeball "the deploy is
        # alive and ingesting" without disclosing who/where.
        raw_mac = d["mac"]
        masked_mac = ("··:" * 4 + raw_mac[-5:]) if len(raw_mac) >= 5 else "··"
        rows.append({
            "name": d.get("name") or masked_mac,
            "mac": masked_mac,
            "count": n,
            "last_seen": last_seen_label,
            "last_seen_class": last_seen_class,
        })

    uptime = time.time() - getattr(request.app.state, "started_at", time.time())
    update_info = getattr(request.app.state, "update_info", None)

    # Optional public dashboard: current conditions + 24h charts for the
    # operator's station(s), rendered in place of the app screenshots.
    dashboard_html = ""
    if devices:
        dashboard_html = await _dashboard_if_published(now_ms, devices) or ""

    return HTMLResponse(_render_status_html(
        rows, total_obs, uptime, latest_temp, now_ms, update_info,
        dashboard_html=dashboard_html))


# (built_at, html, publish_policy generation it was built under). Served
# only while that generation is current: see publish_policy (F26-01).
_PUBLIC_DASH_CACHE: tuple[float, str, int] | None = None


_PUBLIC_DASH_TTL_S = 100


# Serve-stale ceiling. A cold build takes ~7s on a large history (measured
# on Doren's 1.15M-row box, 2026-08-25 — his "embed takes 10sec" report),
# and with only the 100s TTL the first visitor after every quiet spell paid
# it. Between TTL and this ceiling the stale page is served instantly and a
# single background task rebuilds. The ceiling was 15 minutes on the
# theory that an older "live" page is a lie — but a sporadically-visited
# embed lands PAST 15 minutes on nearly every visit, so its owner ate the
# blocking build almost every time ("cards not loading", Doren, live
# 2026-08-28: broken at 9:49pm, loaded on the 9:50 retry — the build had
# just finished). The page prints "updated Xm ago" and auto-refreshes
# every 2 minutes, so a stale page is HONEST and self-healing; a blank
# frame with a spinner reads as broken. Ceiling now 24h: blocking builds
# happen only on the first visit after a restart.
_PUBLIC_DASH_STALE_MAX_S = 24 * 3600


_PUBLIC_DASH_REFRESHING = False


# Strong ref: asyncio only weakly holds tasks, and a GC'd refresh task
# would silently never fill the cache.
_PUBLIC_DASH_REFRESH_TASK: "asyncio.Task | None" = None


# Serializes cache MISSES, mirroring _RECORDS_LOCKS. The TTL alone only flattens
# load once the cache is warm: every anonymous request arriving during a cold
# build started its own full 24h aggregation per device, so a burst on `/` (the
# 2-minute auto-refresh syncing up, or a crawler) multiplied the one compute this
# cache exists to avoid — on the only unauthenticated compute path.
# Built lazily, and reset alongside the cache by the test fixture: an
# asyncio.Lock binds to the first loop that awaits it, so a module-level
# instance raises "bound to a different event loop" once a second loop uses it
# (the suite runs asyncio.run() per test). Same reason _RECORDS_LOCKS is cleared.
_PUBLIC_DASH_LOCK: asyncio.Lock | None = None


async def invalidate_dashboard_cache() -> None:
    """Clear the dashboard cache WITHOUT racing an in-flight build: the
    builder assigns to the cache while holding _PUBLIC_DASH_LOCK, so a
    lock-held clear is ordered strictly after any build that already
    started — the stale html can never land after the clear."""
    global _PUBLIC_DASH_CACHE, _PUBLIC_DASH_LOCK
    if _PUBLIC_DASH_LOCK is None:
        _PUBLIC_DASH_CACHE = None
        return
    async with _PUBLIC_DASH_LOCK:
        _PUBLIC_DASH_CACHE = None


# 2.7: the page keeps itself fresh. Stale-while-revalidate alone meant the
# first visitor after a quiet spell got the copy from their last visit (the
# 15-minute-old Mac page Volney saw 10-12), and a sharing save or a restore
# left the cache empty, so the next visitor waited on a cold build (Doren's
# empty frame, 10-12). A background task now rebuilds the page before it
# goes stale while PUBLIC_DASHBOARD is on, and refills an emptied cache
# within one tick. The clear on save stays: a removed station is never
# served, it is just rebuilt for the next visitor instead of by them.
_PUBLIC_DASH_TICK_S = 10


# A build at least this long is logged with its duration (promised to
# Doren 10-13): the server's log is the only place a slow one shows.
_PUBLIC_DASH_SLOW_S = 3.0


_PUBLIC_DASH_LAST_BUILD_S = 0.0


_PUBLIC_DASH_KEEPWARM_TASK: "asyncio.Task | None" = None


async def _timed_public_dashboard_build(devices: list[dict], now_ms: int,
                                        why: str) -> str:
    global _PUBLIC_DASH_LAST_BUILD_S
    t0 = time.monotonic()
    html = await _build_public_dashboard(devices, now_ms)
    took = time.monotonic() - t0
    _PUBLIC_DASH_LAST_BUILD_S = took
    if took >= _PUBLIC_DASH_SLOW_S:
        log.warning("public dashboard build took %.1fs (%s, %d devices)",
                    took, why, len(devices))
    return html


def _public_dash_refresh_age_s() -> float:
    """How old the cached page may get before the keep-warm task rebuilds
    it: early enough that the new copy lands inside the TTL, but never more
    often than every fourth build-length, so a slow box (Doren's 256 MB, a
    ~7 s build in August) spends at most a quarter of its time on it."""
    return max(_PUBLIC_DASH_TTL_S - _PUBLIC_DASH_LAST_BUILD_S - _PUBLIC_DASH_TICK_S,
               4 * _PUBLIC_DASH_LAST_BUILD_S)


async def _public_dashboard_keepwarm_once() -> bool:
    """One keep-warm tick. True when it started a rebuild."""
    hit = _PUBLIC_DASH_CACHE
    if _servable(hit) and time.time() - hit[0] < _public_dash_refresh_age_s():
        return False
    if not (await _pd.effective_config())["enabled"]:
        return False
    devices = await db.list_devices()
    if not devices:
        return False
    return _refresh_public_dashboard_soon(
        devices, int(time.time() * 1000), why="keep-warm",
        fresh_s=_public_dash_refresh_age_s())


async def _public_dashboard_keepwarm() -> None:
    while True:
        await asyncio.sleep(_PUBLIC_DASH_TICK_S)
        try:
            await _public_dashboard_keepwarm_once()
        except Exception:                        # noqa: BLE001
            log.exception("public dashboard keep-warm tick failed")


def _refresh_public_dashboard_soon(devices: list[dict], now_ms: int,
                                   why: str = "stale visit",
                                   fresh_s: float | None = None) -> bool:
    """Fire one background rebuild of the dashboard cache. At most one runs
    at a time (the flag, not the lock, is the gate — stale requests must
    never queue behind the build they exist to avoid). `fresh_s`: a copy
    younger than this is left alone (the TTL unless the keep-warm task asks
    to rebuild ahead of it). True when a rebuild was scheduled."""
    global _PUBLIC_DASH_REFRESHING, _PUBLIC_DASH_REFRESH_TASK, _PUBLIC_DASH_LOCK
    if fresh_s is None:
        fresh_s = _PUBLIC_DASH_TTL_S
    if _PUBLIC_DASH_REFRESHING:
        return False
    if _PUBLIC_DASH_REFRESHING:
        return
    # Create the lock BEFORE scheduling (sync, no await): invalidation has a
    # no-lock fast path, and it must never coexist with a pending refresh or
    # its clear would be unordered against _run's build+write. In practice a
    # stale cache already implies a lock-holding build created the lock —
    # this line makes that invariant local instead of archaeological
    # (CodeRabbit, PR #29).
    if _PUBLIC_DASH_LOCK is None:
        _PUBLIC_DASH_LOCK = asyncio.Lock()
    _PUBLIC_DASH_REFRESHING = True

    async def _run() -> None:
        global _PUBLIC_DASH_CACHE, _PUBLIC_DASH_LOCK, _PUBLIC_DASH_REFRESHING
        from .. import publish_policy as _pp
        try:
            if _PUBLIC_DASH_LOCK is None:
                _PUBLIC_DASH_LOCK = asyncio.Lock()
            async with _PUBLIC_DASH_LOCK:
                hit = _PUBLIC_DASH_CACHE
                if _servable(hit) and time.time() - hit[0] < fresh_s:
                    return          # someone else already rebuilt
                gen = _pp.generation()
                # The station list is read AFTER the generation: a restore
                # landing between a caller's lookup and this build would
                # otherwise store the old database's stations under the new
                # policy (CodeRabbit, PR #92). One landing during the build
                # changes the generation, and the check below drops it.
                html = await _timed_public_dashboard_build(
                    await db.list_devices(), now_ms, why)
                # Built under a policy that has since changed: drop it,
                # the next visitor builds under the current one.
                if gen == _pp.generation():
                    _PUBLIC_DASH_CACHE = (time.time(), html, gen)
        except Exception:
            log.exception("background public-dashboard refresh failed")
        finally:
            _PUBLIC_DASH_REFRESHING = False

    _PUBLIC_DASH_REFRESH_TASK = asyncio.get_running_loop().create_task(_run())
    return True


async def _dashboard_if_published(now_ms: int,
                                  devices: list[dict] | None = None) -> str | None:
    """The public dashboard for one request, or None when sharing is off:
    off now, or turned off while this request was reading and building.

    The second check is the point. A caller that asked "is it on" once and
    then awaited (the station list, the build) could be overtaken by the
    owner turning sharing off; the build then ran under the NEW publishing
    generation, so the cache's own generation check passed it and the
    request got a page (CodeRabbit, PR #152). The generation is read
    first, so the second look at the settings costs nothing unless a
    setting really changed in between."""
    from .. import publish_policy as _pp
    gen = _pp.generation()
    if not (await _pd.effective_config())["enabled"]:
        return None
    if devices is None:
        devices = await db.list_devices()
    html = await _cached_public_dashboard(devices, now_ms)
    if gen != _pp.generation() and not (await _pd.effective_config())["enabled"]:
        return None
    return html


async def _cached_public_dashboard(devices: list[dict], now_ms: int) -> str:
    """The cached section, with its "updated Xm ago" recomputed for this
    serve: the cache may be up to a day old (see the stale ceiling), and
    the phrase used to be frozen at build time."""
    return _pd.restamp_ages(await _cached_public_dashboard_raw(devices, now_ms))


def _servable(hit: "tuple[float, str, int] | None") -> bool:
    """A cached page may be served (fresh or stale) only if it was built
    under the publishing policy in force now (F26-01)."""
    from .. import publish_policy as _pp
    return hit is not None and hit[2] == _pp.generation()


async def _cached_public_dashboard_raw(devices: list[dict], now_ms: int) -> str:
    global _PUBLIC_DASH_CACHE, _PUBLIC_DASH_LOCK
    from .. import publish_policy as _pp
    hit = _PUBLIC_DASH_CACHE
    if _servable(hit) and time.time() - hit[0] < _PUBLIC_DASH_TTL_S:
        return hit[1]
    # Stale-while-revalidate: between the TTL and the stale ceiling, the
    # visitor gets the old page NOW and the rebuild happens behind them.
    # Never a page from an older policy: that one blocks for a rebuild.
    if _servable(hit) and time.time() - hit[0] < _PUBLIC_DASH_STALE_MAX_S:
        _refresh_public_dashboard_soon(devices, now_ms)
        return hit[1]
    if _PUBLIC_DASH_LOCK is None:      # no await between test and assignment
        _PUBLIC_DASH_LOCK = asyncio.Lock()
    async with _PUBLIC_DASH_LOCK:
        # Re-check under the lock: a caller that queued behind an in-flight
        # build takes its result rather than running an identical second one.
        hit = _PUBLIC_DASH_CACHE
        if _servable(hit) and time.time() - hit[0] < _PUBLIC_DASH_TTL_S:
            return hit[1]
        # A policy change during the build makes its page unpublishable:
        # build again under the new one. Bounded: if the settings change
        # during every attempt (an owner flipping switches), say so rather
        # than send a page built under a policy that is no longer in force.
        for _ in range(3):
            gen = _pp.generation()
            # Re-read after the generation, as in the background refresh.
            html = await _timed_public_dashboard_build(
                await db.list_devices(), now_ms, "visitor waited")
            if gen == _pp.generation():
                _PUBLIC_DASH_CACHE = (time.time(), html, gen)
                return html
        return ('<div class="station"><div class="chart-empty">'
                'This page is updating. Refresh in a moment.</div></div>')


def _public_macs(devices: list[dict], eff: dict) -> list[str]:
    """The stations the public pages show, in page order: the owner's
    selection (PUBLIC_DASHBOARD_MACS or the app's sharing screen: 'all',
    a csv, or unset for the primary station). One rule for the front page
    and every 2.6 public page, so no page shows a station another hides."""
    if not devices:
        return []
    sel = (eff["macs"] or "").strip()
    # Air monitors render as their own card (2.0, pd.render_air_station):
    # they are selectable like any device, by explicit mac or "all". Only
    # the PRIMARY fallback still prefers a weather station, so a fleet
    # whose first device is a CO2 sensor opens with the weather.
    # (Before the air card existed the page filtered monitors out
    # unconditionally, 2026-08-26.)
    weather = [d for d in devices if not db.is_air_monitor_device(d)]
    if sel.lower() == "all":
        macs = [d["mac"] for d in devices]
    elif sel:
        # Match on the separator-stripped uppercase form so the operator can
        # write the MAC colonized or compact, lower or upper case. Walk the
        # CSV, not the devices list: the csv's order IS the page order — the
        # app's sharing screen writes it in the user's chosen ranking
        # (Volney, 2026-08-21). dict.fromkeys dedups while preserving order.
        def _compact(m: str) -> str:
            # Stripped: "a, b" with a space after the comma is one the
            # owner types, and the unstripped " B" matched nothing.
            return m.strip().upper().replace("-", "").replace(":", "")
        by_compact = {_compact(d["mac"]): d["mac"] for d in devices}
        want = dict.fromkeys(_compact(m) for m in sel.split(",") if m.strip())
        # No fallback here: an explicit selection that matches no device
        # (its station was removed, or the MAC was mistyped) publishes
        # nothing. The primary below is for an UNSET selection only; the
        # owner who picked a station never agreed to show another one
        # (CodeRabbit, PR #152).
        macs = [by_compact[w] for w in want if w in by_compact]
    else:
        # primary = first WEATHER station (monitor-first fleets fall back).
        macs = [(weather or devices)[0]["mac"]]
    return macs


async def _build_public_dashboard(devices: list[dict], now_ms: int) -> str:
    """Gather current + 24h history for the selected station(s) and render the
    dashboard section. Selection: PUBLIC_DASHBOARD_MACS ('all' | csv | unset →
    primary/first device)."""
    from .. import public_dashboard as pd
    eff = await _pd.effective_config()
    if not devices:
        # A fresh deployment with the dashboard already on: the selection
        # below indexes devices[0], which 500'd /embed before any station
        # ever posted (CodeRabbit on the 1.6.1 retro-review, 2026-08-21).
        return ('<div class="station"><div class="chart-empty">'
                'No stations reporting yet — data appears here as soon as '
                'the first reading arrives.</div></div>')
    fields = pd.resolve_fields(config.settings.public_dashboard_fields)
    by_mac = {d["mac"]: d for d in devices}
    macs = _public_macs(devices, eff)

    start_ms = now_ms - 24 * 3600 * 1000
    stations = []
    # 2.6: the station map's settings, read once. They decide both the
    # lightning rings' centre and the "on the station map" link: neither
    # shows a station the owner has not put on the map.
    from .. import map_beacon as _mb
    map_cfg = await _mb.get_config()
    for mac in macs:
        d = by_mac.get(mac)
        if not d:
            continue
        obs = await db.latest_observation(mac)
        rows = await db.history(mac, start_ms, now_ms, limit=5000)
        if db.is_air_monitor_device(d):
            # The air card wants one series (PM2.5; db.history carries it
            # in both the raw and the bucketed SELECT) and none of the
            # weather machinery: no wind rose, no records scan kicked off
            # for a monitor, no rain periods, no summary board.
            pm_pts, co2_pts = [], []
            for r in rows:
                t = r.get("dateutc")
                if t is None:
                    continue
                v = finite(r.get("pm25"))
                if v is not None:
                    pm_pts.append((int(t), v))
                c = finite(r.get("co2"))
                if c is not None:
                    co2_pts.append((int(t), c))
            stations.append({"name": d.get("name") or mac, "obs": obs,
                             "series": {"pm25": pm_pts, "co2": co2_pts},
                             "air": True})
            continue
        # Always carry feelsLike too (overlaid on the temp chart), regardless
        # of the selected fields.
        series: dict[str, list] = {}
        for key in list(fields) + ["feelsLike"]:
            pts = []
            for r in rows:
                t = r.get("dateutc")
                # pd._num, not bare float(): raw-window rows come from
                # data_json and can carry non-numeric junk stored before the
                # ingest scrub — a ValueError here 500s the anonymous `/`
                # page (same guard as the wind-samples loop below).
                v = finite(r.get(key))
                if t is not None and v is not None:
                    pts.append((int(t), v))
            series[key] = pts
        # Paired (direction, speed) samples for the wind rose. Both values must
        # be finite: the cloud pollers write lastData straight through, and a
        # NaN direction reaching int() in the rose renderer 500s the public
        # status page for anonymous visitors.
        wind_samples = []
        for r in rows:
            wd, ws = finite(r.get("winddir")), finite(r.get("windspeedmph"))
            if wd is not None and ws is not None:
                wind_samples.append((wd, ws))
        # NON-blocking: never run the full-history records scan inside the
        # status-page request. Use the cache if warm; otherwise kick off a
        # background warm and render without the strip (it appears on a later
        # auto-refresh). Keeps the public page fast regardless of history size.
        recs = readings._records_cached_or_warm(mac)
        # The app main page's summary boards: 24h stats from the rows already
        # fetched, and the rain-periods row from the same enrichment /current
        # serves — so the public page replaces a screenshot of the app rather
        # than approximating one.
        if obs:
            await readings.fill_rain_periods(mac, obs)
        # 2.6: lightning rings for a station with a detector that struck in
        # the window, centred on the point the station map publishes (none
        # = rings without a basemap; the page never shows more than that).
        published = _mb.published_point(map_cfg, d, devices)
        lightning = None
        n1 = (obs or {}).get("lightning_last_1hr")
        if isinstance(n1, (int, float)) and not isinstance(n1, bool):
            from .. import lightning_map as _lm
            strikes = await db.recent_strikes(mac, now_ms - _lm.WINDOW_MS)
            if strikes:
                lightning = {"strikes": strikes, "now_ms": now_ms,
                             "center": published,
                             "counts": (obs.get("lightning_last_1hr"),
                                        obs.get("lightning_last_3hr"))}
        # 2.6 (Volney 10-10): a station that is on the map links to its pin.
        map_url = ""
        if published is not None:
            map_url = (f"{_mb.directory_url()}/?station="
                       f"{_mb.station_id(await ensure_server_id(), mac)}")
        stations.append({"name": d.get("name") or mac, "obs": obs,
                         "series": series, "wind_samples": wind_samples,
                         "records": recs, "summary": pd.summary_stats(rows),
                         "lightning": lightning, "map_url": map_url,
                         # F27-02: the same derived-rain evidence the
                         # deeper pages use.
                         "measured": await _public_measured(mac, fields)})
        # Storms is offered under the stations only when one of them has
        # rain to make storms of (2.7 RC smoke test): the same rule as the
        # Rain chart, judged on the rain key whatever fields the page shows.
        st = stations[-1]
        st["rain"] = pd.FIELD_RAIN in pd.shown_fields(
            [pd.FIELD_RAIN], obs, series, recs,
            st["measured"] or await _public_measured(mac, [pd.FIELD_RAIN]))
    from .. import public_pages as _pages
    weather = [s for s in stations if not s.get("air")]
    more = (_pages.more_links(hide=_pages.storms_hidden(
                any(s.get("rain") for s in weather), False))
            if weather else "")
    return pd.render_dashboard(stations, fields, tz_name=config.settings.timezone,
                               app_url=config.settings.public_dashboard_app_url,
                               android_url=config.settings.public_dashboard_android_url,
                               location=eff["location"], more_html=more)


def _humanize_age(seconds: float) -> str:
    if seconds < 60:    return f"{int(seconds)}s ago"
    if seconds < 3600:  return f"{int(seconds // 60)}m ago"
    if seconds < 86400: return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


_DEFAULT_HERO_HTML = """<div class="hero">
      <div class="hero-shots">
        <div class="hero-shot">
          <img src="/static/dashboard.png" alt="Zasder Weather iOS app — Dashboard tab showing current conditions, 24h temperature chart, and stat tiles" loading="lazy">
          <div class="cap">Dashboard</div>
        </div>
        <div class="hero-shot">
          <img src="/static/charts.png" alt="Zasder Weather iOS app — Charts tab showing temperature time series with selectable field and time-range pickers" loading="lazy">
          <div class="cap">Charts</div>
        </div>
      </div>
      <div class="hero-copy">
        <p>A clean, dark, fast iOS app for personal weather stations. Bring your own backend (this one) and your station data is yours, end to end. No ads, no tracking, no subscriptions.</p>
        <p>Supports AmbientWeather and AcuRite Atlas out of the box. Multi-device dashboard, history charts across six fields, threshold-based local alerts, and a 7-day Open-Meteo forecast.</p>
      </div>
    </div>"""


def _render_status_html(rows: list[dict], total_obs: int, uptime_s: float,
                        latest_temp: dict | None = None,
                        now_ms: int | None = None,
                        update_info: dict | None = None,
                        dashboard_html: str = "") -> str:
    started = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
    # Public dashboard on ⇒ swap the app screenshots for the live charts + an
    # App Store link, add its CSS, and auto-refresh the page.
    _spinner = _pd.SPINNER_HTML
    theme_css = _pd.THEME_CSS
    if dashboard_html:
        dashboard_css = _pd.DASHBOARD_CSS
        refresh_meta = '<meta http-equiv="refresh" content="120">'
        # No banner: the App Store link rides beside the first station's
        # temperature now (Volney: the full-width row "takes up too much
        # room and looks strange"). render_dashboard placed it.
        hero_html = dashboard_html
    else:
        dashboard_css = ""
        refresh_meta = ""
        hero_html = _DEFAULT_HERO_HTML
    # Version line + "update available" banner (from the daily GitHub check).
    ui = update_info or {}
    _repo_url = "https://github.com/volneydouglas/zasder-weather-backend"
    # NO origin line here. This page is PUBLIC, and `describe_origin` answers
    # with operator configuration advice ("Fly hostname (set PUBLIC_BASE_URL
    # for a custom domain)") plus, behind a custom domain with PUBLIC_BASE_URL
    # unset, the fly.dev hostname a visitor had not otherwise been given —
    # the one thing the map's link modes exist to keep off a public surface.
    # The boot log says all of it, once, where the operator looks (SEC-G2).
    version_html = f'<span class="ver">v{__version__}</span>'
    update_banner = ""
    if ui.get("update_available") and ui.get("latest"):
        update_banner = (
            f'<div class="update-banner">⬆ Update available: '
            f'<strong>v{_html.escape(str(ui["latest"]))}</strong> '
            f'(you have v{__version__}) — '
            f'<a href="{_repo_url}/releases" target="_blank" rel="noopener">'
            f'what\'s new →</a></div>'
        )
    # Escape every operator/source-supplied value before interpolating.
    # device.name and device.location flow in through /ingest/custom from
    # whoever is running the relay; the page is public so we can't trust them.
    # last_seen_class is internally-controlled (whitelisted strings) so it
    # doesn't need escaping.
    def esc(s: object) -> str: return _html.escape(str(s), quote=True)
    rows_html = "\n".join(
        f'<tr><td>{esc(r["name"])}</td>'
        f'<td class="mono">{esc(r["mac"])}</td><td class="num">{r["count"]:,}</td>'
        f'<td class="age {r["last_seen_class"]}">{esc(r["last_seen"])}</td></tr>'
        for r in rows
    ) or '<tr><td colspan="4" class="muted">No devices yet — waiting for first poll.</td></tr>'
    days = int(uptime_s // 86400)
    hours = int((uptime_s % 86400) // 3600)
    mins = int((uptime_s % 3600) // 60)
    uptime_label = f"{days}d {hours}h {mins}m" if days else f"{hours}h {mins}m"
    # Latest-temp tile contents. Renders "—" if no device has reported a
    # tempf yet (fresh deploy, AcuRite-only with hub silent, etc.).
    if latest_temp and now_ms:
        temp_val_html = f'{latest_temp["tempf"]:.1f}°F'
        age_s = max(0, (now_ms - latest_temp["ts_ms"]) / 1000)
        temp_sub_html = (f'<div class="stat-sub">{esc(latest_temp["device"])} · '
                        f'{esc(_humanize_age(age_s))}</div>')
    else:
        temp_val_html = "—"
        temp_sub_html = '<div class="stat-sub muted">no readings yet</div>'
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  {refresh_meta}
  <title>Zasder Weather — Status</title>
  <style>
{theme_css}
    body {{ font-family: system-ui, -apple-system, sans-serif;
            margin: 0; padding: 32px 16px; line-height: 1.4; }}
    .wrap {{ max-width: 720px; margin: 0 auto; }}
    h1 {{ font-size: 18px; font-weight: 600; margin: 0 0 4px; letter-spacing: -0.2px; }}
    .sub {{ font-size: 12px; color: var(--ink-55); margin-bottom: 24px; }}
    .grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-bottom: 24px; }}
    .ver {{ font-size: 12px; font-weight: 600; color: var(--ink-40);
            vertical-align: middle; margin-left: 6px; }}
    .update-banner {{ margin: 14px 0 0; padding: 10px 14px; border-radius: 8px;
            background: rgba(212,168,83,0.14); border: 1px solid rgba(212,168,83,0.4);
            color: #e6c56a; font-size: 13px; }}
    .update-banner a {{ color: #e6c56a; font-weight: 700; }}
    .stat {{ background: var(--card-bg); border: 1px solid var(--card-edge);
              border-radius: 10px; padding: 12px; }}
    .stat .k {{ font-size: 9px; font-weight: 800; letter-spacing: 1.2px;
                 color: var(--ink-55); text-transform: uppercase; }}
    .stat .v {{ font-size: 22px; font-weight: 300; margin-top: 4px;
                 font-variant-numeric: tabular-nums; }}
    .stat-sub {{ font-size: 9px; color: var(--ink-40); margin-top: 4px;
                  letter-spacing: 0.3px; }}
    @media (max-width: 540px) {{
      .grid {{ grid-template-columns: repeat(2, 1fr); }}
    }}
    table {{ width: 100%; border-collapse: collapse; background: var(--card-bg);
              border: 1px solid var(--card-edge); border-radius: 10px; overflow: hidden; }}
    th, td {{ text-align: left; padding: 10px 12px; font-size: 12px;
               border-bottom: 1px solid var(--card-edge); }}
    th {{ font-size: 9px; font-weight: 800; letter-spacing: 1px; color: var(--ink-55);
           text-transform: uppercase; background: var(--card-bg); }}
    tr:last-child td {{ border-bottom: none; }}
    .num, .age {{ font-variant-numeric: tabular-nums; }}
    .muted {{ color: var(--ink-50); }}
    .mono {{ font-family: ui-monospace, SF Mono, monospace; font-size: 10px; color: var(--ink-55); }}
    .fresh {{ color: oklch(78% 0.14 145); }}
    .warm  {{ color: oklch(78% 0.14 70); }}
    .stale {{ color: oklch(70% 0.20 28); }}
    .hero {{ margin-bottom: 24px; }}
    .hero-shots {{ display: flex; gap: 16px; justify-content: center; margin-bottom: 16px; }}
    .hero-shot {{ flex: 0 0 220px; }}
    .hero-shot img {{ width: 100%; height: auto; display: block;
                       border-radius: 28px; box-shadow: 0 8px 32px rgba(0,0,0,0.4); }}
    .hero-shot .cap {{ font-size: 10px; color: var(--ink-40); margin-top: 8px;
                        text-align: center; letter-spacing: 0.3px; }}
    .hero-copy p {{ font-size: 13px; color: var(--ink-70); margin: 0 0 10px;
                     max-width: 560px; margin-left: auto; margin-right: auto; text-align: center; }}
    @media (max-width: 540px) {{
      .hero-shots {{ flex-wrap: wrap; }}
      .hero-shot {{ flex: 0 0 calc(50% - 8px); max-width: calc(50% - 8px); }}
    }}
    footer {{ margin-top: 24px; font-size: 10px; color: var(--ink-35); }}
    a {{ color: oklch(70% 0.14 245); text-decoration: none; }}
    {dashboard_css}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Zasder Weather {version_html}</h1>
    {update_banner}
    {hero_html}
    <div class="grid">
      <div class="stat"><div class="k">Status</div><div class="v">Up</div></div>
      <div class="stat"><div class="k">Devices</div><div class="v">{len(rows)}</div></div>
      <div class="stat"><div class="k">Observations</div><div class="v">{total_obs:,}</div></div>
      <div class="stat"><div class="k">Latest temp</div><div class="v">{temp_val_html}</div>{temp_sub_html}</div>
    </div>
    <table>
      <thead><tr><th>Device</th><th>MAC</th><th>Rows</th><th>Last seen</th></tr></thead>
      <tbody>
        {rows_html}
      </tbody>
    </table>
    <footer>
      Read-only status — no auth required; the iOS app reads protected
      endpoints under <code>/api</code>.
      · Uptime {uptime_label} · Generated {started}
      · <a href="https://github.com/volneydouglas/zasder-weather-backend">source</a>
    </footer>
  </div>
  {_spinner}
</body>
</html>"""


# ── what main.py reaches ────────────────────────────────────────────────

def forget_dashboard() -> None:
    """Drop the cached page without taking the build lock: for the
    restore hook, which runs before any build can be in flight against
    the new database (the epoch was bumped first)."""
    global _PUBLIC_DASH_CACHE
    _PUBLIC_DASH_CACHE = None


def start_keepwarm() -> "asyncio.Task":
    """The keep-warm task, started by the lifespan; a no-op loop while
    PUBLIC_DASHBOARD is off."""
    global _PUBLIC_DASH_KEEPWARM_TASK
    _PUBLIC_DASH_KEEPWARM_TASK = asyncio.create_task(_public_dashboard_keepwarm())
    return _PUBLIC_DASH_KEEPWARM_TASK


def owned_tasks() -> list["asyncio.Task | None"]:
    """The tasks this module may hold, for the lifespan's shutdown reaper."""
    return [_PUBLIC_DASH_REFRESH_TASK, _PUBLIC_DASH_KEEPWARM_TASK,
            *_PUBLIC_PAGE_INFLIGHT.values()]


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    global _PUBLIC_DASH_CACHE, _PUBLIC_PAGE_SEM, _PUBLIC_DASH_LOCK, _PUBLIC_DASH_REFRESHING
    global _PUBLIC_DASH_REFRESH_TASK, _PUBLIC_DASH_KEEPWARM_TASK, _PUBLIC_DASH_LAST_BUILD_S
    global _HEALTHZ_CACHE, _HEALTHZ_LOCK
    # The public dashboard and pages: a leaked refresh flag would silently
    # disable SWR forever; locks and the semaphore rebind to each loop.
    _PUBLIC_DASH_CACHE = None
    _PUBLIC_PAGE_CACHE.clear()
    _PUBLIC_PAGE_INFLIGHT.clear()
    _PUBLIC_PAGE_SEM = None
    _PUBLIC_DASH_LOCK = None
    _PUBLIC_DASH_REFRESHING = False
    _PUBLIC_DASH_REFRESH_TASK = None
    _PUBLIC_DASH_KEEPWARM_TASK = None
    _PUBLIC_DASH_LAST_BUILD_S = 0.0
    # The health probe's answer and single-flight lock (SEC-G4).
    _HEALTHZ_CACHE = None
    _HEALTHZ_LOCK = None
