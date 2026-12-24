"""Seasonal heads-ups (2.9, Doren 11-07).

His spec: Open-Meteo's 16-day forecast, checked every 6 h; N consecutive
days with highs at or below T (7 days at 50 °F); notify D days ahead (7);
cold days + notice <= 16. Toggle, T/N/D, a test notification, editable
title and message, optional email, silence while monitoring continues,
a history of sent reminders.

Dates are relative to a fixed anchor day: nothing here reaches the ingest
age limit or the wall clock.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os

import pytest

os.environ.setdefault("API_TOKEN", "test-api-token")

from app import seasonal_headsup as sh  # noqa: E402

H = {"Authorization": "Bearer test-api-token"}
UTC = dt.timezone.utc
TODAY = dt.date(2026, 11, 19)                      # a Thursday
NOON = dt.datetime(2026, 11, 19, 12, tzinfo=UTC)
HOUR = 3_600_000


def _highs(values: list[float | None], start: dt.date = TODAY):
    return [(start + dt.timedelta(days=i), v) for i, v in enumerate(values)]


WARM16 = [60.0] * 16
# Warm for a week, then seven cold days from day 7 (Thursday, November 26).
COLD_FROM_7 = [60.0] * 7 + [48.0] * 7 + [55.0, 55.0]


# ───────────────────────── pure decisions ─────────────────────────

def test_the_run_starts_on_the_first_of_n_cold_days():
    assert sh.cold_run(_highs(COLD_FROM_7), 50.0, 7, TODAY) == TODAY + dt.timedelta(days=7)
    assert sh.cold_run(_highs(COLD_FROM_7), 50.0, 8, TODAY) is None
    assert sh.cold_run(_highs(WARM16), 50.0, 7, TODAY) is None


def test_at_the_threshold_counts_and_a_degree_above_does_not():
    assert sh.cold_run(_highs([50.0] * 7), 50.0, 7, TODAY) == TODAY
    assert sh.cold_run(_highs([50.0] * 6 + [50.1]), 50.0, 7, TODAY) is None


def test_a_warm_missing_or_skipped_day_breaks_the_run():
    broken = [48.0] * 3 + [51.0] + [48.0] * 7
    assert sh.cold_run(_highs(broken), 50.0, 7, TODAY) == TODAY + dt.timedelta(days=4)
    assert sh.cold_run(_highs(broken[:10]), 50.0, 7, TODAY) is None
    # Absent is not cold.
    assert sh.cold_run(_highs([48.0] * 3 + [None] + [48.0] * 3), 50.0, 7, TODAY) is None
    # Two cold stretches either side of a date the provider left out are
    # not one stretch.
    gap = _highs([48.0] * 4) + _highs([48.0] * 4, TODAY + dt.timedelta(days=5))
    assert sh.cold_run(gap, 50.0, 7, TODAY) is None
    assert sh.cold_run(gap, 50.0, 4, TODAY) == TODAY


def test_days_before_today_do_not_count():
    """A forecast row for yesterday (the provider's day turned before the
    server's) is not part of a stretch that is still ahead."""
    rows = _highs([48.0] + [48.0] * 6, TODAY - dt.timedelta(days=1))
    assert sh.cold_run(rows, 50.0, 7, TODAY) is None
    assert sh.cold_run(rows, 50.0, 6, TODAY) == TODAY


def test_due_inside_the_notice_and_not_before():
    start = TODAY + dt.timedelta(days=7)
    assert sh.due(start, TODAY, 7)
    assert not sh.due(start, TODAY, 6)             # a day too far out: wait
    assert sh.due(TODAY, TODAY, 7)                 # already here: tell now
    assert not sh.due(None, TODAY, 7)
    assert not sh.due(TODAY - dt.timedelta(days=1), TODAY, 7)


def test_one_reminder_a_season():
    now = 1_800_000_000_000
    assert sh.rearmed(None, now)
    assert not sh.rearmed(now - (sh.REARM_DAYS - 1) * sh.DAY_MS, now)
    assert sh.rearmed(now - sh.REARM_DAYS * sh.DAY_MS, now)


def test_the_message_is_the_owners_words_then_the_forecasts():
    h = sh.HeadsUp(id="ab12")
    title, body = sh.compose(h, dt.date(2026, 11, 26))
    assert title == "Automower winter storage"
    assert body == ("Time to plan the mower's winter storage. Highs at or below "
                    "50°F are forecast for 7 days in a row from Thursday, November 26.")
    h.message, h.days, h.threshold_f = "", 1, 45.4
    assert sh.compose(h, dt.date(2026, 12, 1))[1] == (
        "Highs at or below 45°F are forecast for 1 day from Tuesday, December 1.")


def test_the_daily_block_is_read_with_its_gaps():
    rows = sh.daily_highs({"time": ["2026-11-19", "nonsense", "2026-11-21", "2026-11-22"],
                           "temperature_2m_max": [51.2, 40.0, None]})
    assert rows == [(dt.date(2026, 11, 19), 51.2), (dt.date(2026, 11, 21), None),
                    (dt.date(2026, 11, 22), None)]
    assert sh.daily_highs({}) == [] and sh.daily_highs({"time": "x"}) == []


def test_config_cleaning():
    c = sh.Config.from_dict({"items": [
        {"id": "ab12", "threshold_f": 999, "days": 0, "notice_days": 99,
         "title": "  Hose\tbibs \n", "message": "", "email": True, "muted": "yes"},
        {"id": "ab12", "title": "a duplicate id is dropped"},
        {"id": "NOT-HEX"}, "nonsense",
        {"id": "cd34", "days": 12, "notice_days": 9},
    ]})
    assert [h.id for h in c.items] == ["ab12", "cd34"]
    a, b = c.items
    assert a.threshold_f == 50.0 and a.days == 7 and a.notice_days == 7
    assert a.title == "Hose bibs" and a.message == "" and a.email and not a.muted
    # 12 + 9 does not fit 16 days: the days stand, the notice shortens.
    assert (b.days, b.notice_days) == (12, 4)
    assert sh.Config.from_dict("nonsense").items == []
    many = sh.Config.from_dict({"items": [{"id": f"{i:02x}"} for i in range(20)]})
    assert len(many.items) == sh.MAX_ITEMS


def test_an_id_is_safe_in_a_push_route():
    from app import apns
    for _ in range(20):
        rid = sh.new_id()
        assert sh.valid_id(rid)
        assert apns.valid_route(f"headsup/{rid}") == f"headsup/{rid}"
    assert not sh.valid_id("") and not sh.valid_id("AB12") and not sh.valid_id("a/b")


# ───────────────────────── the tick ─────────────────────────

@pytest.fixture(autouse=True)
def _clean_state(temp_env):
    from app import db
    asyncio.run(db.init_db())
    asyncio.run(db.set_kv(sh.KV_STATE, None))
    asyncio.run(db.set_kv(sh.KV_CONFIG, None))
    yield


class _Cfg:
    quiet_start_min = None
    quiet_end_min = None


class _QuietCfg:
    # Quiet the whole day but one minute, whatever zone the suite runs in.
    quiet_start_min = 1
    quiet_end_min = 0


AUTOMOWER = {"id": "ab12"}


def _tick(monkeypatch, *, now: dt.datetime = NOON, highs=None, items=None,
          handled=True, cfg=None, fetch_error=False, coords=(40.3, -79.7)) -> list[dict]:
    from app import db
    from app import forecast_snapshots as fs
    if items is not None:
        asyncio.run(db.set_kv(sh.KV_CONFIG, json.dumps({"items": items})))
    calls = {"fetch": 0}

    async def fake_fetch(lat, lon):
        calls["fetch"] += 1
        if fetch_error:
            raise RuntimeError("upstream down")
        return _highs(COLD_FROM_7 if highs is None else highs, now.date())

    monkeypatch.setattr(sh, "fetch_highs", fake_fetch)
    monkeypatch.setattr(fs, "coords", lambda devs: coords)
    sent: list[dict] = []

    async def deliver(cfg, subject, body, push_title, push_body, email_ok=True, **kw):
        sent.append({"title": push_title, "body": push_body, "email_ok": email_ok, **kw})
        return handled

    asyncio.run(sh.check(cfg or _Cfg(), [], int(now.timestamp() * 1000), deliver))
    for s in sent:
        s["fetches"] = calls["fetch"]
    _tick.fetches = calls["fetch"]
    return sent


def _state() -> dict:
    from app import db
    raw = asyncio.run(db.get_kv(sh.KV_STATE))
    return json.loads(raw) if raw else {}


def test_the_reminder_goes_out_once_with_its_route_and_channels(monkeypatch):
    sent = _tick(monkeypatch, items=[AUTOMOWER])
    assert len(sent) == 1
    s = sent[0]
    assert s["title"] == "Automower winter storage"
    assert s["body"].endswith("for 7 days in a row from Thursday, November 26.")
    assert s["kind"] == "headsup" and s["severity"] == "watch"
    assert s["route"] == "headsup/ab12"
    assert s["email_ok"] is False                 # email is opt-in per heads-up
    row = _state()["ab12"]
    assert row["runStart"] == "2026-11-26" and row["sentMs"] == int(NOON.timestamp() * 1000)
    assert [(e["muted"], e["test"]) for e in row["history"]] == [(False, False)]
    # Six hours on, the same forecast: this season's reminder is spent.
    later = _tick(monkeypatch, now=NOON + dt.timedelta(hours=6))
    assert later == [] and _tick.fetches == 1


def test_email_follows_the_heads_ups_own_switch(monkeypatch):
    sent = _tick(monkeypatch, items=[{**AUTOMOWER, "email": True}])
    assert [s["email_ok"] for s in sent] == [True]


def test_the_forecast_is_read_every_six_hours_not_every_tick(monkeypatch):
    assert _tick(monkeypatch, items=[AUTOMOWER], highs=WARM16) == []
    assert _tick.fetches == 1
    _tick(monkeypatch, now=NOON + dt.timedelta(hours=5, minutes=59), highs=WARM16)
    assert _tick.fetches == 0
    _tick(monkeypatch, now=NOON + dt.timedelta(hours=6), highs=WARM16)
    assert _tick.fetches == 1
    assert _state()["ab12"]["runStart"] is None


def test_a_stretch_too_far_out_waits_until_it_is_inside_the_notice(monkeypatch):
    far = [60.0] * 8 + [48.0] * 7 + [55.0]             # starts in 8 days, notice 7
    assert _tick(monkeypatch, items=[AUTOMOWER], highs=far) == []
    assert _state()["ab12"]["runStart"] == (TODAY + dt.timedelta(days=8)).isoformat()
    # A day later the same stretch is seven days out.
    nxt = NOON + dt.timedelta(days=1)
    sent = _tick(monkeypatch, now=nxt, highs=far[1:] + [55.0])
    assert len(sent) == 1 and "from Friday, November 27." in sent[0]["body"]


def test_nothing_when_off_warm_or_without_a_location(monkeypatch):
    assert _tick(monkeypatch, items=[{**AUTOMOWER, "enabled": False}]) == []
    assert _tick.fetches == 0                      # an off list costs no request
    assert _tick(monkeypatch, items=[AUTOMOWER], highs=WARM16) == []
    asyncio.run(__import__("app.db", fromlist=["db"]).set_kv(sh.KV_STATE, None))
    assert _tick(monkeypatch, items=[AUTOMOWER], coords=None) == []
    assert _tick.fetches == 0


def test_a_failed_send_is_tried_again_soon(monkeypatch):
    first = _tick(monkeypatch, items=[AUTOMOWER], handled=False)
    assert len(first) == 1 and "sentMs" not in _state()["ab12"]
    assert _tick(monkeypatch, now=NOON + dt.timedelta(minutes=5)) == []      # not yet
    retry = _tick(monkeypatch, now=NOON + dt.timedelta(minutes=31))
    assert len(retry) == 1 and _state()["ab12"]["sentMs"]
    assert "retryAtMs" not in _state()


def test_a_failed_fetch_is_asked_again_in_half_an_hour(monkeypatch):
    assert _tick(monkeypatch, items=[AUTOMOWER], fetch_error=True) == []
    assert _tick.fetches == 1
    _tick(monkeypatch, now=NOON + dt.timedelta(minutes=10))
    assert _tick.fetches == 0
    sent = _tick(monkeypatch, now=NOON + dt.timedelta(minutes=30))
    assert len(sent) == 1


def test_silenced_keeps_watching_and_keeps_its_own_history(monkeypatch):
    sent = _tick(monkeypatch, items=[{**AUTOMOWER, "muted": True}])
    assert sent == []                              # nothing through any channel
    row = _state()["ab12"]
    assert row["runStart"] == "2026-11-26"
    assert [(e["muted"], e["test"]) for e in row["history"]] == [(True, False)]
    # Un-silenced a day later: the season's reminder was the silenced one.
    assert _tick(monkeypatch, now=NOON + dt.timedelta(days=1), items=[AUTOMOWER]) == []


def test_quiet_hours_hold_the_look_not_the_reminder(monkeypatch):
    """Sent during quiet hours the push would be held and the season's
    one reminder spent on the history list."""
    assert _tick(monkeypatch, items=[AUTOMOWER], cfg=_QuietCfg()) == []
    assert _tick.fetches == 0 and _state() == {}
    sent = _tick(monkeypatch, now=NOON + dt.timedelta(minutes=1))
    assert len(sent) == 1
    # A silenced heads-up has no push to hold, so its look goes ahead.
    asyncio.run(__import__("app.db", fromlist=["db"]).set_kv(sh.KV_STATE, None))
    _tick(monkeypatch, items=[{**AUTOMOWER, "muted": True}], cfg=_QuietCfg())
    assert _tick.fetches == 1


def test_quiet_hours_that_begin_during_the_forecast_read_hold_it_too(monkeypatch):
    """The send holds its push by the clock, so a tick that passed the gate
    and then read the forecast into quiet hours would spend the season's
    one reminder on a push nobody got (CodeRabbit, #164)."""
    from app import alerts
    cfg = _Cfg()
    seen: list[int] = []
    monkeypatch.setattr(sh, "_clock_ms", lambda: 777)
    monkeypatch.setattr(alerts, "in_quiet_hours",
                        lambda ms, *a, **k: (seen.append(ms), ms == 777)[1])
    assert _tick(monkeypatch, items=[AUTOMOWER], cfg=cfg) == []
    assert _tick.fetches == 1 and _state() == {}
    assert seen == [int(NOON.timestamp() * 1000), 777]
    # Quiet hours over: the next tick looks again and sends.
    monkeypatch.setattr(alerts, "in_quiet_hours", lambda *a, **k: False)
    assert len(_tick(monkeypatch, now=NOON + dt.timedelta(minutes=1), cfg=cfg)) == 1


def test_each_heads_up_decides_for_itself(monkeypatch):
    items = [AUTOMOWER, {"id": "cd34", "title": "Hose bibs", "message": "Shut them off.",
                         "threshold_f": 40.0, "days": 3, "notice_days": 5}]
    sent = _tick(monkeypatch, items=items)
    assert [s["route"] for s in sent] == ["headsup/ab12"]      # 48 is not at or below 40
    colder = [60.0] * 2 + [38.0] * 3 + [60.0] * 11
    asyncio.run(__import__("app.db", fromlist=["db"]).set_kv(sh.KV_STATE, None))
    sent = _tick(monkeypatch, items=items, highs=colder)
    assert [(s["title"], s["route"]) for s in sent] == [("Hose bibs", "headsup/cd34")]
    assert sent[0]["body"] == ("Shut them off. Highs at or below 40°F are forecast "
                               "for 3 days in a row from Saturday, November 21.")


def test_the_season_comes_round_again(monkeypatch):
    assert len(_tick(monkeypatch, items=[AUTOMOWER])) == 1
    spring = NOON + dt.timedelta(days=sh.REARM_DAYS - 1)
    assert _tick(monkeypatch, now=spring) == []
    assert len(_tick(monkeypatch, now=NOON + dt.timedelta(days=sh.REARM_DAYS))) == 1



def test_one_long_winter_is_one_reminder(monkeypatch):
    """2.9 pre-release review: 120 days re-armed a reminder sent in late
    October in late February, with the highs still under the limit, and it
    went out a second time for the same winter."""
    october = dt.datetime(2026, 10, 25, 12, tzinfo=NOON.tzinfo)
    assert len(_tick(monkeypatch, now=october, items=[AUTOMOWER])) == 1
    for days in (100, 125, 150, 180, 200):          # into mid-May
        assert _tick(monkeypatch, now=october + dt.timedelta(days=days)) == [], days
    assert len(_tick(monkeypatch, now=dt.datetime(2027, 10, 20, 12, tzinfo=NOON.tzinfo))) == 1
    # Set up late in a winter, told at once: the next one is still told.
    assert len(_tick(monkeypatch, now=dt.datetime(2028, 10, 20, 12, tzinfo=NOON.tzinfo))) == 1


def test_a_test_send_does_not_write_over_the_real_reminder(monkeypatch):
    """The Test button read the state, changed it and wrote it back outside
    the lock, so a season's send saved in between was forgotten and went
    out again; and a heads-up removed meanwhile got its row back."""
    from app import db
    asyncio.run(db.set_kv(sh.KV_CONFIG, json.dumps({"items": [AUTOMOWER]})))
    h = asyncio.run(sh.load_config()).items[0]
    real_load = sh.load_state

    async def slow_load():
        st = await real_load()
        await asyncio.sleep(0.05)               # the window the tick's save lands in
        return st

    async def deliver(*a, **k):
        return True

    async def both():
        monkeypatch.setattr(sh, "load_state", slow_load)
        test = asyncio.create_task(sh.send_test(h, _Cfg(), 1_800_000_000_000, deliver))
        await asyncio.sleep(0.01)
        async with sh.write_lock():
            st = await real_load()
            sh._item_state(st, h.id)["sentMs"] = 1_799_999_999_000
            await sh.save_state(st)
        await test
    asyncio.run(both())
    row = _state()[h.id]
    assert row["sentMs"] == 1_799_999_999_000
    assert [e["test"] for e in row["history"]] == [True]
    # Removed while the test was going out: no row comes back for it.
    monkeypatch.setattr(sh, "load_state", real_load)
    asyncio.run(db.set_kv(sh.KV_CONFIG, json.dumps({"items": []})))
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps({})))
    assert asyncio.run(sh.send_test(h, _Cfg(), 1_800_000_000_000, deliver)) is True
    assert h.id not in _state()


# ───────────────────────── API + backup ─────────────────────────

def test_api_is_owner_only_and_validates(client):
    assert client.get("/api/alerts/headsups").status_code == 401
    r = client.get("/api/alerts/headsups", headers=H)
    assert r.status_code == 200
    assert r.json() == {"items": [], "max_items": 8, "forecast_days": 16}
    guest = client.post("/api/guest-tokens", headers=H,
                        json={"label": "heads"}).json()["token"]
    G = {"Authorization": f"Bearer {guest}"}
    assert client.get("/api/alerts/headsups", headers=G).status_code == 403
    assert client.post("/api/alerts/headsups", headers=G, json={}).status_code == 403

    made = client.post("/api/alerts/headsups", headers=H, json={})
    assert made.status_code == 200
    item = made.json()
    rid = item["id"]
    assert sh.valid_id(rid)
    assert {k: item[k] for k in ("preset", "enabled", "muted", "email", "title",
                                 "message", "threshold_f", "days", "notice_days")} == {
        "preset": "automower", "enabled": True, "muted": False, "email": False,
        "title": "Automower winter storage",
        "message": "Time to plan the mower's winter storage.",
        "threshold_f": 50.0, "days": 7, "notice_days": 7}
    assert item["history"] == [] and item["last_sent_ms"] is None
    assert item["last_check_ms"] is None and item["run_start"] is None

    url = f"/api/alerts/headsups/{rid}"
    r = client.put(url, headers=H, json={"threshold_f": 45, "days": 10, "notice_days": 6,
                                         "title": " Winter\nstorage ", "message": "",
                                         "email": True, "muted": True})
    assert r.status_code == 200
    j = r.json()
    assert (j["threshold_f"], j["days"], j["notice_days"]) == (45.0, 10, 6)
    assert j["title"] == "Winter storage" and j["message"] == "" and j["email"] and j["muted"]
    # 10 days + 7 of notice is past the forecast's 16; nothing is stored.
    assert client.put(url, headers=H, json={"notice_days": 7}).status_code == 400
    assert client.put(url, headers=H, json={"title": "   "}).status_code == 400
    assert client.put(url, headers=H, json={"days": 16}).status_code == 422
    assert client.put(url, headers=H, json={"threshold_f": 500}).status_code == 422
    kept = client.get("/api/alerts/headsups", headers=H).json()["items"][0]
    assert (kept["days"], kept["notice_days"], kept["title"]) == (10, 6, "Winter storage")
    assert client.put("/api/alerts/headsups/ffff", headers=H, json={}).status_code == 404
    assert client.delete("/api/alerts/headsups/ffff", headers=H).status_code == 404
    assert client.delete(url, headers=G).status_code == 403
    assert client.delete(url, headers=H).json() == {"ok": True}
    assert client.get("/api/alerts/headsups", headers=H).json()["items"] == []


def test_the_list_is_capped(client):
    for _ in range(sh.MAX_ITEMS):
        assert client.post("/api/alerts/headsups", headers=H, json={}).status_code == 200
    assert client.post("/api/alerts/headsups", headers=H, json={}).status_code == 400
    ids = [i["id"] for i in client.get("/api/alerts/headsups", headers=H).json()["items"]]
    assert len(set(ids)) == sh.MAX_ITEMS


def test_off_and_on_again_re_arms_and_looks_now(client):
    from app import db
    rid = client.post("/api/alerts/headsups", headers=H, json={}).json()["id"]
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps(
        {"checkedMs": 5, rid: {"sentMs": 5, "history": [{"ts_ms": 5}]}})))
    url = f"/api/alerts/headsups/{rid}"
    # An edit that leaves it on re-arms nothing.
    assert client.put(url, headers=H, json={"days": 6}).json()["last_sent_ms"] == 5
    assert client.put(url, headers=H, json={"enabled": False}).json()["last_sent_ms"] == 5
    j = client.put(url, headers=H, json={"enabled": True}).json()
    assert j["last_sent_ms"] is None and j["history"] == [{"ts_ms": 5}]
    assert "checkedMs" not in json.loads(asyncio.run(db.get_kv(sh.KV_STATE)))


def test_the_test_button_sends_now_and_is_not_the_seasons_reminder(client, monkeypatch):
    from app import alerts, apns
    pushes: list[tuple] = []

    async def configured():
        return True

    async def send_to_all(title, body, **kw):
        pushes.append((title, body, kw.get("route"), kw.get("tier")))
        return {"sent": 1}

    monkeypatch.setattr(apns, "push_configured", configured)
    monkeypatch.setattr(apns, "send_to_all", send_to_all)
    # Quiet all day: a test asked for by hand still arrives.
    monkeypatch.setattr(alerts, "in_quiet_hours", lambda *a, **k: True)
    rid = client.post("/api/alerts/headsups", headers=H, json={}).json()["id"]
    r = client.post(f"/api/alerts/headsups/{rid}/test", headers=H)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["delivered"] is True
    assert len(pushes) == 1
    title, body, route, tier = pushes[0]
    assert title == "Automower winter storage (test)" and tier == "watch"
    assert body.startswith("Time to plan the mower's winter storage. Highs at or below 50°F")
    assert route == f"headsup/{rid}"
    item = r.json()["item"]
    assert item["last_sent_ms"] is None
    assert [(e["test"], e["title"]) for e in item["history"]] == [
        (True, "Automower winter storage (test)")]
    # It is in the server's alert history too, like every handled alert.
    recent = client.get("/api/alerts/recent", headers=H).json()["alerts"]
    assert recent[0]["kind"] == "headsup" and recent[0]["title"].endswith("(test)")
    # One a minute.
    assert client.post(f"/api/alerts/headsups/{rid}/test", headers=H).status_code == 429
    assert client.post("/api/alerts/headsups/ffff/test", headers=H).status_code == 404


def test_on_again_does_not_wait_out_a_failed_fetchs_half_hour(client):
    """The retry deadline is checked before the six hours, so leaving it
    kept "looks now" from being true (CodeRabbit, #164)."""
    from app import db
    rid = client.post("/api/alerts/headsups", headers=H, json={}).json()["id"]
    url = f"/api/alerts/headsups/{rid}"
    far = 4_000_000_000_000
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps({"retryAtMs": far})))
    # An ordinary edit keeps the retry where it was.
    client.put(url, headers=H, json={"days": 6})
    client.put(url, headers=H, json={"enabled": False})
    assert json.loads(asyncio.run(db.get_kv(sh.KV_STATE))) == {"retryAtMs": far}
    client.put(url, headers=H, json={"enabled": True})
    st = json.loads(asyncio.run(db.get_kv(sh.KV_STATE)))
    assert "retryAtMs" not in st and sh._check_due(st, far - 60_000)


def test_two_writes_at_once_both_land(client, monkeypatch):
    """Each write reads the list, changes it and writes it back across
    awaits. Without the lock the second add reads the list before the
    first has saved and its save drops the first (CodeRabbit, #164)."""
    from app import main as M
    real_load = sh.load_config

    async def slow_load():
        c = await real_load()
        await asyncio.sleep(0.05)        # the window the other write lands in
        return c

    monkeypatch.setattr(sh, "load_config", slow_load)

    async def both():
        return await asyncio.gather(
            M.post_headsup(M.HeadsUpIn(title="One")),
            M.post_headsup(M.HeadsUpIn(title="Two")))

    asyncio.run(both())
    monkeypatch.setattr(sh, "load_config", real_load)
    titles = sorted(h.title for h in asyncio.run(real_load()).items)
    assert titles == ["One", "Two"]


def test_a_backup_with_no_heads_ups_clears_the_ones_here(client):
    """A box backed up with none had none. Restoring it used to leave a
    reminder made since still sending (CodeRabbit, #164). A section that
    is malformed, or whose rows are all unusable, still changes nothing."""
    def titles():
        return [i["title"] for i in
                client.get("/api/alerts/headsups", headers=H).json()["items"]]

    payload = client.get("/api/config/backup", headers=H).json()
    assert payload["seasonal_headsups"] == {"items": []}
    client.post("/api/alerts/headsups", headers=H, json={"title": "Later"})
    for unusable in ({"items": "none"}, {"items": [{"id": "NOT HEX"}]}, {}, []):
        r = client.post("/api/config/restore", headers=H,
                        json={**payload, "seasonal_headsups": unusable})
        assert r.status_code == 200 and titles() == ["Later"], unusable
    r = client.post("/api/config/restore", headers=H, json=payload)
    assert r.status_code == 200 and r.json()["restored"]["seasonal_headsups"] == 0
    assert titles() == []


def test_a_backup_holding_only_an_empty_heads_up_list_restores(client):
    """The clear was applied and then the restore answered 400, because
    the guard counted rows and an empty list has none (CodeRabbit, #164)."""
    client.post("/api/alerts/headsups", headers=H, json={"title": "Later"})
    r = client.post("/api/config/restore", headers=H,
                    json={"version": 1, "seasonal_headsups": {"items": []}})
    assert r.status_code == 200, r.text
    assert r.json()["restored"]["seasonal_headsups"] == 0
    assert client.get("/api/alerts/headsups", headers=H).json()["items"] == []
    # Nothing usable is still refused, and still changes nothing.
    client.post("/api/alerts/headsups", headers=H, json={"title": "Kept"})
    for unusable in ({"items": "none"}, {"items": [{"id": "NOT HEX"}]}, {}):
        r = client.post("/api/config/restore", headers=H,
                        json={"version": 1, "seasonal_headsups": unusable})
        assert r.status_code == 400, unusable
    assert [i["title"] for i in client.get("/api/alerts/headsups", headers=H)
            .json()["items"]] == ["Kept"]


def test_a_restore_during_an_edit_is_not_written_over(client, monkeypatch):
    """An edit holds the list it read across awaits. A restore that saved
    in that window was replaced by the edit's older list, bringing back a
    reminder the backup had removed (CodeRabbit, #164)."""
    from app import config_backup
    from app import main as M
    rid = client.post("/api/alerts/headsups", headers=H, json={"title": "Old"}).json()["id"]
    real_load = sh.load_config

    async def slow_load():
        c = await real_load()
        await asyncio.sleep(0.05)        # the window the restore lands in
        return c

    async def both():
        edit = asyncio.ensure_future(M.put_headsup(rid, M.HeadsUpIn(days=6)))
        await asyncio.sleep(0.01)        # the edit has read its list
        monkeypatch.setattr(sh, "load_config", real_load)
        await config_backup.import_config(
            {"version": 1, "seasonal_headsups": {"items": []}})
        await edit

    monkeypatch.setattr(sh, "load_config", slow_load)
    asyncio.run(both())
    assert asyncio.run(real_load()).items == []


def test_on_again_during_the_forecast_read_stays_re_armed(client, monkeypatch):
    """The tick read the state, then waited on the forecast. Turning a
    reminder back on in that wait cleared its mark, and the tick's save of
    the state it had read put the mark back: silent for the season
    (CodeRabbit, #164). A reminder removed in the wait stays removed."""
    from app import db
    from app import forecast_snapshots as fs
    from app import main as M
    now_ms = int(NOON.timestamp() * 1000)
    a = client.post("/api/alerts/headsups", headers=H, json={"title": "A"}).json()["id"]
    b = client.post("/api/alerts/headsups", headers=H, json={"title": "B"}).json()["id"]
    gone = client.post("/api/alerts/headsups", headers=H, json={"title": "Gone"}).json()["id"]
    client.put(f"/api/alerts/headsups/{b}", headers=H, json={"enabled": False})
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps({b: {"sentMs": now_ms - 1000}})))
    sent: list[str] = []

    async def fetch(lat, lon):
        await M.put_headsup(b, M.HeadsUpIn(enabled=True))
        await M.delete_headsup(gone)
        return _highs(COLD_FROM_7, NOON.date())

    async def deliver(cfg, subject, body, push_title, push_body, email_ok=True, **kw):
        sent.append(push_title)
        return True

    monkeypatch.setattr(sh, "fetch_highs", fetch)
    monkeypatch.setattr(fs, "coords", lambda devs: (40.3, -79.7))
    asyncio.run(sh.check(_Cfg(), [], now_ms, deliver))
    st = _state()
    assert sorted(sent) == ["A", "Gone"]                 # the tick's own list
    assert st[a]["sentMs"] == now_ms                     # its send is kept
    assert "sentMs" not in st.get(b, {})                 # still re-armed
    assert gone not in st                                # not brought back
    # B was not in this tick's list, so "look now" stands for the next one.
    assert sh._check_due(st, now_ms + 60_000)


def test_on_again_during_a_failed_forecast_read_stays_re_armed(client, monkeypatch):
    from app import db
    from app import forecast_snapshots as fs
    from app import main as M
    now_ms = int(NOON.timestamp() * 1000)
    client.post("/api/alerts/headsups", headers=H, json={"title": "A"})
    b = client.post("/api/alerts/headsups", headers=H, json={"title": "B"}).json()["id"]
    client.put(f"/api/alerts/headsups/{b}", headers=H, json={"enabled": False})
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps({b: {"sentMs": now_ms - 1000}})))

    async def fetch(lat, lon):
        await M.put_headsup(b, M.HeadsUpIn(enabled=True))
        raise RuntimeError("upstream down")

    async def deliver(*a, **k):
        return True

    monkeypatch.setattr(sh, "fetch_highs", fetch)
    monkeypatch.setattr(fs, "coords", lambda devs: (40.3, -79.7))
    asyncio.run(sh.check(_Cfg(), [], now_ms, deliver))
    st = _state()
    assert "sentMs" not in st.get(b, {})
    # With nobody writing in the wait, the half hour is kept as before.
    assert st.get("retryAtMs") == now_ms + sh.RETRY_AFTER_MS


def test_the_config_backup_carries_the_heads_ups_and_not_their_history(client):
    from app import db
    rid = client.post("/api/alerts/headsups", headers=H,
                      json={"title": "Sprinklers", "threshold_f": 38, "days": 3,
                            "notice_days": 10, "email": True}).json()["id"]
    asyncio.run(db.set_kv(sh.KV_STATE, json.dumps({rid: {"sentMs": 5}})))
    backup = client.get("/api/config/backup", headers=H)
    assert backup.status_code == 200
    payload = backup.json()
    assert payload["seasonal_headsups"]["items"][0]["title"] == "Sprinklers"
    assert "sentMs" not in json.dumps(payload["seasonal_headsups"])
    client.delete(f"/api/alerts/headsups/{rid}", headers=H)
    r = client.post("/api/config/restore", headers=H, json=payload)
    assert r.status_code == 200 and r.json()["restored"]["seasonal_headsups"] == 1
    back = client.get("/api/alerts/headsups", headers=H).json()["items"]
    assert [(i["id"], i["title"], i["threshold_f"], i["days"], i["notice_days"], i["email"])
            for i in back] == [(rid, "Sprinklers", 38.0, 3, 10, True)]
    assert back[0]["last_sent_ms"] is None           # a restored box starts armed


def test_the_monitor_runs_the_check_ahead_of_the_unguarded_ones(client, monkeypatch):
    """Wired into the alert monitor beside the crawlspace watch, before
    the checks that can raise (a module nothing calls passes every test
    above)."""
    from app import alerts
    ran: list[int] = []

    async def push_on():
        return True

    async def boom(self, *a, **k):
        raise RuntimeError("threshold rules down")

    async def watch(cfg, devices, now_ms, deliver):
        assert deliver is alerts._deliver
        ran.append(now_ms)
    monkeypatch.setattr(alerts.apns, "push_configured", push_on)
    monkeypatch.setattr(alerts.AlertMonitor, "_check_threshold_rules", boom)
    monkeypatch.setattr(alerts.AlertMonitor, "_check_storm_summaries", boom)
    monkeypatch.setattr(sh, "check", watch)
    try:
        asyncio.run(alerts.AlertMonitor()._tick())
    except RuntimeError:
        pass
    assert len(ran) == 1


def test_the_forecast_request_asks_for_sixteen_days_in_fahrenheit(monkeypatch):
    import httpx
    seen: dict = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"daily": {"time": ["2026-11-19", "2026-11-20"],
                              "temperature_2m_max": [51.0, None]}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            seen["url"], seen["params"] = url, params
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    rows = asyncio.run(sh.fetch_highs(40.3, -79.7))
    assert rows == [(dt.date(2026, 11, 19), 51.0), (dt.date(2026, 11, 20), None)]
    assert seen["url"] == "https://api.open-meteo.com/v1/forecast"
    p = seen["params"]
    assert p["forecast_days"] == 16 and p["temperature_unit"] == "fahrenheit"
    assert p["daily"] == "temperature_2m_max" and (p["latitude"], p["longitude"]) == (40.3, -79.7)


def test_a_heads_up_alert_is_a_watch_never_urgent():
    from app import alerts
    assert alerts.severity_of("headsup") == "watch"
