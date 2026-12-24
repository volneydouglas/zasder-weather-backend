"""Govee cloud source (2.0): the GoveeLife H5140 CO₂ monitor through
Govee's Platform API. The rules this file pins:

  · the key rides a header and never an error message;
  · the H5140 reports Fahrenheit without saying so and is stored as is;
    a listing that declares Celsius is converted;
  · an offline monitor's cached numbers are not air: skipped;
  · no timestamp on the wire, so an unchanged reading is the cache
    repeating itself and is skipped, but never for longer than
    REPOST_AFTER_S;
  · temperature and humidity are INDOOR (a CO₂ monitor is in a room);
  · the device is a `5D:5D:08:…` air monitor, stable per device id.
"""
from __future__ import annotations

import asyncio
import os
import sys

import httpx
import pytest

os.environ.setdefault("API_TOKEN", "test-api-token")

from app.govee_cloud_client import GoveeCloudClient, GoveeCloudError  # noqa: E402
from app.govee_cloud_poller import (  # noqa: E402
    REPOST_AFTER_S, build_payload, capability_values,
    is_air_monitor_listing, parse_device_ids, synth_mac,
    temperature_is_celsius)

DEV_ID = "12:BC:AC:27:6E:02:6C:7C"
LISTING = {"sku": "H5140", "device": DEV_ID, "deviceName": "Office CO2",
           "type": "devices.types.air_quality_monitor",
           "capabilities": [
               {"type": "devices.capabilities.property", "instance": "sensorTemperature"},
               {"type": "devices.capabilities.property", "instance": "sensorHumidity"},
               {"type": "devices.capabilities.property", "instance": "carbonDioxideConcentration"}]}


def state(co2=620, temp=69.26, hum=49.9, online=1, pm25=None):
    caps = [
        {"type": "devices.capabilities.online", "instance": "online", "state": {"value": online}},
        {"type": "devices.capabilities.property", "instance": "sensorTemperature", "state": {"value": temp}},
        {"type": "devices.capabilities.property", "instance": "sensorHumidity", "state": {"value": hum}},
        {"type": "devices.capabilities.property", "instance": "carbonDioxideConcentration", "state": {"value": co2}},
    ]
    if pm25 is not None:
        caps.append({"type": "devices.capabilities.property", "instance": "pm25", "state": {"value": pm25}})
    return {"sku": "H5140", "device": DEV_ID, "capabilities": caps}


# ───────────────────────── transform ─────────────────────────

def test_h5140_reading_lands_as_an_indoor_air_device():
    p = build_payload(DEV_ID, LISTING, state())
    assert p["source"] == "govee"
    assert p["device"] == {"id": synth_mac(DEV_ID), "name": "Office CO2", "model": "H5140"}
    assert p["air"] == {"co2": 620.0}
    assert p["indoor"] == {"tempf": 69.3, "humidity": 50}      # Fahrenheit as reported
    assert "outdoor" not in p
    assert p["timestamp_utc"].endswith("+00:00")


def test_synth_mac_is_the_air_family_and_stable():
    m = synth_mac(DEV_ID)
    assert m.startswith("5D5D08") and len(m) == 12
    assert synth_mac(DEV_ID.lower()) == m
    assert synth_mac("AA:BB:CC:DD:EE:FF:00:11") != m
    from app import db
    assert db.is_air_monitor(m)


def test_a_celsius_listing_is_converted_and_the_h5140_is_not():
    metric = dict(LISTING, sku="H5XXX", capabilities=[
        {"instance": "sensorTemperature", "parameters": {"unit": "unit.celsius"}}])
    assert temperature_is_celsius(metric)
    assert build_payload(DEV_ID, metric, state(temp=20.7))["indoor"]["tempf"] == 69.3
    assert not temperature_is_celsius(LISTING)
    assert build_payload(DEV_ID, LISTING, state(temp=69.26))["indoor"]["tempf"] == 69.3


def test_an_offline_monitor_reports_nothing():
    assert build_payload(DEV_ID, LISTING, state(online=0)) is None
    assert build_payload(DEV_ID, LISTING, {"capabilities": []}) is None


def test_pm25_rides_along_on_a_model_that_has_it():
    p = build_payload(DEV_ID, LISTING, state(pm25=3.4))
    assert p["air"] == {"co2": 620.0, "pm25": 3.4}


def test_capability_values_unwrap_the_shapes_govee_uses():
    caps = {"capabilities": [
        {"instance": "a", "state": {"value": 1}},
        {"instance": "b", "state": {"currentTemperature": 70.5}},
        {"instance": "c", "state": {"nested": {"value": 2}}},      # unknown key: dropped
        {"instance": "d", "state": None},
        {"state": {"value": 9}}]}                                  # no instance
    assert capability_values(caps) == {"a": 1, "b": 70.5}


def test_listing_filter_and_device_id_parse():
    assert is_air_monitor_listing(LISTING)
    assert is_air_monitor_listing({"capabilities": [{"instance": "pm25"}]})
    assert not is_air_monitor_listing({"type": "devices.types.light", "capabilities": []})
    assert parse_device_ids(" aa:bb, cc:dd ;aa:bb,") == ["AA:BB", "CC:DD"]
    assert parse_device_ids(None) == []


# ───────────────────────── client ─────────────────────────

def _patch_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*a, **kw):
        kw["transport"] = transport
        return original(*a, **kw)
    monkeypatch.setattr(httpx, "AsyncClient", patched)


async def test_the_key_rides_a_header_and_never_an_error(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers.get("Govee-API-Key")
        seen["path"] = request.url.path
        if request.url.path.endswith("/device/state"):
            seen["body"] = request.read().decode()
            return httpx.Response(401, json={"code": 401, "message": "unauthorized"})
        return httpx.Response(200, json={"code": 200, "message": "success",
                                         "data": [LISTING]})
    _patch_transport(monkeypatch, handler)
    client = GoveeCloudClient("secret-key-123")
    assert await client.list_devices() == [LISTING]
    assert seen["key"] == "secret-key-123"
    with pytest.raises(GoveeCloudError) as e:
        await client.device_state("H5140", DEV_ID)
    assert "secret-key-123" not in str(e.value)
    assert "401" in str(e.value) and "/device/state" in str(e.value)
    assert '"sku": "H5140"' in seen["body"] and DEV_ID in seen["body"]


async def test_a_200_with_an_error_code_is_an_error(monkeypatch):
    _patch_transport(monkeypatch, lambda r: httpx.Response(
        200, json={"code": 429, "message": "too many requests"}))
    with pytest.raises(GoveeCloudError, match="429"):
        await GoveeCloudClient("k").list_devices()


# ───────────────────────── poller ─────────────────────────

class FakeClient:
    def __init__(self, listings, states):
        self.listings = listings
        self.states = states
        self.calls: list[str] = []

    async def list_devices(self):
        self.calls.append("list")
        return self.listings

    async def device_state(self, sku, device):
        self.calls.append(f"state {device}")
        return self.states[device]


def _fresh_db(temp_env):
    import importlib
    for mod in ("app.config", "app.db", "app.ingest", "app.govee_cloud_poller"):
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    from app import db
    asyncio.run(db.init_db())
    return db


def test_poller_posts_a_change_and_skips_the_cache_repeating_itself(temp_env, monkeypatch):
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    states = {DEV_ID: state()}
    fake = FakeClient([LISTING, {"sku": "H6001", "device": "LIGHT", "type": "devices.types.light"}],
                      states)
    poller = gcp.GoveeCloudPoller(fake, 60, None, "Study")

    async def run():
        await poller._discover()
        assert list(poller._devices) == [DEV_ID], "the light is not an air monitor"
        await poller._tick()
        await poller._tick()                        # identical → skipped
        states[DEV_ID] = state(co2=740)
        await poller._tick()                        # changed → posted
    asyncio.run(run())
    assert [p["air"]["co2"] for p in posted] == [620.0, 740.0]
    assert posted[0]["device"]["name"] == "Study"    # single device: the configured name
    assert fake.calls.count(f"state {DEV_ID}") == 3
    del db


def test_an_unchanged_reading_is_reposted_after_the_window(temp_env, monkeypatch):
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    poller = gcp.GoveeCloudPoller(FakeClient([LISTING], {DEV_ID: state()}), 60)
    clock = {"t": 1000.0}
    monkeypatch.setattr(gcp.time, "monotonic", lambda: clock["t"])

    async def run():
        await poller._discover()
        await poller._tick()
        clock["t"] += REPOST_AFTER_S - 1
        await poller._tick()                        # still inside the window
        clock["t"] += 2
        await poller._tick()                        # window passed: re-posted
    asyncio.run(run())
    assert len(posted) == 2
    del db


def test_poller_filters_by_configured_ids_and_floors_the_interval(temp_env):
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    other = "AA:BB:CC:DD:EE:FF:00:11"
    fake = FakeClient([LISTING, dict(LISTING, device=other, deviceName="Bedroom")],
                      {DEV_ID: state(), other: state(co2=900)})
    poller = gcp.GoveeCloudPoller(fake, 5, f"{other}", None)
    assert poller._interval_s == gcp.MIN_INTERVAL_S
    asyncio.run(poller._discover())
    assert list(poller._devices) == [other]
    del db


def test_poller_records_failure_only_when_nothing_was_stored(temp_env, monkeypatch):
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp, source_status
    source_status.reset()

    class Boom(FakeClient):
        async def device_state(self, sku, device):
            raise RuntimeError("cloud down")
    source_status.declare("govee", True)
    poller = gcp.GoveeCloudPoller(Boom([LISTING], {}), 60)

    async def run():
        await poller._discover()
        await poller._tick()
    asyncio.run(run())
    src = next(s for s in source_status.snapshot() if s["name"] == "govee")
    assert src["last_error"] and "cloud down" in src["last_error"]
    assert src["healthy"] is False
    del db


# ───────────────────────── end to end ─────────────────────────

def test_a_govee_reading_stores_air_columns_and_classifies_as_a_monitor(client, monkeypatch):
    from app import db, govee_cloud_poller as gcp
    posted = {}

    async def run():
        p = gcp.build_payload(DEV_ID, LISTING, state(co2=655, temp=71.2, hum=44.4))
        from app import ingest
        posted["res"] = await ingest._do_ingest(p)
        compact = gcp.synth_mac(DEV_ID)
        mac = ":".join(compact[i:i + 2] for i in range(0, 12, 2))
        obs = await db.latest_observation(mac)
        devs = await db.list_devices()
        dev = next(d for d in devs if d["mac"].replace(":", "").upper() == compact)
        return obs, dev
    obs, dev = asyncio.run(run())
    assert obs["co2"] == 655.0 and obs["tempinf"] == 71.2 and obs["humidityin"] == 44
    assert obs.get("tempf") is None
    assert db.is_air_monitor_device(dev)


def test_a_typed_suffix_resolves_to_the_one_full_id():
    """Doren 2026-09-06: Govee's device page shows the last six pairs of an
    eight-pair id; the API lists the full one."""
    from app.govee_cloud_poller import resolve_device_ids
    listed = ["04:B5:DC:B4:D9:F2:DE:20", "AA:11:22:33:44:55:66:77"]
    assert resolve_device_ids(["DC:B4:D9:F2:DE:20"], listed) == (["04:B5:DC:B4:D9:F2:DE:20"], [])
    assert resolve_device_ids(["dcb4d9f2de20"], listed) == (["04:B5:DC:B4:D9:F2:DE:20"], [])
    assert resolve_device_ids(["04:B5:DC:B4:D9:F2:DE:20"], listed) == (["04:B5:DC:B4:D9:F2:DE:20"], [])
    # Ambiguous suffix: two devices end the same way; refuse to guess.
    both = ["04:B5:DC:B4:D9:F2:DE:20", "99:99:DC:B4:D9:F2:DE:20"]
    assert resolve_device_ids(["DE:20"], both) == ([], ["DE:20"])
    assert resolve_device_ids(["11:22:33"], listed) == ([], ["11:22:33"])


def test_the_probe_stores_the_full_id_a_suffix_resolved_to(client, monkeypatch):
    import asyncio
    from app import integrations, db

    class FakeGovee:
        def __init__(self, key): pass
        async def list_devices(self):
            from app.govee_cloud_poller import AIR_TYPE
            return [{"device": "04:B5:DC:B4:D9:F2:DE:20", "sku": "H5140",
                     "deviceName": "Living Room", "type": AIR_TYPE,
                     "capabilities": []}]
    import app.govee_cloud_client as gc
    monkeypatch.setattr(gc, "GoveeCloudClient", FakeGovee)
    monkeypatch.setattr(integrations, "PROBE_BUDGET_S", 5, raising=False)

    async def run():
        await db.set_kv(integrations._kv_key("govee", "api_key"), "k" * 36)
        await db.set_kv(integrations._kv_key("govee", "devices"), "DC:B4:D9:F2:DE:20")
        err = await integrations.probe("govee")
        stored = await db.get_kv(integrations._kv_key("govee", "devices"))
        return err, stored
    err, stored = asyncio.run(run())
    assert err is None, err
    assert stored == "04:B5:DC:B4:D9:F2:DE:20"


def test_an_id_the_account_does_not_list_is_a_failure_until_it_appears(temp_env, monkeypatch):
    """CodeRabbit, PR #36: a typed id the account does not list used to be
    polled as a listing with no sku, which returned 0 rows without raising,
    so the source read healthy and discovery never ran again. Now it is a
    recorded failure, re-resolved every tick, and polled once it appears."""
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp, source_status
    source_status.reset()
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    fake = FakeClient([], {DEV_ID: state()})
    poller = gcp.GoveeCloudPoller(fake, 60, DEV_ID, None)

    async def run():
        await poller._discover()
        assert poller._devices == {} and poller._unresolved == [DEV_ID]
        await poller._tick()
        st = next(r for r in source_status.snapshot() if r["name"] == gcp.SOURCE)
        assert st["consecutive_failures"] == 1
        assert "not on this Govee account" in (st["last_error"] or "")
        assert posted == []
        # The monitor joins the account: the next discovery (at most one
        # per REDISCOVER_AFTER_S, round three) resolves and polls it.
        fake.listings.append(LISTING)
        poller._last_discover_mono -= gcp.REDISCOVER_AFTER_S + 1
        await poller._tick()
        assert poller._unresolved == [] and list(poller._devices) == [DEV_ID]
        assert len(posted) == 1
        st = next(r for r in source_status.snapshot() if r["name"] == gcp.SOURCE)
        # `healthy` also needs the configured flag the real startup sets;
        # the counters are what this test is about.
        assert st["consecutive_failures"] == 0 and st["last_success_ms"] is not None
    asyncio.run(run())
    del db


def test_rediscovery_of_an_unresolved_id_is_rate_limited(temp_env, monkeypatch):
    """Round-three review BE-F12: a typo re-listed the account on every
    tick, 1,440 calls a day. At most one listing per REDISCOVER_AFTER_S
    while an id stays unresolved; a fresh poller still discovers at once."""
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    fake = FakeClient([], {})
    poller = gcp.GoveeCloudPoller(fake, 60, DEV_ID, None)

    async def run():
        for _ in range(5):
            await poller._tick()
    asyncio.run(run())
    assert fake.calls.count("list") == 1, fake.calls
    poller._last_discover_mono -= gcp.REDISCOVER_AFTER_S + 1
    asyncio.run(poller._tick())
    assert fake.calls.count("list") == 2
    del db


# ───────────────────────── thermometers (2.8) ─────────────────────────
#
# Doren's crawlspace sensor is a GoveeLife H5179 Wi-Fi thermo-hygrometer.
# The poller used to keep air monitors only, so it never reached the
# server. A thermometer is its own device in the 5D:5D:09 family, its
# reading lands as the space's (indoor) temperature, and the backend's
# weather pickers treat it as a monitor, never as the station. The
# listing below follows the shape of Govee's thermometer listings.

THERMO_ID = "AB:CD:EF:01:23:45:67:89"
THERMO = {"sku": "H5179", "device": THERMO_ID, "deviceName": "Crawlspace",
          "type": "devices.types.thermometer",
          "capabilities": [
              {"type": "devices.capabilities.online", "instance": "online"},
              {"type": "devices.capabilities.property", "instance": "sensorTemperature"},
              {"type": "devices.capabilities.property", "instance": "sensorHumidity"}]}


def thermo_state(temp=41.2, hum=63.0, online=1):
    return {"sku": "H5179", "device": THERMO_ID, "capabilities": [
        {"type": "devices.capabilities.online", "instance": "online", "state": {"value": online}},
        {"type": "devices.capabilities.property", "instance": "sensorTemperature", "state": {"value": temp}},
        {"type": "devices.capabilities.property", "instance": "sensorHumidity", "state": {"value": hum}}]}


def test_a_thermometer_listing_is_its_own_kind():
    from app.govee_cloud_poller import is_supported_listing, is_thermometer_listing
    assert is_thermometer_listing(THERMO)
    assert not is_air_monitor_listing(THERMO)
    # Typed only by its capabilities, still a thermometer.
    assert is_thermometer_listing({"capabilities": [{"instance": "sensorTemperature"}]})
    assert is_thermometer_listing({"type": "devices.types.sensor",
                                   "capabilities": [{"instance": "sensorHumidity"}]})
    # An appliance that reports its own temperature is not a thermometer.
    for appliance in ("devices.types.heater", "devices.types.humidifier"):
        assert not is_thermometer_listing({"type": appliance,
                                           "capabilities": [{"instance": "sensorTemperature"}]})
    # An air monitor that senses its room's temperature stays an air monitor.
    assert not is_thermometer_listing(LISTING)
    assert is_supported_listing(LISTING) and is_supported_listing(THERMO)
    assert not is_supported_listing({"type": "devices.types.light", "capabilities": []})


def test_a_thermometer_reading_lands_as_a_space_sensor():
    p = build_payload(THERMO_ID, THERMO, thermo_state())
    assert p["device"]["id"] == synth_mac(THERMO_ID, "09")
    assert p["device"]["id"].startswith("5D5D09")
    assert p["device"]["model"] == "H5179" and p["device"]["name"] == "Crawlspace"
    assert p["indoor"] == {"tempf": 41.2, "humidity": 63}
    assert "air" not in p and "outdoor" not in p
    # Offline: the cloud's cache is not a reading.
    assert build_payload(THERMO_ID, THERMO, thermo_state(online=0)) is None
    # A listing that declares Celsius is converted, as for air monitors.
    metric = dict(THERMO, capabilities=[
        {"instance": "sensorTemperature", "parameters": {"unit": "unit.temperature.celsius"}},
        {"instance": "sensorHumidity"}])
    assert build_payload(THERMO_ID, metric, thermo_state(temp=5.0))["indoor"]["tempf"] == 41.0


def test_the_thermometer_family_is_a_monitor_to_the_weather_pickers():
    from app import db
    assert db.is_air_monitor(synth_mac(THERMO_ID, "09"))
    assert db.is_air_monitor_device({"mac": "5D:5D:09:00:00:01", "lastData": {"tempinf": 40.0}})
    assert not db.is_air_monitor("5D:5D:0A:00:00:01")


def test_discovery_keeps_thermometers_and_air_monitors(temp_env, monkeypatch):
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    fake = FakeClient([LISTING, THERMO, {"sku": "H6001", "device": "LIGHT", "type": "devices.types.light"}],
                      {DEV_ID: state(), THERMO_ID: thermo_state()})
    poller = gcp.GoveeCloudPoller(fake, 60)

    async def run():
        await poller._discover()
        assert sorted(poller._devices) == sorted([DEV_ID, THERMO_ID])
        await poller._tick()
    asyncio.run(run())
    assert sorted(p["device"]["id"][:6] for p in posted) == ["5D5D08", "5D5D09"]
    del db


def test_a_device_added_to_the_account_later_is_found_within_the_hour(temp_env, monkeypatch):
    """2.9: the poller listed the account once and never again while it had
    a device to poll, so a second sensor only appeared after a save of the
    Integrations page. It lists again every RELIST_AFTER_S, and not sooner."""
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    fake = FakeClient([LISTING], {DEV_ID: state(), THERMO_ID: thermo_state()})
    poller = gcp.GoveeCloudPoller(fake, 60)
    # A clock the test owns. Winding `_last_discover_mono` back instead
    # went negative on a machine up for less than ten minutes (a fresh CI
    # runner), which is the poller's "never listed" mark, so it listed at
    # once and this test failed there (CodeRabbit, PR #156).
    clock = {"t": 50.0}
    monkeypatch.setattr(gcp.time, "monotonic", lambda: clock["t"])

    async def run():
        for _ in range(4):
            await poller._tick()
        assert fake.calls.count("list") == 1, "nothing missing: no listing per tick"
        fake.listings.append(THERMO)
        clock["t"] += gcp.REDISCOVER_AFTER_S + 1
        await poller._tick()
        assert fake.calls.count("list") == 1, "ten minutes is the UNRESOLVED clock, not this one"
        assert list(poller._devices) == [DEV_ID]
        clock["t"] += gcp.RELIST_AFTER_S - gcp.REDISCOVER_AFTER_S - 2
        await poller._tick()
        assert fake.calls.count("list") == 1, "one second short of the hour"
        clock["t"] += 1
        await poller._tick()
        assert fake.calls.count("list") == 2
        assert sorted(poller._devices) == sorted([DEV_ID, THERMO_ID])
    asyncio.run(run())
    assert "5D5D09" in {p["device"]["id"][:6] for p in posted}
    del db


def test_a_failed_relisting_keeps_the_devices_already_known(temp_env, monkeypatch):
    """The hourly listing must not cost a working device: a listing that
    raises says nothing about the account, so the known devices are polled
    on and the source stays healthy. A poller with nothing yet still
    records the empty result, as before."""
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp, source_status
    posted: list[dict] = []

    async def fake_ingest(payload):
        posted.append(payload)
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)

    class Flaky(FakeClient):
        down = False

        async def list_devices(self):
            self.calls.append("list")
            if self.down:
                raise RuntimeError("govee 503")
            return self.listings
    fake = Flaky([LISTING], {DEV_ID: state()})
    # A typed id: the old code resolved it against the EMPTY failed listing
    # and turned a working monitor into "not on this account".
    poller = gcp.GoveeCloudPoller(fake, 60, DEV_ID, None)

    async def run():
        await poller._tick()
        assert list(poller._devices) == [DEV_ID] and len(posted) == 1
        fake.down = True
        fake.states[DEV_ID] = state(co2=700)
        poller._last_discover_mono -= gcp.RELIST_AFTER_S + 1
        await poller._tick()
        assert fake.calls.count("list") == 2
        assert list(poller._devices) == [DEV_ID] and poller._unresolved == []
        assert len(posted) == 2
        st = next(r for r in source_status.snapshot() if r["name"] == gcp.SOURCE)
        assert st["consecutive_failures"] == 0
        await poller._tick()
        assert fake.calls.count("list") == 2, "the failed listing still moved the clock"
    asyncio.run(run())
    del db


@pytest.mark.parametrize("typed", [None, THERMO_ID])
def test_one_short_listing_does_not_stop_a_working_sensor(temp_env, monkeypatch, typed):
    """2.9 pre-release review: the hourly listing replaced the known devices
    with whatever came back, so one answer that left a sensor out stopped
    its readings until the next. It is dropped once two listings in a row
    leave it out, and one that lists it again starts the count over."""
    db = _fresh_db(temp_env)
    from app import govee_cloud_poller as gcp
    posted: list[str] = []

    async def fake_ingest(payload):
        posted.append(payload["device"]["id"])
        return {"ok": True, "inserted": 1}
    monkeypatch.setattr(gcp.ingest, "_do_ingest", fake_ingest)
    fake = FakeClient([LISTING, THERMO], {DEV_ID: state(), THERMO_ID: thermo_state()})
    poller = gcp.GoveeCloudPoller(fake, 60, typed)

    async def listing(devices):
        fake.listings = devices
        await poller._discover()

    async def run():
        await poller._discover()
        assert THERMO_ID in poller._devices
        for short in ([LISTING], []):
            await listing(short)
            assert THERMO_ID in poller._devices and poller._unresolved == []
            await listing([LISTING, THERMO])
        await listing([LISTING])
        await listing([LISTING])
        assert THERMO_ID not in poller._devices
        assert poller._unresolved == ([THERMO_ID] if typed else [])
    asyncio.run(run())
    del db
