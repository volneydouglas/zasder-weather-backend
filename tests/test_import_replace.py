"""Replacing a span on import (2.9, Ken Dreyfuss).

A °C file imported as US units stored thirteen October days of 14 °F
afternoons. Importing the corrected file changed nothing: rows insert
with INSERT OR IGNORE and the wrong ones held their timestamps. `replace`
clears what ONE station has stored between the file's first and last
timestamp and puts the file there. It deletes, so what is pinned here is
mostly what it must NOT touch: another station, the rows either side of
the span, and everything when the file is bad.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

os.environ.setdefault("API_TOKEN", "test-api-token-0123456789abcdef0123")

from app import archive_import as ai  # noqa: E402

H = {"Authorization": "Bearer test-api-token"}

MAC = "AA:BB:CC:00:09:01"
OTHER = "AA:BB:CC:00:09:02"
# 2026-10-05 00:00:00 UTC. The suite runs with the server zone at UTC here.
BASE = 1_791_158_400
STEP = 300


def _seed(mac: str, rows: list[tuple[int, float]]) -> None:
    """Stored rows, as a live station (or an earlier wrong import) left them."""
    from app import db

    async def go():
        await db.upsert_device(mac, {"name": mac[-2:]})
        await db.insert_observations(
            mac, [{"dateutc": s * 1000, "tempf": t} for s, t in rows],
            received=False)
    asyncio.run(go())


def _stored(mac: str) -> list[tuple[int, float]]:
    from app import db

    async def go():
        async with db.connect() as conn:
            rows = await (await conn.execute(
                "SELECT dateutc_ms, tempf FROM observations WHERE mac = ? "
                "ORDER BY dateutc_ms", (mac,))).fetchall()
        return [(int(r[0]) // 1000, r[1]) for r in rows]
    return asyncio.run(go())


def _daily(mac: str, day: str) -> dict | None:
    from app import db

    async def go():
        async with db.connect() as conn:
            row = await (await conn.execute(
                "SELECT * FROM daily_rollups WHERE mac = ? AND day = ?",
                (mac, day))).fetchone()
        return dict(row) if row else None
    return asyncio.run(go())


def _dirty() -> str | None:
    from app import db
    return asyncio.run(db.get_kv("rollups_dirty"))


def _wait():
    import time as _t
    for _ in range(600):
        if ai.status().get("state") != "running":
            break
        _t.sleep(0.02)
    return ai.status()


def _csv(rows: list[tuple[int, float]]) -> str:
    return "when,temp\n" + "".join(f"{s},{t}\n" for s, t in rows)


def _setup(monkeypatch):
    """The wrong import (°C numbers stored as °F) on MAC at BASE+1h..+3h
    every 5 minutes, rows outside the span on both sides, and another
    station with rows inside the same span."""
    from app import db
    monkeypatch.setattr(db.settings, "insights", True)
    monkeypatch.setattr(db.settings, "timezone", "UTC")
    wrong = [(BASE + 3600 + i * STEP, 14.0) for i in range(25)]     # 01:00..03:00
    _seed(MAC, [(BASE + 600, 61.0)] + wrong + [(BASE + 4 * 3600, 66.0)])
    _seed(OTHER, [(BASE + 3600 + i * STEP, 55.0) for i in range(25)])
    return wrong


def _body(rows, **extra):
    return {"mac": MAC, "csv": _csv(rows), "mapping": {"temp": "tempf"},
            "time_column": "when", **extra}


def test_importing_the_right_file_over_the_wrong_one_changes_nothing_without_replace(
        client, monkeypatch):
    """Why the switch exists."""
    wrong = _setup(monkeypatch)
    right = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H, json=_body(right)).status_code == 200
    st = _wait()
    assert st["state"] == "done" and st["inserted"] == 0
    assert "replace" not in st and "replaced" not in st
    assert _stored(MAC)[1:-1] == wrong


def test_replace_clears_the_files_span_for_that_station_and_nothing_else(
        client, monkeypatch):
    wrong = _setup(monkeypatch)
    other_before = _stored(OTHER)
    # The corrected file is hourly-ish: fewer rows than what it replaces,
    # so stored timestamps the file does not name must go too.
    right = [(BASE + 3600 + i * 2 * STEP, 57.2 + i * 0.1) for i in range(13)]  # 01:00..03:00
    assert right[0][0] == wrong[0][0] and right[-1][0] == wrong[-1][0]
    r = client.post("/api/import/csv", headers=H, json=_body(right, replace=True))
    assert r.status_code == 200, r.text
    assert r.json()["replace"] is True
    st = _wait()
    assert st["state"] == "done", st
    assert st["replace"] is True
    assert st["replaced"] == 25 and st["inserted"] == 13 and st["read"] == 13
    assert st["first_ms"] == right[0][0] * 1000 and st["last_ms"] == right[-1][0] * 1000
    got = _stored(MAC)
    # Either side of the span: untouched, to the row.
    assert got[0] == (BASE + 600, 61.0) and got[-1] == (BASE + 4 * 3600, 66.0)
    assert got[1:-1] == [(s, pytest.approx(t)) for s, t in right]
    # The other station had rows at the very same timestamps.
    assert _stored(OTHER) == other_before
    # The day's ledger was refolded from what is stored now: the 14 °F
    # minimum a fold cannot take back is gone, and the marker with it.
    day = _daily(MAC, "2026-10-05")
    assert day["tempf_min"] == pytest.approx(57.2)
    assert day["tempf_max"] == pytest.approx(66.0)
    assert _daily(OTHER, "2026-10-05")["tempf_min"] == pytest.approx(55.0)
    assert _dirty() is None


def test_a_dry_run_of_a_replace_says_what_it_would_clear_and_clears_nothing(
        client, monkeypatch):
    wrong = _setup(monkeypatch)
    before = _stored(MAC)
    right = [(s, 57.2) for s, _ in wrong[:10]]
    r = client.post("/api/import/csv", headers=H,
                    json=_body(right, replace=True, dry_run=True))
    assert r.status_code == 200, r.text
    st = _wait()
    assert st["state"] == "done" and st["dry_run"] is True
    assert st["read"] == 10 and st["inserted"] == 0 and st["replaced"] == 0
    assert st["first_ms"] == right[0][0] * 1000 and st["last_ms"] == right[-1][0] * 1000
    # This station's rows inside the file's own ends, both ends included.
    assert st["in_span"] == 10
    assert _stored(MAC) == before
    assert _dirty() is None


def test_a_file_with_no_usable_row_clears_nothing(client, monkeypatch):
    _setup(monkeypatch)
    before = _stored(MAC)
    # Every row parses, none has a usable time: nothing to place a span by.
    body = {"mac": MAC, "csv": "when,temp\nyesterday,57\nnoon,58\n",
            "mapping": {"temp": "tempf"}, "time_column": "when", "replace": True}
    assert client.post("/api/import/csv", headers=H, json=body).status_code == 200
    st = _wait()
    assert st["state"] == "done" and st["read"] == 0 and st["replaced"] == 0
    assert "first_ms" not in st
    assert _stored(MAC) == before
    assert _dirty() is None


def test_a_file_that_stops_reading_part_way_clears_nothing(client, monkeypatch, tmp_path):
    """The whole file is read and sorted before the first row is cleared:
    a file that breaks after its good rows must not have replaced them."""
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    wrong = _setup(monkeypatch)
    before = _stored(MAC)
    # Past the header read's first buffer, so the door accepts the file
    # and the break is met by the job, 3,000 good rows in.
    good = _csv([(wrong[0][0] + i, 57.2) for i in range(3000)]).encode()
    broken = good + b"1791170000,\xff\xfe58\n"          # not UTF-8
    r = client.post("/api/import/csv/file", headers=H, content=broken,
                    params={"mac": MAC, "time_column": "when", "replace": "true",
                            "mapping": json.dumps({"temp": "tempf"})})
    assert r.status_code == 200, r.text
    st = _wait()
    assert st["state"] == "error", st
    assert st["replaced"] == 0 and st["inserted"] == 0
    assert _stored(MAC) == before
    assert _dirty() is None


def test_the_file_door_replaces_too(client, monkeypatch, tmp_path):
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    wrong = _setup(monkeypatch)
    # Out of order on purpose: the span is cleared in time order.
    right = [(s, 57.2) for s, _ in reversed(wrong)]
    r = client.post("/api/import/csv/file", headers=H, content=_csv(right).encode(),
                    params={"mac": MAC, "time_column": "when", "replace": "true",
                            "mapping": json.dumps({"temp": "tempf"})})
    assert r.status_code == 200, r.text
    assert r.json()["replace"] is True
    st = _wait()
    assert st["state"] == "done", st
    assert st["replaced"] == 25 and st["inserted"] == 25
    got = _stored(MAC)
    assert [t for _, t in got] == [61.0] + [57.2] * 25 + [66.0]
    assert len(_stored(OTHER)) == 25


def test_a_replace_cancelled_part_way_leaves_no_hole(client, monkeypatch):
    """Each batch clears only as far as its own last row, in the same
    transaction as its insert: after a cancel the span is new up to the
    last batch and still the OLD rows after it. Never empty."""
    wrong = _setup(monkeypatch)
    monkeypatch.setattr(ai, "BATCH_ROWS", 10)
    right = [(s, 57.2) for s, _ in wrong]

    async def run():
        from app import db
        real = db.replace_observations
        calls = []

        async def once(mac, rows, **kw):
            out = await real(mac, rows, **kw)
            calls.append(kw)
            ai.cancel()                       # after the first batch lands
            return out
        monkeypatch.setattr(db, "replace_observations", once)
        rows = ai.csv_rows(_csv(right), {"temp": "tempf"}, time_column="when")
        st = await ai.run_import(MAC, rows, kind="csv", ordered=False, replace=True)
        return st, calls
    st, calls = asyncio.run(run())
    assert st["state"] == "cancelled"
    assert len(calls) == 1
    assert calls[0] == {"after_ms": wrong[0][0] * 1000 - 1,
                        "through_ms": wrong[9][0] * 1000}
    assert st["replaced"] == 10 and st["inserted"] == 10
    temps = [t for _, t in _stored(MAC)]
    assert temps == [61.0] + [57.2] * 10 + [14.0] * 15 + [66.0]
    # Rows changed, so the ledger was refolded even though it was cancelled.
    assert _daily(MAC, "2026-10-05")["tempf_min"] == pytest.approx(14.0)
    assert _daily(MAC, "2026-10-05")["tempf_n"] == 27
    assert _dirty() is None


def test_the_clear_and_the_insert_are_one_transaction(client, monkeypatch):
    """If the insert half fails, the delete half did not happen."""
    wrong = _setup(monkeypatch)
    before = _stored(MAC)
    from app import db, insights

    async def boom(*a, **k):
        raise RuntimeError("the fold failed")
    monkeypatch.setattr(insights, "update_rollups", boom)

    async def run():
        with pytest.raises(RuntimeError):
            await db.replace_observations(
                MAC, [{"dateutc": wrong[3][0] * 1000, "tempf": 57.2}],
                after_ms=wrong[0][0] * 1000 - 1, through_ms=wrong[-1][0] * 1000)
    asyncio.run(run())
    assert _stored(MAC) == before


def test_the_span_is_exclusive_below_and_inclusive_above(client, monkeypatch):
    wrong = _setup(monkeypatch)
    from app import db

    async def run():
        return await db.replace_observations(
            MAC, [{"dateutc": wrong[5][0] * 1000 + 1000, "tempf": 57.2}],
            after_ms=wrong[4][0] * 1000, through_ms=wrong[6][0] * 1000)
    removed, added = asyncio.run(run())
    assert (removed, added) == (2, 1)        # rows 5 and 6; row 4 is the fence
    secs = [s for s, _ in _stored(MAC)]
    assert wrong[4][0] in secs and wrong[7][0] in secs
    assert wrong[5][0] not in secs and wrong[6][0] not in secs
    with pytest.raises(ValueError):
        asyncio.run(db.replace_observations(MAC, [], after_ms=5, through_ms=5))
    # Rows with no timestamp are no rows: the span is still cleared.
    assert asyncio.run(db.replace_observations(
        MAC, [{"tempf": 1.0}], after_ms=wrong[7][0] * 1000 - 1,
        through_ms=wrong[7][0] * 1000)) == (1, 0)


def test_a_span_reaching_before_the_thinned_history_is_refused_untouched(
        client, monkeypatch):
    """Days before the thin watermark were folded from raw rows that no
    longer exist; a rebuild keeps their ledger rows as they are, so a
    replace there would leave the old minima standing. Refused, before
    anything is cleared."""
    wrong = _setup(monkeypatch)
    before = _stored(MAC)
    from app import db
    asyncio.run(db.set_kv("history_thin_before_ms", str((BASE + 86400 * 3) * 1000)))
    right = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(right, replace=True)).status_code == 200
    st = _wait()
    assert st["state"] == "error" and "thinned" in st["error"]
    assert "2026-10-08" in st["error"] and "Nothing was changed" in st["error"]
    assert _stored(MAC) == before
    assert _dirty() is None
    # A span wholly after the watermark goes through.
    asyncio.run(db.set_kv("history_thin_before_ms", str(BASE * 1000)))
    assert client.post("/api/import/csv", headers=H,
                       json=_body(right, replace=True)).status_code == 200
    assert _wait()["state"] == "done"


def test_a_failed_refold_leaves_the_marker_for_the_boot_heal(client, monkeypatch):
    wrong = _setup(monkeypatch)
    from app import insights

    async def boom(mac=None):
        raise RuntimeError("no room")
    monkeypatch.setattr(insights, "rebuild", boom)
    right = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(right, replace=True)).status_code == 200
    st = _wait()
    assert st["state"] == "error" and st["replaced"] == 25
    assert (_dirty() or "").startswith("import-replace-")


def test_a_marker_somebody_else_set_is_not_cleared_by_a_replace(client, monkeypatch):
    wrong = _setup(monkeypatch)
    from app import db
    asyncio.run(db.set_kv("rollups_dirty", "a-repair-set-this"))
    right = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(right, replace=True)).status_code == 200
    assert _wait()["state"] == "done"
    assert _dirty() == "a-repair-set-this"


def test_with_insights_off_a_replace_still_replaces_and_marks_nothing(client, monkeypatch):
    wrong = _setup(monkeypatch)
    from app import db
    monkeypatch.setattr(db.settings, "insights", False)
    right = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(right, replace=True)).status_code == 200
    st = _wait()
    assert st["state"] == "done" and st["replaced"] == 25 and st["inserted"] == 25
    assert _dirty() is None


def test_the_stored_et_of_a_day_that_only_lost_rows_is_dropped(client, monkeypatch):
    """insert_observations drops the stored ET of days its NEW rows land
    on; a replace also empties days the file has no row for."""
    _setup(monkeypatch)
    from app import db

    async def run():
        async with db.connect() as conn:
            for day in ("2026-10-04", "2026-10-05", "2026-10-06", "2026-10-07"):
                await conn.execute(
                    "INSERT INTO daily_et (mac, day, et_in, method, computed_ms) "
                    "VALUES (?, ?, 0.2, 'pm', 1)", (MAC, day))
                await conn.execute(
                    "INSERT INTO daily_et (mac, day, et_in, method, computed_ms) "
                    "VALUES (?, ?, 0.2, 'pm', 1)", (OTHER, day))
            await conn.commit()
        # Clears 10-05 00:10 .. 10-06 23:00; the one new row is on 10-05.
        await db.replace_observations(
            MAC, [{"dateutc": (BASE + 3600) * 1000, "tempf": 57.2}],
            after_ms=(BASE + 600) * 1000, through_ms=(BASE + 86400 + 23 * 3600) * 1000)
        async with db.connect() as conn:
            rows = await (await conn.execute(
                "SELECT mac, day FROM daily_et ORDER BY mac, day")).fetchall()
        return [tuple(r) for r in rows]
    left = asyncio.run(run())
    assert [d for m, d in left if m == MAC] == ["2026-10-04", "2026-10-07"]
    assert len([d for m, d in left if m == OTHER]) == 4


# ── "is this file in Celsius?" ────────────────────────────────────────

def test_the_celsius_question_needs_enough_readings_and_a_low_ceiling():
    assert ai.celsius_suspected(12, 24.0) is True
    assert ai.celsius_suspected(11, 24.0) is False       # too few to say
    assert ai.celsius_suspected(500, 45.0) is True
    assert ai.celsius_suspected(500, 45.1) is False      # one warm reading: °F
    assert ai.celsius_suspected(500, None) is False


def test_a_us_file_whose_temperatures_never_pass_45_is_flagged_not_converted(
        client, monkeypatch):
    from app import db
    monkeypatch.setattr(db.settings, "timezone", "UTC")
    _seed(MAC, [(BASE - 86400, 60.0)])
    celsius = [(BASE + i * STEP, 9.0 + i * 0.5) for i in range(30)]   # 9.0 .. 23.5
    r = client.post("/api/import/csv", headers=H, json=_body(celsius, dry_run=True))
    assert r.status_code == 200, r.text
    st = _wait()
    assert st["celsius_suspected"] is True
    assert st["temp_lo"] == 9.0 and st["temp_hi"] == 23.5
    # Said, never acted on: a real import stores the numbers as given.
    assert client.post("/api/import/csv", headers=H, json=_body(celsius)).status_code == 200
    st = _wait()
    assert st["celsius_suspected"] is True and st["inserted"] == 30
    assert _stored(MAC)[1] == (BASE, 9.0)


def test_a_file_declared_metric_is_not_asked_the_question(client, monkeypatch):
    from app import db
    monkeypatch.setattr(db.settings, "timezone", "UTC")
    _seed(MAC, [(BASE - 86400, 60.0)])
    celsius = [(BASE + i * STEP, 9.0 + i * 0.5) for i in range(30)]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(celsius, dry_run=True, units="metric")).status_code == 200
    st = _wait()
    assert "celsius_suspected" not in st and "temp_hi" not in st


def test_a_warm_us_file_is_not_flagged_and_indoor_stands_in_when_outdoor_is_absent(
        client, monkeypatch):
    from app import db
    monkeypatch.setattr(db.settings, "timezone", "UTC")
    _seed(MAC, [(BASE - 86400, 60.0)])
    warm = [(BASE + i * STEP, 40.0 + i) for i in range(30)]          # up to 69
    assert client.post("/api/import/csv", headers=H,
                       json=_body(warm, dry_run=True)).status_code == 200
    st = _wait()
    assert st["celsius_suspected"] is False and st["temp_hi"] == 69.0
    indoor = dict(_body([(BASE + i * STEP, 21.0) for i in range(30)], dry_run=True),
                  mapping={"temp": "tempinf"})
    assert client.post("/api/import/csv", headers=H, json=indoor).status_code == 200
    st = _wait()
    assert st["celsius_suspected"] is True and st["temp_hi"] == 21.0
    # No temperature column at all: nothing to ask about.
    none = dict(_body([(BASE + i * STEP, 40) for i in range(30)], dry_run=True),
                mapping={"temp": "humidity"})
    assert client.post("/api/import/csv", headers=H, json=none).status_code == 200
    st = _wait()
    assert st["celsius_suspected"] is False and "temp_hi" not in st


def test_the_catalogue_says_the_server_can_replace(client):
    assert client.get("/api/import/csv/fields", headers=H).json()["replace"] is True


def test_the_status_never_answers_with_the_last_job_once_a_door_has_accepted(
        client, monkeypatch):
    """The app starts a dry run and reads the status for the replace
    confirmation's numbers. The task does not start until the loop turns,
    and the status used to answer with the previous job, finished, until
    it did: the confirmation could show the last file's span."""
    wrong = _setup(monkeypatch)
    first = [(s, 57.2) for s, _ in wrong]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(first, replace=True, dry_run=True)).status_code == 200
    assert _wait()["in_span"] == 25
    seen = {}

    async def never(*a, **k):
        seen.update(ai.status())
        ai.release()
    monkeypatch.setattr(ai, "run_import", never)
    other = [(s, 57.2) for s, _ in wrong[:3]]
    assert client.post("/api/import/csv", headers=H,
                       json=_body(other, replace=True, dry_run=True)).status_code == 200
    import time as _t
    for _ in range(200):
        if seen:
            break
        _t.sleep(0.01)
    assert seen["state"] == "running" and "in_span" not in seen
    assert seen["replace"] is True and seen["dry_run"] is True


def _rain_rows(mac: str) -> list[tuple[int, float | None]]:
    from app import db

    async def go():
        async with db.connect() as conn:
            rows = await (await conn.execute(
                "SELECT dateutc_ms, dailyrainin FROM observations WHERE mac = ? "
                "ORDER BY dateutc_ms", (mac,))).fetchall()
        return [(int(r[0]) // 1000, r[1]) for r in rows]
    return asyncio.run(go())


@pytest.mark.parametrize("insights_on", [False, True])
def test_a_day_that_lost_an_interval_has_its_counter_recomputed(
        client, monkeypatch, insights_on):
    """CodeRabbit, PR #163. Three imported 0.1 in intervals leave running
    counters 0.1, 0.2, 0.3. Replace the middle one with a row that has no
    rain: the file brings no interval of its own, so nothing asked for the
    day's counters to be recomputed and the last row still said 0.3 over
    intervals that now add up to 0.2. With insights off, too."""
    from app import db
    from app.day_rain import day_rain_in
    monkeypatch.setattr(db.settings, "insights", insights_on)
    monkeypatch.setattr(db.settings, "timezone", "UTC")
    asyncio.run(db.upsert_device(MAC, {"name": "Rain"}))
    t = [BASE + 3600, BASE + 3900, BASE + 4200]
    rows = [ai.weewx_row({"dateTime": s, "usUnits": 1, "rain": 0.1, "outTemp": 60})
            for s in t]
    assert asyncio.run(ai.run_import(MAC, rows, kind="weewx"))["inserted"] == 3
    assert [c for _, c in _rain_rows(MAC)] == pytest.approx([0.1, 0.2, 0.3])
    body = {"mac": MAC, "csv": f"when,temp\n{t[1]},61\n",
            "mapping": {"temp": "tempf"}, "time_column": "when", "replace": True}
    assert client.post("/api/import/csv", headers=H, json=body).status_code == 200
    st = _wait()
    assert st["state"] == "done" and st["replaced"] == 1 and st["inserted"] == 1
    got = _rain_rows(MAC)
    assert got[0][1] == pytest.approx(0.1)
    assert got[1][1] is None                     # absent, not zero
    assert got[2][1] == pytest.approx(0.2)
    if insights_on:
        assert day_rain_in(_daily(MAC, "2026-10-05")) == pytest.approx(0.2)
        assert _dirty() is None


def test_the_status_names_the_job_the_door_started(client, monkeypatch, tmp_path):
    """CodeRabbit, PR #163. The status is one record for the whole server.
    An app that reads a dry run's answer before a replace must be able to
    tell its own dry run from one another app started in between."""
    import tempfile
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    wrong = _setup(monkeypatch)
    right = [(s, 57.2) for s, _ in wrong]
    a = client.post("/api/import/csv", headers=H,
                    json=_body(right, replace=True, dry_run=True)).json()
    sa = _wait()
    assert len(a["job"]) == 16 and sa["job"] == a["job"] and sa["state"] == "done"
    b = client.post("/api/import/csv/file", headers=H, content=_csv(right[:3]).encode(),
                    params={"mac": MAC, "time_column": "when", "replace": "true",
                            "dry_run": "true",
                            "mapping": json.dumps({"temp": "tempf"})}).json()
    sb = _wait()
    assert sb["job"] == b["job"] != a["job"]
    assert sb["in_span"] == 3
    # A job started without a door (a direct call) still has one.
    st = asyncio.run(ai.run_import(MAC, iter([]), kind="weewx", dry_run=True))
    assert len(st["job"]) == 16 and st["job"] not in (a["job"], b["job"])
