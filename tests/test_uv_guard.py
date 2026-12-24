"""UV without sun (2.9, matt151617's mirror PR #11).

A high UV index beside almost no solar radiation is a corrupted message
or a failing sensor. The guard nulls uv alone, counts the drop for Sensor
checks, and stands down when the station's solar sensor has shown no
daylight for two days (a dead solar sensor reads 0 at noon).
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone

import pytest

os.environ.setdefault("API_TOKEN", "test-api-token-0123456789abcdef0123")

from app import ingest  # noqa: E402

H = {"Authorization": "Bearer test-api-token"}
IH = {"Authorization": "Bearer test-ingest-token", "Content-Type": "application/json"}
MAC = "AA:BB:CC:00:00:E7"

RULE = dict(high_uv=5.0, high_max_solar=100.0, dark_uv=2.0, dark_max_solar=10.0)


@pytest.fixture(autouse=True)
def _fresh_solar_memo():
    ingest._SOLAR_ALIVE.clear()
    yield
    ingest._SOLAR_ALIVE.clear()


def test_the_rule_is_matts_plus_the_dark_case():
    why = lambda uv, solar: ingest._uv_glitch_reason(uv, solar, **RULE)  # noqa: E731
    # Matt's rule, on its boundaries.
    assert why(5.0, 99.9) == "low-sun"
    assert why(11.0, 0.0) == "low-sun"
    assert why(5.0, 100.0) is None
    assert why(4.9, 50.0) is None
    # The dark case: a false UV 3 at midnight, which Matt's rule misses.
    assert why(3.0, 0.0) == "dark"
    assert why(2.0, 9.9) == "dark"
    assert why(2.0, 10.0) is None
    assert why(1.9, 0.0) is None
    # Real weather is never judged: a bright noon, a dim dawn, a zero.
    assert why(9.0, 950.0) is None
    assert why(1.0, 40.0) is None
    assert why(0.0, 0.0) is None


def test_a_missing_or_junk_value_is_never_judged():
    why = lambda uv, solar: ingest._uv_glitch_reason(uv, solar, **RULE)  # noqa: E731
    assert why(8.0, None) is None       # no solar sensor: UV stays
    assert why(None, 0.0) is None
    assert why("junk", 0.0) is None
    assert why(8.0, "junk") is None
    assert why(True, 0.0) is None


def test_a_threshold_of_zero_turns_its_case_off():
    off_high = dict(RULE, high_uv=0.0, dark_uv=0.0)
    assert ingest._uv_glitch_reason(9.0, 0.0, **off_high) is None
    only_high = dict(RULE, dark_uv=0.0)
    assert ingest._uv_glitch_reason(3.0, 0.0, **only_high) is None
    assert ingest._uv_glitch_reason(9.0, 0.0, **only_high) == "low-sun"


def _post(client, minutes_ago, uv, solar, tempf=71.0):
    ts = datetime.fromtimestamp(time.time() - minutes_ago * 60, timezone.utc)
    block = {}
    if uv is not None:
        block["uv"] = uv
    if solar is not None:
        block["radiation_wm2"] = solar
    r = client.post("/ingest/custom", headers=IH, json={
        "device": {"id": MAC, "name": "Yard"},
        "timestamp_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "outdoor": {"tempf": tempf},
        "solar": block})
    assert r.status_code in (200, 201, 202), r.text


def _rows(client):
    body = client.get(f"/api/devices/{MAC}/history?hours=6&limit=100",
                      headers=H).json()
    rows = body.get("rows", body) if isinstance(body, dict) else body
    return sorted(rows, key=lambda r: r["dateutc"])


def _refused(client):
    body = client.get(f"/api/devices/{MAC}/sensor-health", headers=H).json()
    return {r["field"]: r["rejected"] for r in body["fields"]}


def test_a_spike_loses_its_uv_and_keeps_the_rest(client):
    _post(client, 40, 6.0, 800.0)             # daylight: the sensor works
    _post(client, 30, 9.0, 20.0, tempf=72.5)  # Matt's spike
    _post(client, 20, 3.0, 0.0, tempf=73.5)   # the dark case
    _post(client, 10, 1.0, 60.0)              # dusk, real
    rows = _rows(client)
    assert [r.get("uv") for r in rows] == [6.0, None, None, 1.0]
    # Only uv went: the temperature and the solar value are the station's.
    assert [r.get("tempf") for r in rows] == [71.0, 72.5, 73.5, 71.0]
    assert [r.get("solarradiation") for r in rows] == [800.0, 20.0, 0.0, 60.0]
    assert _refused(client)["uv"] == 2


def test_a_dead_solar_sensor_never_costs_good_uv(client):
    """No daylight stored in two days: solar 0 at noon is the sensor, and
    the UV beside it is the only truth the station has."""
    _post(client, 30, 7.0, 0.0)
    _post(client, 20, 8.0, 0.0)
    assert [r.get("uv") for r in _rows(client)] == [7.0, 8.0]
    assert _refused(client).get("uv", 0) == 0


def test_daylight_older_than_the_window_is_no_proof(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "ingest_uv_daylight_hours", 0.25)
    _post(client, 40, 6.0, 800.0)             # 40 min ago: outside 15 min
    _post(client, 5, 9.0, 0.0)
    assert _rows(client)[-1].get("uv") == 9.0


def test_the_off_switch_stores_uv_as_posted(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "ingest_uv_solar_guard", False)
    _post(client, 40, 6.0, 800.0)
    _post(client, 30, 9.0, 20.0)
    assert _rows(client)[-1].get("uv") == 9.0
    assert _refused(client).get("uv", 0) == 0


def test_a_station_without_a_solar_sensor_is_untouched(client):
    _post(client, 30, 9.0, None)
    assert _rows(client)[-1].get("uv") == 9.0


def test_the_daylight_answer_is_remembered_and_bounded(client):
    _post(client, 40, 6.0, 800.0)
    _post(client, 30, 9.0, 20.0)
    assert ingest._SOLAR_ALIVE[MAC][1] is True
    for i in range(ingest._SOLAR_ALIVE_MAX + 5):
        ingest._SOLAR_ALIVE.setdefault(f"m{i}", (time.monotonic(), True))
    asyncio.run(ingest._solar_sensor_alive("AA:BB:CC:00:00:E8",
                                           int(time.time() * 1000)))
    assert len(ingest._SOLAR_ALIVE) <= ingest._SOLAR_ALIVE_MAX
