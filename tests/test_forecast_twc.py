"""TWC forecast source — transform mapping and endpoint fallback ladder."""
import pytest

_H = {"Authorization": "Bearer test-api-token"}

TWC_FIXTURE = {
    "validTimeLocal": ["2026-08-12T07:00:00-0700", "2026-08-13T07:00:00-0700"],
    "calendarDayTemperatureMax": [None, 108],      # day-0 null after 3pm
    "calendarDayTemperatureMin": [84, 86],
    "temperatureMax": [106, 108],
    "temperatureMin": [84, 86],
    "daypart": [{
        # Interleaved day/night halves; day-0's day half already null.
        "precipChance": [None, 10, 30, 20],
        "windSpeed": [None, 12, 18, 9],
        "windDirection": [None, 200, 240, 180],
        "iconCode": [None, 33, 38, 29],
    }],
}


def test_transform_maps_to_open_meteo_shape():
    from app import forecast_twc
    out = forecast_twc.transform(TWC_FIXTURE)
    d = out["daily"]
    assert out["source"] == "twc"
    assert d["time"] == ["2026-08-12", "2026-08-13"]
    # Day-0 calendar max is null → falls back to temperatureMax.
    assert d["temperature_2m_max"] == [106.0, 108.0]
    assert d["temperature_2m_min"] == [84.0, 86.0]
    # Worst precip chance of the surviving halves; peak wind.
    assert d["precipitation_probability_max"] == [10, 30]
    assert d["wind_speed_10m_max"] == [12.0, 18.0]
    # Day-0 daytime direction/icon null → night half used.
    assert d["wind_direction_10m_dominant"] == [200.0, 240.0]
    # Icon 33 (fair/night) → WMO 1; icon 38 (t-storm) → 95.
    assert d["weather_code"] == [1, 95]


def test_qpf_halves_add_into_precipitation_sum_and_a_silent_day_stays_none():
    """2.6: TWC forecasts are archived for the scorecard, which grades rain
    calls from precipitation_sum. The two 12 h amounts add; a day whose
    halves are both null is None, not a dry call."""
    from app import forecast_twc
    assert forecast_twc.transform(TWC_FIXTURE)["daily"]["precipitation_sum"] == [None, None]
    fx = dict(TWC_FIXTURE)
    fx["daypart"] = [dict(TWC_FIXTURE["daypart"][0], qpf=[None, 0.1, 0.2, 0.05])]
    assert forecast_twc.transform(fx)["daily"]["precipitation_sum"] == [0.1, 0.25]


def test_icon_36_hot_maps_to_clear_not_overcast():
    """R3-89: TWC iconCode 36 is "Hot" — a hot clear day must not fall
    through to the overcast default on exactly the hottest days."""
    from app import forecast_twc
    fx = dict(TWC_FIXTURE)
    fx["daypart"] = [{"precipChance": [0, 0, 0, 0], "windSpeed": [1, 1, 1, 1],
                      "windDirection": [0, 0, 0, 0], "iconCode": [36, 36, 36, 36]}]
    out = forecast_twc.transform(fx)
    assert out["daily"]["weather_code"] == [0, 0]


def test_transform_unknown_icon_defaults_overcast():
    from app import forecast_twc
    fx = dict(TWC_FIXTURE)
    fx["daypart"] = [{"precipChance": [0, 0, 0, 0], "windSpeed": [1, 1, 1, 1],
                      "windDirection": [0, 0, 0, 0], "iconCode": [99, 99, 99, 99]}]
    out = forecast_twc.transform(fx)
    assert out["daily"]["weather_code"] == [3, 3]


@pytest.fixture()
def om_stub(monkeypatch):
    """Stub the Open-Meteo HTTP call so endpoint tests never hit the net."""
    import httpx

    class _Resp:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"daily": {"time": ["2026-08-12"], "weather_code": [0],
                              "temperature_2m_max": [100.0],
                              "temperature_2m_min": [80.0],
                              "precipitation_probability_max": [0],
                              "wind_speed_10m_max": [5.0],
                              "wind_direction_10m_dominant": [180.0]}}

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None):
            assert "open-meteo" in url
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def test_default_source_is_open_meteo_marked(client, om_stub):
    body = client.get("/api/forecast?lat=33.3&lon=-111.9", headers=_H).json()
    assert body["source"] == "open-meteo"
    assert "fallback_from" not in body
    assert "fallback_reason" not in body


def test_twc_without_key_falls_back_marked(client, om_stub):
    body = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc",
                      headers=_H).json()
    assert body["source"] == "open-meteo"
    assert body["fallback_from"] == "twc"
    # A setup gap, not an outage: the app says to add a key (2.8).
    assert body["fallback_reason"] == "no_key"


def test_twc_with_key_serves_twc(client, om_stub, monkeypatch):
    from app.config import settings
    from app import forecast_twc
    monkeypatch.setattr(settings, "wu_api_key", "k" * 32)
    async def fake_fetch(lat, lon, key):
        assert key == "k" * 32
        return forecast_twc.transform(TWC_FIXTURE)
    monkeypatch.setattr(forecast_twc, "fetch", fake_fetch)
    body = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc",
                      headers=_H).json()
    assert body["source"] == "twc"
    assert len(body["daily"]["time"]) == 2


def test_twc_failure_falls_back_to_open_meteo(client, om_stub, monkeypatch):
    """Dead key / WU outage → Open-Meteo for THIS response, marked, 200."""
    from app.config import settings
    from app import forecast_twc
    monkeypatch.setattr(settings, "wu_api_key", "k" * 32)
    async def dead(lat, lon, key):
        raise PermissionError("401")
    monkeypatch.setattr(forecast_twc, "fetch", dead)
    r = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc", headers=_H)
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "open-meteo"
    assert body["fallback_from"] == "twc"
    assert body["fallback_reason"] == "failed"


def test_bad_source_rejected(client):
    assert client.get("/api/forecast?lat=1&lon=1&source=noaa",
                      headers=_H).status_code == 422


def test_wu_key_app_managed_roundtrip(client):
    # Nothing configured.
    st = client.get("/api/config/wu-key", headers=_H).json()
    assert st == {"configured": False, "source": "none"}
    # Store (write-gated), status flips to app; value never returned.
    assert client.put("/api/config/wu-key",
                      json={"api_key": "k" * 32}).status_code == 401
    r = client.put("/api/config/wu-key", headers=_H, json={"api_key": "k" * 32})
    assert r.json()["source"] == "app"
    st = client.get("/api/config/wu-key", headers=_H).json()
    assert st["configured"] is True and "k" not in str(st.values())
    # Too-short rejected; "" clears.
    assert client.put("/api/config/wu-key", headers=_H,
                      json={"api_key": "short"}).status_code == 400
    r = client.put("/api/config/wu-key", headers=_H, json={"api_key": ""})
    assert r.json() == {"ok": True, "configured": False, "source": "none"}


def test_forecast_uses_app_stored_key(client, om_stub, monkeypatch):
    """The TWC fetch must receive the app-stored key, not just the env one."""
    from app import forecast_twc
    seen = {}
    async def spy(lat, lon, key):
        seen["key"] = key
        return forecast_twc.transform(TWC_FIXTURE)
    monkeypatch.setattr(forecast_twc, "fetch", spy)
    client.put("/api/config/wu-key", headers=_H, json={"api_key": "a" * 32})
    body = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc",
                      headers=_H).json()
    assert body["source"] == "twc"
    assert seen["key"] == "a" * 32


# ───────────────── R3-54: a 200 with an empty payload is NOT a forecast ─────────────────

def test_transform_empty_payload_raises():
    """TWC answering 200 with {} used to transform into valid-shaped all-empty
    arrays and be served as a successful "twc" response — the iOS strip went
    blank instead of falling back to Open-Meteo."""
    from app import forecast_twc
    with pytest.raises(ValueError):
        forecast_twc.transform({})
    with pytest.raises(ValueError):
        forecast_twc.transform({"validTimeLocal": []})


def test_twc_empty_200_falls_back_to_open_meteo(client, om_stub, monkeypatch):
    """Endpoint-level: the empty-payload ValueError must route through the
    blanket except into the MARKED Open-Meteo fallback."""
    from app.config import settings
    from app import forecast_twc
    monkeypatch.setattr(settings, "wu_api_key", "k" * 32)
    async def empty_200(lat, lon, key):
        return forecast_twc.transform({})       # raises like the real fetch
    monkeypatch.setattr(forecast_twc, "fetch", empty_200)
    r = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc", headers=_H)
    assert r.status_code == 200
    body = r.json()
    assert body["source"] == "open-meteo"
    assert body["fallback_from"] == "twc"


# ───────────────── R3-144: transform edge robustness ─────────────────

def test_transform_tolerates_missing_and_short_daypart():
    """`daypart` absent entirely, or its arrays shorter than validTimeLocal —
    both must degrade to None/overcast fields, never raise."""
    from app import forecast_twc
    # Absent daypart.
    fx = {k: v for k, v in TWC_FIXTURE.items() if k != "daypart"}
    out = forecast_twc.transform(fx)
    d = out["daily"]
    assert d["time"] == ["2026-08-12", "2026-08-13"]
    assert d["precipitation_probability_max"] == [None, None]
    assert d["wind_speed_10m_max"] == [None, None]
    assert d["weather_code"] == [3, 3]
    # Daypart arrays shorter than 2×days (the at() bounds guard).
    fx = dict(TWC_FIXTURE)
    fx["daypart"] = [{"precipChance": [40], "windSpeed": [7],
                      "windDirection": [90], "iconCode": [32]}]
    out = forecast_twc.transform(fx)
    d = out["daily"]
    assert d["precipitation_probability_max"] == [40, None]
    assert d["wind_speed_10m_max"] == [7.0, None]
    assert d["weather_code"] == [0, 3]


def test_transform_accepts_float_icon_codes():
    """TWC emits numericPrecision=decimal — icon codes can arrive as 33.0."""
    from app import forecast_twc
    fx = dict(TWC_FIXTURE)
    fx["daypart"] = [{"precipChance": [0, 0, 0, 0], "windSpeed": [1, 1, 1, 1],
                      "windDirection": [0, 0, 0, 0],
                      "iconCode": [33.0, 33.0, 38.0, 38.0]}]
    out = forecast_twc.transform(fx)
    assert out["daily"]["weather_code"] == [1, 95]


# ────────────────────────── written forecast (1.6) ──────────────────────────

def test_transform_carries_the_written_forecast():
    """Doren's request, 2026-08-16. The narrative and its heading already ride
    in the payload we fetch for the strip, so the card costs no extra call.

    TWC advances `daypartName` itself, which is why the app needs no sunset
    arithmetic to know whether it is showing Today or Tonight."""
    from app import forecast_twc
    fixture = dict(TWC_FIXTURE)
    fixture["daypart"] = [dict(TWC_FIXTURE["daypart"][0],
                               daypartName=[None, "Tonight", "Tomorrow",
                                            "Tomorrow night"],
                               narrative=[None,
                                          "Mainly clear skies. Low near 85F.",
                                          "A mix of clouds and sun. Hot.",
                                          "Partly cloudy. Low 84F."])]
    out = forecast_twc.transform(fixture)
    # The expired day-0 daytime half is dropped, not padded — so index 0 is
    # always "the half we are in now".
    #
    # Each entry also says which calendar DAY it belongs to (2.3): the
    # dayparts interleave day/night two per day, and the drop above destroys
    # that alignment, so the date has to be read off the index BEFORE it.
    # Tonight is still day 0's night even though day 0's daytime half is
    # gone — an entry tagged with its own position in the surviving list
    # would put it on the wrong day.
    assert out["narrative"] == [
        {"name": "Tonight", "text": "Mainly clear skies. Low near 85F.",
         "night": True, "date": "2026-08-12"},
        {"name": "Tomorrow", "text": "A mix of clouds and sun. Hot.",
         "night": False, "date": "2026-08-13"},
        {"name": "Tomorrow night", "text": "Partly cloudy. Low 84F.",
         "night": True, "date": "2026-08-13"},
    ]


def test_transform_without_narrative_is_empty_not_missing():
    """A payload with no prose must still decode — the key is always present
    so the client reads one shape from both forecast sources."""
    from app import forecast_twc
    out = forecast_twc.transform(TWC_FIXTURE)
    assert out["narrative"] == []


def test_transform_skips_blank_narrative_entries():
    from app import forecast_twc
    fixture = dict(TWC_FIXTURE)
    fixture["daypart"] = [dict(TWC_FIXTURE["daypart"][0],
                               daypartName=["Today", "Tonight", None, "X"],
                               narrative=["   ", "Clear.", "orphaned", None])]
    out = forecast_twc.transform(fixture)
    assert out["narrative"] == [{"name": "Tonight", "text": "Clear.",
                                 "night": True, "date": "2026-08-12"}]


def test_a_narrative_past_the_last_known_day_carries_no_date(): 
    """The daypart array can run longer than validTimeLocal. Such an entry
    still has prose worth showing at the top of the card, but it belongs to
    no cell in the strip — so it carries no date rather than the last day's,
    which would file a Saturday forecast under Friday."""
    from app import forecast_twc
    fixture = dict(TWC_FIXTURE)
    fixture["daypart"] = [dict(TWC_FIXTURE["daypart"][0],
                               daypartName=["Today", "Tonight", "Thu", "Thu night",
                                            "Fri", "Fri night"],
                               narrative=["a", "b", "c", "d", "e", "f"])]
    out = forecast_twc.transform(fixture)
    dated = [e for e in out["narrative"] if "date" in e]
    assert len(dated) == 4, "two known days, two halves each"
    assert [e["date"] for e in dated] == ["2026-08-12", "2026-08-12",
                                          "2026-08-13", "2026-08-13"]
    assert [e["name"] for e in out["narrative"][4:]] == ["Fri", "Fri night"]
    assert all("date" not in e for e in out["narrative"][4:])


# ── the cache (2.9): a PWS key allows ~1,500 calls a day ──────────────────
# Doren's key came back "401 API key is throttled" on 2026-12-15: every app
# refresh (about every 70 s per device) went straight to TWC.

import pytest as _pytest


@_pytest.fixture(autouse=True)
def _fresh_twc_cache():
    # The tests below call fetch() without the client fixture, whose
    # temp_env is what resets module state.
    from app import forecast_twc
    forecast_twc._reset_for_tests()
    yield
    forecast_twc._reset_for_tests()

def _counting_upstream(monkeypatch, fail=None):
    from app import forecast_twc
    calls = []
    async def upstream(lat, lon, key):
        calls.append((lat, lon))
        if fail is not None and fail():
            raise PermissionError("401")
        return forecast_twc.transform(TWC_FIXTURE)
    monkeypatch.setattr(forecast_twc, "_fetch_upstream", upstream)
    return calls


def test_one_upstream_call_serves_every_refresh_inside_the_window(monkeypatch):
    import asyncio
    from app import forecast_twc
    calls = _counting_upstream(monkeypatch)
    for _ in range(5):
        body = asyncio.run(forecast_twc.fetch(40.31778, -79.697545, "k" * 32))
        assert body["source"] == "twc"
    # Another device a few metres away shares the answer.
    asyncio.run(forecast_twc.fetch(40.3181, -79.6979, "k" * 32))
    assert len(calls) == 1


def test_callers_get_their_own_copy(monkeypatch):
    import asyncio
    from app import forecast_twc
    _counting_upstream(monkeypatch)
    first = asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    first["daily"]["time"].clear()
    again = asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    assert len(again["daily"]["time"]) == 2


def test_the_cache_expires_and_asks_again(monkeypatch):
    import asyncio
    from app import forecast_twc
    calls = _counting_upstream(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(forecast_twc, "_now", lambda: now[0])
    asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    now[0] += forecast_twc.FRESH_S - 1
    asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    assert len(calls) == 1
    now[0] += 2
    asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    assert len(calls) == 2


def test_a_failed_key_rests_before_it_is_asked_again(monkeypatch):
    import asyncio
    import pytest
    from app import forecast_twc
    failing = [True]
    calls = _counting_upstream(monkeypatch, fail=lambda: failing[0])
    now = [1000.0]
    monkeypatch.setattr(forecast_twc, "_now", lambda: now[0])
    with pytest.raises(PermissionError):
        asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    for _ in range(3):
        now[0] += 60
        with pytest.raises(forecast_twc.CoolingDown):
            asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    assert len(calls) == 1
    failing[0] = False
    now[0] += forecast_twc.COOLDOWN_S
    assert asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))["source"] == "twc"
    assert len(calls) == 2


def test_a_new_key_is_not_held_back_by_the_old_ones_rest(monkeypatch):
    import asyncio
    import pytest
    from app import forecast_twc
    calls = _counting_upstream(monkeypatch, fail=lambda: len(calls) == 1)
    with pytest.raises(PermissionError):
        asyncio.run(forecast_twc.fetch(40.3, -79.7, "a" * 32))
    assert asyncio.run(forecast_twc.fetch(40.3, -79.7, "b" * 32))["source"] == "twc"
    assert len(calls) == 2


def test_a_resting_key_still_falls_back_marked(client, om_stub, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "wu_api_key", "k" * 32)
    calls = _counting_upstream(monkeypatch, fail=lambda: True)
    for _ in range(3):
        body = client.get("/api/forecast?lat=33.3&lon=-111.9&source=twc",
                          headers=_H).json()
        assert body["source"] == "open-meteo"
        assert body["fallback_from"] == "twc"
        assert body["fallback_reason"] == "failed"
    assert len(calls) == 1


def test_overlapping_misses_share_one_upstream_call(monkeypatch):
    """Two refreshes landing together wait for one answer (CodeRabbit, PR #178)."""
    import asyncio
    from app import forecast_twc
    calls = []
    async def slow(lat, lon, key):
        calls.append(1)
        await asyncio.sleep(0.05)
        return forecast_twc.transform(TWC_FIXTURE)
    monkeypatch.setattr(forecast_twc, "_fetch_upstream", slow)
    async def both():
        return await asyncio.gather(*(forecast_twc.fetch(40.3, -79.7, "k" * 32)
                                      for _ in range(4)))
    bodies = asyncio.run(both())
    assert [b["source"] for b in bodies] == ["twc"] * 4
    assert len(calls) == 1


def test_the_tables_stay_bounded(monkeypatch):
    from app import forecast_twc
    import asyncio
    _counting_upstream(monkeypatch)
    for i in range(forecast_twc.MAX_SLOTS * 2):
        asyncio.run(forecast_twc.fetch(10 + i / 10, -79.7, "k" * 32))
    assert len(forecast_twc._CACHE) <= forecast_twc.MAX_SLOTS
    assert len(forecast_twc._LOCKS) <= forecast_twc.MAX_SLOTS + 1


def test_expired_entries_are_dropped(monkeypatch):
    import asyncio
    from app import forecast_twc
    _counting_upstream(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(forecast_twc, "_now", lambda: now[0])
    asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    now[0] += forecast_twc.FRESH_S + 1
    asyncio.run(forecast_twc.fetch(41.3, -79.7, "k" * 32))
    assert list(forecast_twc._CACHE) == [(41.3, -79.7, forecast_twc._key_id("k" * 32))]


def test_a_failure_is_logged_once_when_the_rest_starts(monkeypatch, caplog):
    import asyncio
    import logging
    import pytest
    from app import forecast_twc
    _counting_upstream(monkeypatch, fail=lambda: True)
    caplog.set_level(logging.WARNING, logger="zasder.forecast_twc")
    for _ in range(3):
        with pytest.raises((PermissionError, forecast_twc.CoolingDown)):
            asyncio.run(forecast_twc.fetch(40.3, -79.7, "k" * 32))
    warned = [r for r in caplog.records if "TWC forecast failed" in r.getMessage()]
    assert len(warned) == 1
    assert "k" * 32 not in warned[0].getMessage()


def test_a_late_success_does_not_lift_a_newer_rest(monkeypatch):
    """Place A is in flight when place B fails on the same key; A's success
    must not clear B's rest (CodeRabbit, PR #178). Events, not sleeps, order
    the steps."""
    import asyncio
    import pytest
    from app import forecast_twc
    calls = []
    async def go():
        a_in, a_go = asyncio.Event(), asyncio.Event()
        async def upstream(lat, lon, key):
            calls.append(lat)
            if lat == 1.0:                   # A: held until B has failed
                a_in.set()
                await a_go.wait()
                return forecast_twc.transform(TWC_FIXTURE)
            raise PermissionError("401")     # B: fails at once
        monkeypatch.setattr(forecast_twc, "_fetch_upstream", upstream)
        a = asyncio.create_task(forecast_twc.fetch(1.0, 1.0, "k" * 32))
        await a_in.wait()
        with pytest.raises(PermissionError):
            await forecast_twc.fetch(2.0, 2.0, "k" * 32)
        a_go.set()
        assert (await a)["source"] == "twc"
        with pytest.raises(forecast_twc.CoolingDown):
            await forecast_twc.fetch(3.0, 3.0, "k" * 32)
    asyncio.run(go())
    assert calls == [1.0, 2.0]


def test_a_waiter_keeps_its_lock_when_the_holder_is_cancelled(monkeypatch):
    """The holder is cancelled mid-request; the woken waiter and a newcomer
    must still share one call (CodeRabbit, PR #178). Events hold the holder
    in its request until the cancel, so no timing can finish it first."""
    import asyncio
    from app import forecast_twc
    calls = []
    slot = (40.3, -79.7, forecast_twc._key_id("k" * 32))
    async def go():
        entered, release = asyncio.Event(), asyncio.Event()
        async def upstream(lat, lon, key):
            calls.append(1)
            entered.set()
            await release.wait()
            # Stay in flight for a few turns (scheduling, not wall time), so
            # a caller on a second lock would really overlap this one.
            for _ in range(5):
                await asyncio.sleep(0)
            return forecast_twc.transform(TWC_FIXTURE)
        monkeypatch.setattr(forecast_twc, "_fetch_upstream", upstream)
        holder = asyncio.create_task(forecast_twc.fetch(40.3, -79.7, "k" * 32))
        await entered.wait()                 # the holder is in its request
        waiter = asyncio.create_task(forecast_twc.fetch(40.3, -79.7, "k" * 32))
        while forecast_twc._USERS.get(slot, 0) < 2:
            await asyncio.sleep(0)           # the waiter is queued on the lock
        holder.cancel()
        # One turn: the holder unwinds and releases, which schedules the
        # waiter's wake-up AFTER this task, so the prune below lands in the
        # gap before the waiter resumes.
        await asyncio.sleep(0)
        assert holder.cancelled()
        forecast_twc._prune(forecast_twc._now())
        newcomer = asyncio.create_task(forecast_twc.fetch(40.3, -79.7, "k" * 32))
        release.set()
        bodies = await asyncio.gather(waiter, newcomer)
        assert [b["source"] for b in bodies] == ["twc", "twc"]
    asyncio.run(go())
    # the cancelled holder's call + ONE shared by the waiter and the newcomer
    assert len(calls) == 2
