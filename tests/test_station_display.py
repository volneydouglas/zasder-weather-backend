"""The station display (2.8): a 1280x800 room display for a Pi screen, a TV
or a tablet. /display is a static shell, /display/data its anonymous feed
(public dashboard on, public stations only), /api/display its token feed."""
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

H = {"Authorization": "Bearer test-api-token"}
IH = {"Authorization": "Bearer test-ingest-token"}
MAC = "AA:BB:CC:00:00:D1"
THERMO = "3C:71:BF:0A:2E:94"
AIR = "5E:21:7C:9A:40:11"
LAT, LON = 33.30, -111.94
STATIC = Path(__file__).resolve().parent.parent / "app" / "static" / "display"


def _post(c, at_ms, mac=MAC, name="Backyard", **blocks):
    stamp = datetime.fromtimestamp(at_ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"device": {"id": mac, "name": name, "coords": {"lat": LAT, "lon": LON}},
            "timestamp_utc": stamp}
    body.update(blocks)
    r = c.post("/ingest/custom", headers=IH, json=body)
    assert r.status_code == 200, r.text


def _seed_full(c):
    now = int(time.time() * 1000)
    for k in range(0, 24 * 6, 2):                       # every 20 min for 24 h
        t = now - k * 600_000
        _post(c, t, outdoor={"tempf": 60.0 + (k % 18), "humidity": 40, "uv": 3, "solar_wm2": 400},
              indoor={"tempf": 72.0, "humidity": 45},
              wind={"speed_mph": 4, "gust_mph": 9 + (k % 5), "direction": 200},
              rain={"daily_in": 0.0, "hourly_in": 0.0},
              pressure={"relative_inhg": 29.90 + (k % 7) * 0.01})


def _guest(c):
    r = c.post("/api/guest-tokens", headers=H, json={"label": "Kitchen display"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def _finite_or_null(obj, path="$"):
    """Every number in the payload is finite: NaN and infinity never reach
    a page that does arithmetic on them."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _finite_or_null(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _finite_or_null(v, f"{path}[{i}]")
    elif isinstance(obj, float):
        assert math.isfinite(obj), path


@pytest.fixture
def public(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "public_dashboard", True)
    return client


# ── the shell ─────────────────────────────────────────────────────────

def test_the_shell_is_open_bare_and_strict(client):
    r = client.get("/display")
    assert r.status_code == 200
    html = r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    # One script, same-origin; nothing inline to run, no third-party host.
    assert re.findall(r"<script[^>]*>", html) == ['<script src="/static/display/display.js">']
    assert not re.search(r"https?://", html)
    js = (STATIC / "display.js").read_text()
    assert not re.search(r"https?://", js), "the display talks only to its own server"
    assert "/api/display" in js and "/display/data" in js
    # No readings, names or settings in the shell itself.
    assert "AA:BB" not in html and "Backyard" not in html


def test_an_idle_pointer_hides_and_comes_back():
    # Volney's Pi kiosk, 11-05: the mouse sat over OUTSIDE NOW for good.
    html = (STATIC / "index.html").read_text()
    js = (STATIC / "display.js").read_text()
    assert re.search(r"html\.idle[^{]*\{[^}]*cursor:\s*none", html)
    assert 'classList.add("idle")' in js and 'classList.remove("idle")' in js
    for ev in ("mousemove", "mousedown", "touchstart"):
        assert f'"{ev}"' in js, ev


def test_the_fonts_are_served_from_this_server(client):
    for name in ("barlow-500.woff2", "barlow-semi-condensed-300.woff2", "jetbrains-mono.woff2"):
        assert client.get(f"/static/display/fonts/{name}").status_code == 200, name
    html = (STATIC / "index.html").read_text()
    assert "fonts.googleapis" not in html and "/static/display/fonts/" in html


# ── the anonymous feed ────────────────────────────────────────────────

def test_the_anonymous_feed_is_off_with_the_public_pages(client):
    _seed_full(client)
    assert client.get("/display/data").status_code == 404


def test_the_anonymous_feed_shows_public_stations_without_the_private_parts(public):
    _seed_full(public)
    _post(public, int(time.time() * 1000), mac=AIR, name="Kitchen Air", air={"pm25": 4.0, "co2": 600})
    r = public.get("/display/data")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["public"] is True and d["tz"] == "UTC"
    st = d["stations"][0]
    assert re.fullmatch(r"[0-9a-f]{16}", st["id"])          # public id, not the MAC
    raw = r.text
    assert MAC not in raw and MAC.replace(":", "") not in raw
    assert str(LAT) not in raw and str(LON) not in raw       # no coordinates
    assert "tempinf" not in st["current"] and "humidityin" not in st["current"]
    assert "can_write" not in d
    # The primary-station default: the air monitor is not on the page
    # unless the owner put it there.
    assert d["air"] is None
    _finite_or_null(d)


# ── the token feed ────────────────────────────────────────────────────

def test_the_token_feed_needs_a_token_and_says_who_it_is_for(client):
    _seed_full(client)
    assert client.get("/api/display").status_code == 401
    owner = client.get("/api/display", headers=H).json()
    assert owner["can_write"] is True
    guest = client.get("/api/display", headers=_guest(client)).json()
    assert guest["can_write"] is False
    assert guest["stations"][0]["id"] == MAC
    assert guest["stations"][0]["current"]["tempinf"] == 72.0   # private mode keeps indoor


def test_the_payload_contract(client):
    _seed_full(client)
    _post(client, int(time.time() * 1000), mac=AIR, name="Kitchen Air", air={"pm25": 4.0, "co2": 600})
    d = client.get("/api/display", headers=H).json()
    _finite_or_null(d)
    assert {s["id"] for s in d["stations"]} == {MAC}            # the monitor is not a station
    assert d["air"]["pm25"] == 4.0 and d["air"]["co2"] == 600.0
    st = d["stations"][0]
    n = len(st["t"])
    assert 140 <= n <= 145                                       # 24 h of 10-minute points
    assert all(len(v) == n for v in st["series"].values())
    assert st["t"] == sorted(st["t"])
    assert st["hi"][1] >= st["lo"][1]
    assert st["gust24"] >= 9
    assert len(st["rain_hours"]) in (24, 25)
    assert all(v == 0 for v in st["rain_hours"] if v is not None)
    assert d["forecast"] == [] and d["alerts"] == []             # upstreams stubbed
    assert d["sun"] and d["sun"][0] < d["sun"][1]


def test_absent_is_not_zero(client):
    now = int(time.time() * 1000)
    for k in range(0, 30, 3):
        _post(client, now - k * 600_000, mac=THERMO, name="Shed", outdoor={"tempf": 70.0})
    d = client.get("/api/display", headers=H).json()
    c = d["stations"][0]["current"]
    assert c["tempf"] == 70.0
    for f in ("humidity", "windspeedmph", "baromrelin", "uv", "solarradiation", "dailyrainin",
              "weeklyrainin", "monthlyrainin", "yearlyrainin"):
        assert c[f] is None, f
    st = d["stations"][0]
    assert all(v is None for v in st["series"]["windspeedmph"])
    assert all(v is None for v in st["rain_hours"])
    assert st["gust24"] is None and st["press3h"] is None
    assert st["rose"] is None                                    # no vane, no rose


# ── the wind rose (2.9, for the one-piece display) ────────────────────

def test_the_wind_rose_counts_by_sector_and_speed_band():
    from app import station_display as sd
    rows = ([{"winddir": 0, "windspeedmph": 3}] * 2           # N, under 5
            + [{"winddir": 359, "windspeedmph": 12}]          # still N (wraps), 10-15
            + [{"winddir": 11.3, "windspeedmph": 5}]          # NNE starts at 11.25; 5 is the 5-10 band
            + [{"winddir": 270, "windspeedmph": 40}]          # W, 20+
            + [{"winddir": 450, "windspeedmph": 7}])          # 450 = E
    rose = sd.wind_rose(rows)
    assert rose["n"] == 6 and rose["calm"] == 0
    assert rose["sectors"][0] == [2, 0, 1, 0, 0]
    assert rose["sectors"][1] == [0, 1, 0, 0, 0]
    assert rose["sectors"][12] == [0, 0, 0, 0, 1]
    assert rose["sectors"][4] == [0, 1, 0, 0, 0]
    assert len(rose["sectors"]) == 16 and rose["edges"] == [5.0, 10.0, 15.0, 20.0]
    assert sum(map(sum, rose["sectors"])) + rose["calm"] == rose["n"]


def test_a_still_vane_draws_no_petal_and_bad_readings_are_left_out():
    from app import station_display as sd
    rows = ([{"winddir": 200, "windspeedmph": 0.0}] * 5       # calm: the vane's last position
            + [{"winddir": 90, "windspeedmph": 6}]
            + [{"winddir": None, "windspeedmph": 6},          # no direction
               {"winddir": 90, "windspeedmph": None},         # no speed
               {"winddir": float("nan"), "windspeedmph": 6},
               {"winddir": 90, "windspeedmph": -1}])          # a glitch, not a gale
    rose = sd.wind_rose(rows)
    assert rose["calm"] == 5 and rose["n"] == 6
    assert sum(map(sum, rose["sectors"])) == 1 and rose["sectors"][4][1] == 1
    assert sum(rose["sectors"][9]) == 0                       # nothing from SSW


def test_too_few_wind_readings_is_no_rose():
    from app import station_display as sd
    assert sd.wind_rose([]) is None
    assert sd.wind_rose([{"winddir": 10, "windspeedmph": 4}] * 2) is None
    assert sd.wind_rose([{"winddir": 10, "windspeedmph": 4}] * 3) is not None


def test_the_payload_carries_the_rose(client):
    _seed_full(client)
    st = client.get("/api/display", headers=H).json()["stations"][0]
    rose = st["rose"]
    assert rose is not None and len(rose["sectors"]) == 16
    assert sum(map(sum, rose["sectors"])) + rose["calm"] == rose["n"] > 0


def test_the_payload_is_built_once_per_window(client, monkeypatch):
    from app import station_display as sd
    _seed_full(client)
    calls = []
    real = sd.build

    async def counting(*a, **k):
        calls.append(1)
        return await real(*a, **k)
    monkeypatch.setattr(sd, "build", counting)
    for _ in range(3):
        assert client.get("/api/display", headers=H).status_code == 200
    assert len(calls) == 1


# ── alerts ────────────────────────────────────────────────────────────

def test_alerts_are_real_current_and_trimmed_for_the_public(public, monkeypatch):
    from app import station_display as sd
    _seed_full(public)
    soon = datetime.fromtimestamp(time.time() + 3600, timezone.utc).isoformat()
    gone = datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat()

    async def fake(lat, lon):  # noqa: ANN001
        return [
            {"event": "Heat Advisory", "status": "Actual", "ends": soon, "severity": "Moderate",
             "headline": "Heat Advisory for Central Maricopa County"},
            {"event": "Flash Flood Warning", "status": "Actual", "ends": soon, "severity": "Severe",
             "headline": "Flash Flood Warning for Chandler"},
            {"event": "Wind Advisory", "status": "Actual", "ends": gone, "severity": "Moderate"},
            {"event": "Test Message", "status": "Test", "ends": soon},
        ]
    monkeypatch.setattr(sd, "_fetch_alerts", fake)
    pub = public.get("/display/data").json()["alerts"]
    assert [a["event"] for a in pub] == ["Flash Flood Warning", "Heat Advisory"]   # warnings first
    assert pub[0]["warning"] is True
    assert all("headline" not in a for a in pub)              # county names stay off the public feed
    sd._reset_for_tests()
    monkeypatch.setattr(sd, "_fetch_alerts", fake)
    priv = public.get("/api/display", headers=H).json()["alerts"]
    assert priv[0]["headline"] == "Flash Flood Warning for Chandler"


# ── the arithmetic ────────────────────────────────────────────────────

def test_downsample_keeps_peaks_and_gaps():
    from app import station_display as sd
    start = 1_800_000_000_000
    rows = [{"dateutc": start + 60_000, "tempf": 60.0, "windgustmph": 5.0, "windgustmph_max": 12.0},
            {"dateutc": start + 120_000, "tempf": 62.0, "windgustmph": 6.0, "windgustmph_max": 18.0},
            {"dateutc": start + 1_260_000, "tempf": float("nan")}]
    t, s = sd.downsample(rows, start, start + 1_800_000)
    assert len(t) == 3
    assert s["tempf"] == [61.0, None, None]                   # NaN is no reading
    assert s["windgustmph"] == [18.0, None, None]              # the bucket's peak, not its mean


def test_rain_by_hour_reads_the_day_total_and_the_counter():
    from app import station_display as sd
    tz = timezone.utc
    start = int(datetime(2026, 7, 1, 22, 0, tzinfo=tz).timestamp() * 1000)
    end = start + 3 * 3_600_000
    day = [{"dateutc": start + 10 * 60_000, "dailyrainin": 0.10},
           {"dateutc": start + 40 * 60_000, "dailyrainin": 0.30},      # +0.20 in hour 0
           {"dateutc": start + 3_600_000 + 50 * 60_000, "dailyrainin": 0.35},  # +0.05 in hour 1
           {"dateutc": start + 2 * 3_600_000 + 5 * 60_000, "dailyrainin": 0.0},   # midnight reset
           {"dateutc": start + 2 * 3_600_000 + 30 * 60_000, "dailyrainin": 0.04}]
    bars = sd.rain_by_hour(day, start, end, tz)
    assert bars[:3] == [0.2, 0.05, 0.04]
    counter = [{"dateutc": start + 5 * 60_000, "yearlyrainin": 20.0},
               {"dateutc": start + 35 * 60_000, "yearlyrainin": 20.12}]
    assert sd.rain_by_hour(counter, start, end, tz)[0] == 0.12


def test_pressure_trend_needs_three_hours():
    from app import station_display as sd
    t0 = 1_800_000_000_000
    times = [t0 + i * 600_000 for i in range(20)]
    press = [29.90 + i * 0.005 for i in range(20)]
    assert sd.pressure_trend(times, press) == pytest.approx(0.09, abs=1e-6)
    assert sd.pressure_trend(times[:10], press[:10]) is None   # under 3 h of history


def test_day_extremes_use_the_bucket_range():
    from app import station_display as sd
    rows = [{"dateutc": 1000, "tempf": 70.0, "tempf_max": 74.0, "tempf_min": 68.0},
            {"dateutc": 2000, "tempf": 65.0, "tempf_max": 66.0, "tempf_min": 61.5},
            {"dateutc": 500, "tempf": 99.0}]                          # before midnight
    hi, lo = sd.day_extremes(rows, 900)
    assert hi == [1000, 74.0] and lo == [2000, 61.5]


# ── review fixes (CodeRabbit, PR #129) ────────────────────────────────

def test_a_station_made_private_leaves_the_public_feed_at_once(public):
    _seed_full(public)
    now = int(time.time() * 1000)
    for k in range(0, 12, 2):
        _post(public, now - k * 600_000, mac=THERMO, name="Shed", outdoor={"tempf": 70.0})
    r = public.put("/api/public-dashboard", headers=H, json={"macs": "all"})
    assert r.status_code == 200, r.text
    assert len(public.get("/display/data").json()["stations"]) == 2
    r = public.put("/api/public-dashboard", headers=H, json={"macs": MAC})
    assert r.status_code == 200, r.text
    names = [s["name"] for s in public.get("/display/data").json()["stations"]]
    assert names == ["Backyard"], names                      # no cache window for "Shed"


def test_a_failed_forecast_is_not_retried_on_every_build(client, monkeypatch):
    from app import station_display as sd
    _seed_full(client)
    calls = []

    async def down(lat, lon):  # noqa: ANN001
        calls.append(1)
        return None
    monkeypatch.setattr(sd, "_fetch_forecast", down)
    assert client.get("/api/display", headers=H).json()["forecast"] == []
    sd._CACHE.clear()                                         # force a second build
    assert client.get("/api/display", headers=H).json()["forecast"] == []
    assert len(calls) == 1                                    # the failure was remembered


def test_a_remembered_forecast_failure_retries_after_the_short_delay(client, monkeypatch):
    import asyncio
    from app import station_display as sd
    calls = []

    async def down(lat, lon):  # noqa: ANN001
        calls.append(1)
        return None
    monkeypatch.setattr(sd, "_fetch_forecast", down)
    assert asyncio.run(sd.forecast((33.3, -111.9))) == []
    assert asyncio.run(sd.forecast((33.3, -111.9))) == []
    assert len(calls) == 1                                    # inside the retry delay
    at, val = sd._FORECAST[(33.3, -111.9)]
    sd._FORECAST[(33.3, -111.9)] = (at - sd.FORECAST_RETRY_S - 1, val)
    asyncio.run(sd.forecast((33.3, -111.9)))
    assert len(calls) == 2                                    # retried, not held for the full TTL


def test_a_counter_only_gauge_gets_its_day_and_hour(client):
    """An SDR or LilyGO station posts only its running counter. The display
    used to show no Rain today for it (seen on the own box's AWN SDR row,
    2026-11-05); the day and hour now come from the rain ledger, like /current."""
    now = int(time.time() * 1000)
    for k, total in ((20, 10.00), (10, 10.05), (0, 10.12)):
        _post(client, now - k * 60_000, mac=THERMO, name="SDR",
              outdoor={"tempf": 70.0}, rain={"yearly_in": total})
    cur = client.get(f"/api/devices/{THERMO}/current", headers=H).json()
    d = client.get("/api/display", headers=H).json()
    c = d["stations"][0]["current"]
    assert c["dailyrainin"] is not None
    assert c["dailyrainin"] == pytest.approx(cur["dailyrainin"])
    assert c["hourlyrainin"] == pytest.approx(cur["hourlyrainin"])
    _finite_or_null(d)


def test_the_week_month_and_year_of_rain_match_current(client):
    """2.9 (Volney, 11-08): the display shows rain for the week, month and
    year. They are the numbers /current serves, through the same fill, so
    a counter-only gauge's lifetime counter (10.12) is never shown as the
    year: the year is what fell since the first reading on file."""
    now = int(time.time() * 1000)
    for k, total in ((20, 10.00), (10, 10.05), (0, 10.12)):
        _post(client, now - k * 60_000, mac=THERMO, name="SDR",
              outdoor={"tempf": 70.0}, rain={"yearly_in": total})
    cur = client.get(f"/api/devices/{THERMO}/current", headers=H).json()
    c = client.get("/api/display", headers=H).json()["stations"][0]["current"]
    for f in ("weeklyrainin", "monthlyrainin", "yearlyrainin"):
        assert cur[f] is not None, f
        assert c[f] == pytest.approx(cur[f]), f
    # At most what fell across these three readings (less when the run
    # straddles New Year: the earlier readings belong to last year), and
    # never the counter itself.
    assert 0 <= c["yearlyrainin"] <= 0.12 + 1e-6
    assert c["yearlyrainin"] != pytest.approx(10.12)


def test_a_lifetime_counter_is_never_served_as_the_year(client, monkeypatch):
    """When the ledger cannot give the year (it raised, or has no answer),
    a counter-only gauge's raw counter must not stand in for it: 10.12 is
    the sensor's lifetime, not this year. The year is null on the display
    and on /current, and the counter is still there as totalrainin."""
    from app import db, station_display as sd
    now = int(time.time() * 1000)
    _post(client, now, mac=THERMO, name="SDR",
          outdoor={"tempf": 70.0}, rain={"yearly_in": 10.12})

    async def no_year(mac, tz_name="UTC"):
        return {"hourly_in": 0.0, "daily_in": 0.05, "weekly_in": None,
                "monthly_in": None, "yearly_in": None}

    async def broken(mac, tz_name="UTC"):
        raise RuntimeError("ledger unavailable")

    for stub in (no_year, broken):
        monkeypatch.setattr(db, "rain_rollups", stub)
        sd._reset_for_tests()
        cur = client.get(f"/api/devices/{THERMO}/current", headers=H).json()
        assert cur["yearlyrainin"] is None, stub.__name__
        assert cur["totalrainin"] == pytest.approx(10.12)
        c = client.get("/api/display", headers=H).json()["stations"][0]["current"]
        assert c["yearlyrainin"] is None, stub.__name__


def test_a_station_that_posts_its_own_periods_keeps_them(client):
    now = int(time.time() * 1000)
    _post(client, now, mac=THERMO, name="AWN", outdoor={"tempf": 70.0},
          rain={"hourly_in": 0.0, "daily_in": 0.1, "weekly_in": 0.4,
                "monthly_in": 1.2, "yearly_in": 8.3})
    c = client.get("/api/display", headers=H).json()["stations"][0]["current"]
    assert (c["weeklyrainin"], c["monthlyrainin"], c["yearlyrainin"]) == (0.4, 1.2, 8.3)


def test_the_feels_like_line_fits_its_tile():
    """Short enough for the tile at 1280x800, and named by the air
    temperature, not the sign of the difference: dry heat reads a heat
    index BELOW the air (99.3°F at 15% is 95.1), which is not wind chill."""
    js = (STATIC / "display.js").read_text()
    assert "Heat index or wind chill" not in js
    for line in ("Heat index", "Wind chill", "Same as the air"):
        assert line in js
    assert "c.tempf >= 80" in js and "c.tempf <= 50" in js
    assert "fd >= 1 ?" not in js


def test_an_older_answer_never_replaces_a_newer_one():
    """Requests start every REFRESH_MS whether or not the last one
    answered, so at 10 s a slow answer can land after a newer one. Each
    request is numbered; an older answer is dropped before it touches D,
    and an older failure does not mark a live page as reconnecting
    (CodeRabbit, PR #177)."""
    js = (STATIC / "display.js").read_text()
    body = js[js.index("function load() {"):]
    body = body[:body.index("\n  }\n")]
    assert "var seq = ++loadSeq;" in body
    # Before any status message, so a late 404 cannot cover live readings.
    answered = body[body.index("fetch(url, opts).then(function (r) {"):]
    assert answered.index("if (seq < shownSeq) return null;") < answered.index("r.status === 401")
    guard = "if (!data || seq < shownSeq) return;"
    assert guard in body
    assert body.index(guard) < body.index("shownSeq = seq;", body.index(guard)) < body.index("D = data;")
    # A status message is an answer on screen too: an older 200 that lands
    # after "This display link no longer works" stays off it.
    for status in ("r.status === 401", "r.status === 404"):
        branch = answered[answered.index(status):]
        assert "shownSeq = seq;" in branch[:branch.index("return null;")], status
    failed = body[body.index(".catch(function () {"):]
    assert failed.index("if (seq < shownSeq) return;") < failed.index('classList.add("dead")')


def test_the_rain_chart_carries_the_week_month_and_year():
    """The page reads the three periods the feed now serves, leaves out a
    period that is absent (never a 0.00), and draws no row when there is
    none: a station with no gauge keeps its plain "No rain gauge" panel."""
    js = (STATIC / "display.js").read_text()
    for f in ("c.weeklyrainin", "c.monthlyrainin", "c.yearlyrainin"):
        assert f in js, f
    body = js[js.index("function rainTotals(c)"):]
    body = body[:body.index("\n  }\n")]
    assert ".filter(function (p) { return has(p[1]); })" in body
    assert 'parts.length ? ' in body and ': ""' in body
    assert ".chart .tot" in (STATIC / "index.html").read_text()


def test_a_stale_strip_during_an_outage_is_kept_and_retried_once_per_delay(monkeypatch):
    """An expired strip plus a failing upstream: the strip is served and
    the fetch is not retried on the very next build (CodeRabbit, PR #146)."""
    import asyncio as _a
    from app import station_display as sd
    key = (33.3, -111.94)
    strip = [{"date": "2026-11-07", "hi": 80.0, "lo": 55.0}]
    sd._FORECAST.clear()
    sd._FORECAST[key] = (time.time() - sd.FORECAST_TTL_S - 60, strip)
    calls = []

    async def failing(lat, lon):
        calls.append((lat, lon))
        return None

    monkeypatch.setattr(sd, "_fetch_forecast", failing)
    assert _a.run(sd.forecast(key)) == strip
    assert _a.run(sd.forecast(key)) == strip
    assert len(calls) == 1
    sd._FORECAST.clear()


def test_yesterday_is_never_todays_forecast(monkeypatch):
    """2.9 pre-release review: the first day of the strip is drawn as
    "Today", and a strip kept through an outage (or just past midnight)
    still began with yesterday. Days before the PLACE's own date go; the
    server's date is not the place's."""
    import asyncio as _a
    from app import station_display as sd
    key = (33.3, -111.94)
    strip = [{"day": f"2026-11-{d:02d}", "hi": 80.0, "lo": 55.0} for d in (7, 8, 9)]
    at = {"now": 0.0}
    monkeypatch.setattr(sd.time, "time", lambda: at["now"])

    async def failing(lat, lon):
        return None
    monkeypatch.setattr(sd, "_fetch_forecast", failing)

    def days(iso, offset):
        at["now"] = __import__("datetime").datetime.fromisoformat(iso + "+00:00").timestamp()
        sd._FORECAST.clear()
        sd._FORECAST[key] = (at["now"] - 60, strip)
        sd._FORECAST_ZONE[key] = sd._place_zone({"utc_offset_seconds": offset})
        return [d["day"][-2:] for d in _a.run(sd.forecast(key))]
    assert days("2026-11-08T05:00:00", -7 * 3600) == ["07", "08", "09"]      # still the 7th there
    assert days("2026-11-08T07:30:00", -7 * 3600) == ["08", "09"]
    assert days("2026-11-08T15:00:00", -7 * 3600) == ["08", "09"]
    assert days("2026-11-12T15:00:00", -7 * 3600) == []
    # The outage path returns the kept strip too.
    sd._FORECAST[key] = (at["now"] - sd.FORECAST_TTL_S - 60, strip)
    at["now"] -= 4 * 86400
    sd._FORECAST[key] = (at["now"] - sd.FORECAST_TTL_S - 60, strip)
    assert [d["day"][-2:] for d in _a.run(sd.forecast(key))] == ["08", "09"]


def test_a_strip_kept_through_a_clock_change_keeps_its_own_midnight(monkeypatch):
    """CodeRabbit, PR #180: New York on 2026-11-01. The strip was fetched
    at UTC-4; the clocks go back; at 23:30 that evening (04:30 UTC on the
    2nd) the old offset already said the 2nd and dropped the day the
    screen was in."""
    import asyncio as _a
    from datetime import datetime
    from app import station_display as sd
    key = (40.71, -74.01)
    strip = [{"day": f"2026-11-{d:02d}", "hi": 60.0, "lo": 45.0} for d in (1, 2, 3)]
    at = {"now": 0.0}
    monkeypatch.setattr(sd.time, "time", lambda: at["now"])

    async def failing(lat, lon):
        return None
    monkeypatch.setattr(sd, "_fetch_forecast", failing)

    def days(iso, body):
        at["now"] = datetime.fromisoformat(iso + "+00:00").timestamp()
        sd._FORECAST_ZONE[key] = sd._place_zone(body)
        sd._FORECAST[key] = (at["now"] - sd.FORECAST_TTL_S - 60, strip)
        return [d["day"][-2:] for d in _a.run(sd.forecast(key))]
    named = {"timezone": "America/New_York", "utc_offset_seconds": -4 * 3600}
    assert days("2026-11-01T04:30:00", named) == ["01", "02", "03"]
    assert days("2026-11-02T04:30:00", named) == ["01", "02", "03"]
    assert days("2026-11-02T05:30:00", named) == ["02", "03"]
    # A name this machine does not know falls back to the offset; nonsense
    # and nothing leave the strip alone.
    assert days("2026-11-02T04:30:00", {**named, "timezone": "Mars/Base"}) == ["02", "03"]
    for body in ({}, {"timezone": "Mars/Base", "utc_offset_seconds": 1e9}, {"timezone": 7}):
        assert sd._place_zone(body) is None
    sd._reset_for_tests()
