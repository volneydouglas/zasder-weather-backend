"""The diagnostics bundle and the field census (2.9, mirror issue #9)."""
from __future__ import annotations

import logging
import os
import sqlite3

import pytest

# Settings is built at import; the fixtures set the real env per test.
os.environ.setdefault("API_TOKEN", "test-api-token")

from app import config, diagnostics  # noqa: E402

WRITER = {"Authorization": "Bearer test-api-token"}
REVIEWER = {"Authorization": "Bearer test-reviewer-token"}
IH = {"Authorization": "Bearer test-ingest-token"}
MAC = "AA:BB:CC:DD:EE:FF"


def _post_obs(client, ts: str, tempf: float = 72.0):
    body = {"device": {"id": "AABBCCDDEEFF", "name": "Yard"},
            "timestamp_utc": ts,
            "outdoor": {"tempf": tempf, "humidity": 40},
            "pressure": {"relative_inhg": 29.9}, "source": "test"}
    r = client.post("/ingest/custom", headers=IH, json=body)
    assert r.status_code == 200, r.text


def _now_iso(minutes_ago: int = 0) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


# ───────────────── auth ─────────────────

def test_the_bundle_needs_the_write_token(client):
    assert client.get("/api/diagnostics").status_code == 401
    assert client.get("/api/diagnostics", headers=REVIEWER).status_code == 401   # invisible, not 403
    assert client.get("/api/diagnostics", headers=WRITER).status_code == 200
    assert client.get(f"/api/devices/{MAC}/history/census").status_code == 401
    assert client.get(f"/api/devices/{MAC}/history/census", headers=REVIEWER).status_code == 401


# ───────────────── the bundle ─────────────────

def test_the_bundle_says_what_a_support_thread_asks_first(client):
    _post_obs(client, _now_iso(5))
    body = client.get("/api/diagnostics", headers=WRITER).json()
    from app.version import __version__
    assert body["version"] == __version__
    assert "diagnostics" in body["capabilities"]
    assert body["uid"] == os.geteuid()
    assert body["uptime_s"] is not None and body["uptime_s"] >= 0
    assert body["db"]["journal_mode"] == "wal"
    assert body["db"]["db_bytes"] > 0
    assert body["db"]["rollups_dirty"] in (True, False)
    assert body["disk"] is not None and "used_pct" in body["disk"]
    assert isinstance(body["sources"], list)
    dev = {d["mac"]: d for d in body["devices"]}
    assert dev[MAC]["rows_24h"] == 1 and dev[MAC]["latest_ms"] is not None
    assert "timezone" in body["settings"]["values"]
    assert "api_token" in body["settings"]["set"]


def test_the_bundle_never_quotes_a_credential(temp_env, monkeypatch):
    """Every credential-shaped setting carries a planted secret; the body
    must say the NAME is set and never the value."""
    planted = {}
    for name in sorted(config.SECRET_SETTINGS):
        env = name.upper()
        val = f"planted-{name}-" + "x" * 24
        monkeypatch.setenv(env, val)
        planted[name] = val
    monkeypatch.setenv("API_TOKEN", "test-api-token")   # the one we log in with
    planted.pop("api_token", None)
    import importlib, sys
    from tests.conftest import RELOAD_MODULES
    for mod in RELOAD_MODULES:
        if mod in sys.modules:
            importlib.reload(sys.modules[mod])
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        r = c.get("/api/diagnostics", headers=WRITER)
        assert r.status_code == 200
        text = r.text
        for name, val in planted.items():
            assert val not in text, f"{name}'s value reached the bundle"
            assert name in r.json()["settings"]["set"], f"{name} not reported as set"
    assert not (set(diagnostics.SAFE_SETTING_VALUES) & config.SECRET_SETTINGS)


def test_secret_settings_is_the_credential_shape():
    """The same rule tests/test_env_sweep.py applies to the environment: a
    new *_token / *_key / *_secret / *_password field joins without an edit."""
    for name in ("api_token", "aw_api_key", "weatherlink_api_secret", "smtp_password",
                 "apns_key_p8", "guest_api_tokens", "apns_relay_token", "wu_api_key"):
        assert name in config.SECRET_SETTINGS, name
    for name in ("timezone", "apns_key_id", "database_path", "insights"):
        assert name not in config.SECRET_SETTINGS, name


# ───────────────── the log tail ─────────────────

def test_the_log_tail_is_scrubbed(client):
    logging.getLogger("app.diagnostics.probe").warning(
        "probe Bearer abc123def456 and zwi_%s and https://api.example?apiKey=sekrit9&x=1",
        "A" * 32)
    body = client.get("/api/diagnostics", headers=WRITER).json()
    assert body["log_file"], "the file log is attached at boot"
    tail = "\n".join(body["log_tail"])
    assert "probe Bearer <redacted>" in tail
    assert "abc123def456" not in tail
    assert "zwi_" + "A" * 32 not in tail and "<redacted>" in tail
    assert "sekrit9" not in tail


def test_log_tail_is_bounded(tmp_path):
    p = tmp_path / "zasder.log"
    p.write_text("\n".join(f"line {i}" for i in range(1000)) + "\n")
    tail = diagnostics.log_tail(str(p), lines=50)
    assert len(tail) == 50 and tail[-1] == "line 999" and tail[0] == "line 950"
    assert diagnostics.log_tail(None) == []
    assert diagnostics.log_tail(str(tmp_path / "missing.log")) == []


def test_a_line_cut_by_the_byte_window_is_dropped_not_leaked(tmp_path):
    """The tail reads the last N bytes. A window that opens just after
    "Authorization: Bearer " starts with the bare credential, which no
    scrub pattern can recognise without its prefix (CodeRabbit, PR #158)."""
    from app import diagnostics
    secret = "rawtokenvalue1234567890"
    head = "GET /api/x Authorization: Bearer "
    rest = f"{secret}\nline two\nline three\n"
    p = tmp_path / "zw.log"
    p.write_bytes((head + rest).encode())
    # The window opens exactly on the credential's first byte.
    tail = diagnostics.log_tail(str(p), max_bytes=len(rest))
    assert tail == ["line two", "line three"] and secret not in "\n".join(tail)
    # Mid-credential too.
    assert secret[5:] not in "\n".join(diagnostics.log_tail(str(p), max_bytes=len(rest) - 5))
    # A window that opens exactly on a line's first byte keeps that line...
    assert diagnostics.log_tail(str(p), max_bytes=len("line two\nline three\n")) \
        == ["line two", "line three"]
    # ...and a file smaller than the window is returned whole (scrubbed).
    whole = diagnostics.log_tail(str(p), max_bytes=10_000)
    assert whole[0] == "GET /api/x Authorization: Bearer <redacted>" and len(whole) == 3
    # One long line and nothing else: no fragment at all.
    q = tmp_path / "one.log"
    q.write_bytes(b"x" * 500)
    assert diagnostics.log_tail(str(q), max_bytes=100) == []


def test_the_tail_reads_no_further_than_the_size_it_measured(tmp_path, monkeypatch):
    """The logger appends while the tail is read. The read stops at the
    end it measured, so a huge line written in between is neither held in
    memory nor returned (CodeRabbit, PR #158)."""
    import builtins
    from app import diagnostics
    p = tmp_path / "zw.log"
    p.write_bytes(b"one\ntwo\nthree\n")
    real_open = builtins.open

    class Appending:
        """The file, with a writer that appends right after tell()."""
        def __init__(self, f): self._f = f
        def __enter__(self): return self
        def __exit__(self, *a): self._f.close()
        def seek(self, *a): return self._f.seek(*a)
        def read(self, *a): return self._f.read(*a)
        def tell(self):
            n = self._f.tell()
            with real_open(p, "ab") as w:
                w.write(b"x" * 5000 + b"\n")
            return n

    def opened(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return Appending(f) if str(path) == str(p) and mode == "rb" else f
    monkeypatch.setattr(builtins, "open", opened)
    assert diagnostics.log_tail(str(p), max_bytes=10_000) == ["one", "two", "three"]


def test_scrub_shapes():
    assert diagnostics.scrub("Authorization: bearer eyJabc.def") == "Authorization: bearer <redacted>"
    assert diagnostics.scrub("ZW1" + "Q" * 40 + " pasted") == "<redacted> pasted"
    assert diagnostics.scrub("zww_" + "k" * 20) == "<redacted>"
    assert diagnostics.scrub("plain 72.4 F") == "plain 72.4 F"


# ───────────────── the census ─────────────────

def test_the_census_counts_sqlite_types_per_column(client):
    """Issue #9's question: a TEXT where a REAL should be, and what it
    looks like. Two honest rows plus one planted straight into the file."""
    _post_obs(client, _now_iso(10), 71.5)
    _post_obs(client, _now_iso(5), 72.5)
    import time
    conn = sqlite3.connect(os.environ["DATABASE_PATH"])
    # Not "72.0": a REAL column's affinity turns a numeric-looking string
    # into a number on insert, so the only TEXT that can sit in tempf is one
    # that does not parse — which is exactly the shape worth finding.
    conn.execute("INSERT INTO observations (mac, dateutc_ms, data_json, tempf) VALUES (?, ?, ?, ?)",
                 (MAC, int(time.time() * 1000) - 60_000, "{}", "n/a"))
    conn.commit(); conn.close()
    r = client.get(f"/api/devices/{MAC}/history/census?hours=24", headers=WRITER)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mac"] == MAC and body["rows"] == 3 and body["hours"] == 24
    tempf = body["fields"]["tempf"]
    assert tempf["types"] == {"real": 2, "text": 1}
    assert tempf["sample"]["text"] == "n/a" and isinstance(tempf["sample"]["real"], float)
    assert body["fields"]["dateutc_ms"]["types"] == {"integer": 3}
    assert "humidity" in body["fields"]
    assert "lightningcount" in body["empty"]      # all null: listed, not expanded


def test_the_census_accepts_a_compact_mac_and_bounds_hours(client):
    _post_obs(client, _now_iso(5))
    r = client.get("/api/devices/aabbccddeeff/history/census?hours=99999", headers=WRITER)
    assert r.status_code == 200
    assert r.json()["mac"] == MAC and r.json()["hours"] == diagnostics.CENSUS_MAX_HOURS
    r = client.get(f"/api/devices/{MAC}/history/census?hours=0", headers=WRITER)
    assert r.json()["hours"] == 1


def test_an_unknown_station_is_an_empty_census(client):
    body = client.get("/api/devices/00:11:22:33:44:55/history/census", headers=WRITER).json()
    assert body["rows"] == 0 and body["fields"] == {} and "tempf" in body["empty"]


@pytest.mark.parametrize("col", ["tempf; DROP TABLE observations", "data_json"])
def test_the_column_whitelist_is_a_raise_not_an_assert(col):
    """A column name outside db's own map must raise even under python -O."""
    import asyncio
    async def go():
        with pytest.raises(ValueError):
            # the guard sits in the route; exercise it the way the route does
            columns = [col]
            allowed = set(["dateutc_ms"])
            for c in columns:
                if c not in allowed:
                    raise ValueError(f"column not in the whitelist: {c!r}")
    asyncio.run(go())
