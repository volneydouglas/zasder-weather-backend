"""2.9 (Doren 11-28): a threshold rule can keep a season, two MM-DD days
that repeat every year. Outside it the rule is not judged, and it opens
the next season armed."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import rule_season

H = {"Authorization": "Bearer test-api-token"}
IH = {"Authorization": "Bearer test-ingest-token", "Content-Type": "application/json"}
TZ = "America/New_York"


def _ms(y, m, d, hh=12, tz=TZ):
    return int(datetime(y, m, d, hh, 0, tzinfo=ZoneInfo(tz)).timestamp() * 1000)


# ───────────────────────────── the dates ─────────────────────────────

def test_clean_day_takes_calendar_days_only():
    c = rule_season.clean_day
    assert c("04-01") == "04-01" and c("4-1") == "04-01" and c(" 10-31 ") == "10-31"
    assert c("02-29") == "02-29"
    for bad in ("02-30", "13-01", "00-10", "04-00", "04-31", "0401", "04/01",
                "", "apr-1", "04-01-2026", "-4-1", "4--1", "٠٤-٠١", None, 401,
                ["04-01"]):
        assert c(bad) is None, bad


def test_a_season_is_two_days_or_nothing():
    assert rule_season.clean_pair("04-01", "10-31") == ("04-01", "10-31")
    assert rule_season.clean_pair("04-01", None) == (None, None)
    assert rule_season.clean_pair(None, "10-31") == (None, None)
    assert rule_season.clean_pair("04-01", "junk") == (None, None)


def test_in_season_is_inclusive_at_both_ends():
    inside = lambda m, d: rule_season.in_season(  # noqa: E731
        _ms(2026, m, d), TZ, "04-01", "10-31")
    assert not inside(3, 31)
    assert inside(4, 1) and inside(7, 4) and inside(10, 31)
    assert not inside(11, 1) and not inside(1, 15)


def test_a_season_that_wraps_the_new_year():
    winter = lambda m, d: rule_season.in_season(  # noqa: E731
        _ms(2026, m, d), TZ, "11-01", "03-31")
    assert winter(11, 1) and winter(12, 31) and winter(1, 1) and winter(3, 31)
    assert not winter(4, 1) and not winter(10, 31)


def test_one_day_and_no_season():
    assert rule_season.in_season(_ms(2026, 7, 4), TZ, "07-04", "07-04")
    assert not rule_season.in_season(_ms(2026, 7, 5), TZ, "07-04", "07-04")
    # No season, or half of one, is all year.
    assert rule_season.in_season(_ms(2026, 1, 1), TZ, None, None)
    assert rule_season.in_season(_ms(2026, 1, 1), TZ, "04-01", None)


def test_the_day_is_the_servers_local_day():
    # 03:00 UTC on April 1 is still March 31 in New York.
    late = int(datetime(2026, 4, 1, 3, 0, tzinfo=ZoneInfo("UTC")).timestamp() * 1000)
    assert not rule_season.in_season(late, TZ, "04-01", "10-31")
    assert rule_season.in_season(late, "UTC", "04-01", "10-31")
    # A timezone nobody has is no reason to fall silent or to raise.
    rule_season.in_season(late, "Not/AZone", "04-01", "10-31")


def test_february_29_in_a_year_without_one():
    # Ends Feb 29: in 2027 the season ends on Feb 28.
    assert rule_season.in_season(_ms(2027, 2, 28), TZ, "01-01", "02-29")
    assert not rule_season.in_season(_ms(2027, 3, 1), TZ, "01-01", "02-29")
    # Starts Feb 29: in 2027 it starts on Mar 1.
    assert not rule_season.in_season(_ms(2027, 2, 28), TZ, "02-29", "06-30")
    assert rule_season.in_season(_ms(2027, 3, 1), TZ, "02-29", "06-30")
    # In a leap year the day is itself.
    assert rule_season.in_season(_ms(2028, 2, 29), TZ, "02-29", "02-29")
    assert not rule_season.in_season(_ms(2028, 2, 28), TZ, "02-29", "06-30")
    # A season of Feb 29 alone has no day in a year without one. It is
    # not "Mar 1 round to Feb 28", which would be the whole year.
    for m, d in ((2, 28), (3, 1), (6, 15), (12, 31)):
        assert not rule_season.in_season(_ms(2027, m, d), TZ, "02-29", "02-29")
    # A season written the long way round still wraps.
    assert rule_season.in_season(_ms(2027, 6, 15), TZ, "02-29", "02-28")
    assert rule_season.in_season(_ms(2027, 2, 28), TZ, "02-29", "02-28")


def test_the_day_a_season_opened():
    opened = rule_season.season_opened_ms
    assert opened(_ms(2027, 6, 15), TZ, "04-01", "10-31") == _ms(2027, 4, 1, 0)
    assert opened(_ms(2027, 4, 1, 0), TZ, "04-01", "10-31") == _ms(2027, 4, 1, 0)
    # A winter season in January opened last year; in December, this year.
    assert opened(_ms(2027, 1, 10), TZ, "11-01", "03-31") == _ms(2026, 11, 1, 0)
    assert opened(_ms(2027, 12, 10), TZ, "11-01", "03-31") == _ms(2027, 11, 1, 0)
    # Feb 29 opens on Mar 1 in a year without one.
    assert opened(_ms(2027, 5, 1), TZ, "02-29", "06-30") == _ms(2027, 3, 1, 0)
    assert opened(_ms(2028, 5, 1), TZ, "02-29", "06-30") == _ms(2028, 2, 29, 0)
    # Outside the season, or with none, there is no opening day.
    assert opened(_ms(2027, 12, 1), TZ, "04-01", "10-31") is None
    assert opened(_ms(2027, 6, 15), TZ, None, None) is None


# ───────────────────────────── the API ─────────────────────────────

def _make(client, **extra):
    r = client.post("/api/alerts/rules", headers=H,
                    json={"field": "hourlyrainin", "comparator": "above",
                          "threshold": 0.1, **extra})
    return r


def test_a_season_round_trips_and_clears(client):
    r = _make(client, season_start="4-1", season_end="10-31")
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    assert (r.json()["season_start"], r.json()["season_end"]) == ("04-01", "10-31")
    assert isinstance(r.json()["in_season"], bool)
    listed = [x for x in client.get("/api/alerts/rules", headers=H).json()
              if x["id"] == rid][0]
    assert (listed["season_start"], listed["season_end"]) == ("04-01", "10-31")
    # A patch that does not mention the season leaves it alone.
    r = client.patch(f"/api/alerts/rules/{rid}", headers=H, json={"enabled": False})
    assert r.json()["season_start"] == "04-01" and r.json()["enabled"] is False
    r = client.patch(f"/api/alerts/rules/{rid}", headers=H, json={"threshold": 0.2})
    assert r.json()["season_end"] == "10-31"
    # New dates replace it; two empty strings mean all year.
    r = client.patch(f"/api/alerts/rules/{rid}", headers=H,
                     json={"season_start": "11-01", "season_end": "03-31"})
    assert (r.json()["season_start"], r.json()["season_end"]) == ("11-01", "03-31")
    r = client.patch(f"/api/alerts/rules/{rid}", headers=H,
                     json={"season_start": "", "season_end": ""})
    assert r.status_code == 200
    assert r.json()["season_start"] is None and r.json()["season_end"] is None
    assert r.json()["in_season"] is True


def test_a_rule_without_a_season_is_all_year(client):
    r = _make(client)
    assert r.json()["season_start"] is None and r.json()["in_season"] is True


@pytest.mark.parametrize("body", [
    {"season_start": "04-01"},                         # half a season
    {"season_end": "10-31"},
    {"season_start": "04-01", "season_end": ""},
    {"season_start": ""},                              # half of "all year"
    {"season_end": ""},
    {"season_start": "02-30", "season_end": "10-31"},  # not a day
    {"season_start": "04-01", "season_end": "13-01"},
])
def test_half_a_season_or_a_day_off_the_calendar_is_refused(client, body):
    assert _make(client, **body).status_code == 400
    rid = _make(client, season_start="04-01", season_end="10-31").json()["id"]
    r = client.patch(f"/api/alerts/rules/{rid}", headers=H, json=body)
    assert r.status_code == 400, r.text
    # The refused patch changed nothing.
    listed = [x for x in client.get("/api/alerts/rules", headers=H).json()
              if x["id"] == rid][0]
    assert (listed["season_start"], listed["season_end"]) == ("04-01", "10-31")


# ───────────────────────────── the monitor ─────────────────────────────

MAC = "AA:BB:CC:DD:EE:5E"


def _rain(client, rate):
    r = client.post("/ingest/custom", headers=IH, json={
        "device": {"id": MAC, "name": "Chaucer"},
        "timestamp_utc": "2026-09-11T20:00:00Z",
        "outdoor": {"tempf": 70}, "rain": {"hourly_in": rate}})
    assert r.status_code in (200, 201, 202), r.text


@pytest.fixture
def pushes(monkeypatch):
    from app import apns
    from app.config import settings
    monkeypatch.setattr(settings, "timezone", TZ)
    sent = []

    async def fake_configured():
        return True

    async def fake_send_to_all(title, body, interruption_level=None, route=None, **kw):
        sent.append(route)
        return {"sent": 1, "total": 1}
    monkeypatch.setattr(apns, "push_configured", fake_configured)
    monkeypatch.setattr(apns, "send_to_all", fake_send_to_all)
    return sent


def _tick(now_ms):
    from app import alerts, db

    async def run():
        cfg = await alerts.effective_config()
        devs = await db.list_devices()
        await alerts.AlertMonitor()._check_threshold_rules(cfg, devs, now_ms)
    asyncio.run(run())


def _states():
    from app import db
    return asyncio.run(db.get_rule_states())


def test_a_rule_is_silent_out_of_season_and_speaks_in_it(client, pushes):
    _rain(client, 0.12)
    rid = _make(client, season_start="04-01", season_end="10-31").json()["id"]
    _tick(_ms(2026, 12, 1))                 # winter: not judged
    assert pushes == []
    assert (rid, MAC) not in _states()      # and no state was written
    _tick(_ms(2027, 4, 1))                  # opening day
    assert pushes == [f"rule/{rid}"]
    _tick(_ms(2027, 4, 1, 13))              # still raining: edge-triggered
    assert pushes == [f"rule/{rid}"]


def test_a_season_opens_armed_after_closing_triggered(client, pushes):
    """Raining on the last day: the rule ends the season triggered. Its
    state is cleared while it rests, so next spring's first rain speaks."""
    _rain(client, 0.12)
    rid = _make(client, season_start="04-01", season_end="10-31").json()["id"]
    _tick(_ms(2026, 10, 31))
    assert pushes == [f"rule/{rid}"] and _states()[(rid, MAC)] == 1
    _tick(_ms(2026, 11, 1))
    assert (rid, MAC) not in _states()
    _tick(_ms(2027, 4, 1))
    assert pushes == [f"rule/{rid}", f"rule/{rid}"]


def test_a_rule_paused_all_winter_opens_the_next_season_armed(client, pushes):
    """Paused on the last day while triggered, resumed in spring. The
    monitor never saw it rest, so nothing cleared the state; it is dated
    against the season instead."""
    _rain(client, 0.12)
    rid = _make(client, season_start="04-01", season_end="10-31").json()["id"]
    _tick(_ms(2026, 10, 31))
    assert pushes == [f"rule/{rid}"] and _states()[(rid, MAC)] == 1
    client.patch(f"/api/alerts/rules/{rid}", headers=H, json={"enabled": False})
    _tick(_ms(2026, 12, 1))                 # paused: not listed, not cleaned
    assert _states()[(rid, MAC)] == 1
    client.patch(f"/api/alerts/rules/{rid}", headers=H, json={"enabled": True})
    _tick(_ms(2027, 4, 2))
    assert pushes == [f"rule/{rid}", f"rule/{rid}"]


def test_a_server_down_all_winter_opens_the_next_season_armed(client, pushes):
    _rain(client, 0.12)
    rid = _make(client, season_start="11-01", season_end="03-31").json()["id"]
    _tick(_ms(2026, 3, 31))
    assert pushes == [f"rule/{rid}"]
    _tick(_ms(2027, 1, 5))                  # no tick between: next winter
    assert pushes == [f"rule/{rid}", f"rule/{rid}"]


def test_a_trigger_from_this_season_is_not_repeated(client, pushes):
    """Dating the state must not make a restart, or the months of one
    season, repeat an alert the rule already sent."""
    _rain(client, 0.12)
    rid = _make(client, season_start="11-01", season_end="03-31").json()["id"]
    _tick(_ms(2026, 12, 20))
    _tick(_ms(2027, 1, 5))                  # same winter, across the new year
    _tick(_ms(2027, 3, 31))
    assert pushes == [f"rule/{rid}"] and _states()[(rid, MAC)] == 1


def test_an_all_year_rule_beside_a_resting_one_still_fires(client, pushes):
    _rain(client, 0.12)
    resting = _make(client, season_start="04-01", season_end="10-31").json()["id"]
    awake = _make(client, threshold=0.05).json()["id"]
    _tick(_ms(2026, 12, 1))
    assert pushes == [f"rule/{awake}"]
    assert (resting, MAC) not in _states()


def test_changing_the_season_rearms_the_rule(client, pushes):
    _rain(client, 0.12)
    rid = _make(client).json()["id"]
    _tick(_ms(2026, 7, 1))
    assert _states()[(rid, MAC)] == 1
    client.patch(f"/api/alerts/rules/{rid}", headers=H,
                 json={"season_start": "06-01", "season_end": "08-31"})
    assert (rid, MAC) not in _states()


# ───────────────────────────── backup ─────────────────────────────

def test_the_season_survives_a_config_backup(client):
    _make(client, season_start="04-01", season_end="10-31")
    _make(client, threshold=0.5)
    exported = client.get("/api/config/backup", headers=H).json()
    assert {(r["season_start"], r["season_end"]) for r in exported["alert_rules"]} \
        == {("04-01", "10-31"), (None, None)}
    r = client.post("/api/config/restore", headers=H, json=exported)
    assert r.status_code == 200, r.text
    back = client.get("/api/alerts/rules", headers=H).json()
    assert sorted((x["season_start"] or "") for x in back) == ["", "04-01"]
    # The adding door (no route uses it today) keeps the dates too.
    from app import config_backup
    asyncio.run(config_backup.import_config(exported, replace_rules=False))
    back = client.get("/api/alerts/rules", headers=H).json()
    assert sorted((x["season_start"] or "") for x in back) == ["", "", "04-01", "04-01"]


def test_a_mangled_season_in_a_file_is_refused_not_made_all_year(client):
    _make(client, season_start="04-01", season_end="10-31")
    exported = client.get("/api/config/backup", headers=H).json()
    exported["alert_rules"][0]["season_end"] = "tomorrow"
    r = client.post("/api/config/restore", headers=H,
                    json=exported)
    back = client.get("/api/alerts/rules", headers=H).json()
    assert [(x["season_start"], x["season_end"]) for x in back] == [("04-01", "10-31")]
    assert r.status_code != 200 or "season" in r.text


def test_a_file_from_before_seasons_restores_all_year(client):
    _make(client)
    exported = client.get("/api/config/backup", headers=H).json()
    for rule in exported["alert_rules"]:
        rule.pop("season_start"), rule.pop("season_end")
    r = client.post("/api/config/restore", headers=H,
                    json=exported)
    assert r.status_code == 200, r.text
    back = client.get("/api/alerts/rules", headers=H).json()
    assert back[0]["season_start"] is None and back[0]["in_season"] is True
