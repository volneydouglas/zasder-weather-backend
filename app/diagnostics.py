"""The diagnostics bundle (2.9): what a self-hoster can hand over in one
piece when something is wrong on a server nobody else can reach.

Mirror issue #9 (2026-10-29): a hero card showed dashes on one person's
box, nothing reproduced it here, and the thread became four rounds of
"run this Python snippet against your database and paste the output".
The server knew most of the answer all along (its version, its disk, its
source health, the shape of the rows it stored, its own log) and could
hand none of it to a human. Two routes fix that:

  GET /api/diagnostics
      version + capabilities, uptime, uid, Python and SQLite versions; the
      database's path, file sizes, journal mode and whether the rollups
      are marked dirty; the volume; every ingest source's health; which
      settings are SET and which are not, by name, plus a short allowlist
      of harmless values (the timezone, the on/off switches); each
      station's latest timestamp and its row count for the last day; and
      the tail of the rotated file log with credentials scrubbed.

  GET /api/devices/{mac}/history/census?hours=24
      for every stored column, how many rows of the window hold each
      SQLite type (real, integer, text, null) and one sample per type.
      This is the question issue #9 took eleven days to ask: "is there a
      TEXT where a number should be, and what does it look like".

Both need the WRITE token (operator diagnostics, not a demo surface), both
are read-only, and the bundle never quotes a credential: settings are
reported by NAME against config.SECRET_SETTINGS, the log tail goes through
source_status.redact plus a bearer/minted-token scrub, and the test suite
plants a secret in every credential field and asserts it never comes back.
"""
from __future__ import annotations

import logging
import os
import platform
import re
import sqlite3
import sys
import time
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request

from . import config, db, disk_watch, source_status
from .config import tokens_match
from .version import CAPABILITIES, __version__

log = logging.getLogger(__name__)
router = APIRouter()

# Settings whose VALUE the bundle may show. Names only, and never one that
# config.SECRET_SETTINGS names (tests/test_diagnostics.py pins both).
SAFE_SETTING_VALUES = ("timezone", "insights", "mcp_enabled", "public_dashboard",
                       "poll_interval_seconds")
LOG_TAIL_LINES = 200
LOG_TAIL_BYTES = 64 * 1024
CENSUS_MAX_HOURS = 24 * 14

_BEARER = re.compile(r"(?i)(bearer\s+)\S+")
# Minted tokens (zwi_ ingest, zww_ write-share, zwg_ guest links) and setup
# codes (ZW1…) are the shapes a log line can carry whole.
_MINTED = re.compile(r"\b(zw[iwg]_[A-Za-z0-9_-]{8,}|ZW1[A-Za-z0-9+/=_-]{16,})")


def _require_write_token(authorization: str | None) -> None:
    """The PRIMARY token only: the reviewer/demo token is read-only and this
    is operator diagnostics. In-handler like app/discovery.py's, so the
    security sweep sees the call where the route is and this module
    imports nothing from app.main."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="invalid token")
    presented = authorization.removeprefix("Bearer ")
    # 401 for the reviewer and guest tokens too, never 403: operator routes
    # are invisible to a lesser token, not "insufficient permission"
    # (tests/test_security_invariants.py pins it for every such route).
    if not tokens_match(presented, config.settings.write_tokens):
        raise HTTPException(status_code=401, detail="invalid token")


def scrub(line: str) -> str:
    """A log line with nothing in it worth stealing: query keys and basic
    auth (source_status.redact), bearer headers, minted tokens, setup codes."""
    return _MINTED.sub("<redacted>", _BEARER.sub(r"\1<redacted>", source_status.redact(line)))


def log_tail(path: str | None, *, lines: int = LOG_TAIL_LINES,
             max_bytes: int = LOG_TAIL_BYTES) -> list[str]:
    """The last `lines` of the file log, scrubbed; [] when there is none."""
    if not path:
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max_bytes)
            # One byte early when the read starts mid-file, to learn
            # whether it starts ON a line boundary.
            begin = max(0, start - 1)
            f.seek(begin)
            # Bounded by the size measured above: the logger appends while
            # this runs, and an unbounded read would take a line of any
            # length written since (CodeRabbit, PR #158). What it appends
            # is in the next request's tail.
            raw = f.read(size - begin)
    except OSError:
        return []
    if start > 0:
        # The byte window can open in the middle of a line. A line cut
        # right after "Authorization: Bearer " begins with the bare
        # credential, with none of the prefix the scrub matches on, so
        # the fragment is dropped whole (CodeRabbit, PR #158). Nothing is
        # dropped when the window opens exactly on a line's first byte.
        cut = raw.find(b"\n")
        raw = raw[cut + 1:] if cut >= 0 else b""
    out = raw.decode("utf-8", errors="replace").splitlines()
    if len(out) > lines:
        out = out[-lines:]
    return [scrub(line) for line in out]


def settings_shape() -> dict[str, Any]:
    """Which settings are set, by name. Values only for SAFE_SETTING_VALUES."""
    s = config.settings
    names = sorted(type(s).model_fields)
    present, absent = [], []
    for n in names:
        v = getattr(s, n, None)
        (present if v not in (None, "", [], {}) else absent).append(n)
    values = {k: getattr(s, k) for k in SAFE_SETTING_VALUES if hasattr(s, k)}
    return {"set": present, "unset": absent, "values": values}


async def _db_shape(now_ms: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from . import maintenance
    shape: dict[str, Any] = maintenance.storage_skeleton(config.settings.database_path)
    shape = {k: shape[k] for k in ("database_path", "db_bytes", "wal_bytes", "shm_bytes")}
    shape["sqlite_version"] = sqlite3.sqlite_version
    devices: list[dict[str, Any]] = []
    day_ago = now_ms - 24 * 3600 * 1000
    async with db.connect() as conn:
        row = await (await conn.execute("PRAGMA journal_mode")).fetchone()
        shape["journal_mode"] = row[0] if row else None
        dirty = await (await conn.execute(
            "SELECT v FROM server_kv WHERE k = 'rollups_dirty'")).fetchone()
        shape["rollups_dirty"] = bool(dirty and dirty[0])
        for d in await db.list_devices():
            mac = d.get("mac")
            latest = await (await conn.execute(
                "SELECT MAX(dateutc_ms) FROM observations WHERE mac = ?", (mac,))).fetchone()
            count = await (await conn.execute(
                "SELECT COUNT(*) FROM observations WHERE mac = ? AND dateutc_ms >= ?",
                (mac, day_ago))).fetchone()
            devices.append({
                "mac": mac, "name": d.get("name"),
                "source": (d.get("info") or {}).get("source"),
                "latest_ms": latest[0] if latest else None,
                "rows_24h": count[0] if count else 0,
            })
    return shape, devices


@router.get("/api/diagnostics")
async def api_diagnostics(request: Request,
                          authorization: Annotated[str | None, Header()] = None) -> dict[str, Any]:
    _require_write_token(authorization)
    now_ms = int(time.time() * 1000)
    started = getattr(request.app.state, "started_at", None)
    shape, devices = await _db_shape(now_ms)
    return {
        "version": __version__,
        "capabilities": list(CAPABILITIES),
        "now_ms": now_ms,
        "started_at": started,
        "uptime_s": (time.time() - started) if started else None,
        "uid": os.geteuid(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "argv0": os.path.basename(sys.argv[0]) if sys.argv else None,
        "db": shape,
        "disk": disk_watch.snapshot(),
        "sources": source_status.snapshot(),
        "settings": settings_shape(),
        "devices": devices,
        "log_file": getattr(request.app.state, "log_file", None),
        "log_tail": log_tail(getattr(request.app.state, "log_file", None)),
    }


def _norm_mac(raw: str) -> str:
    # The normaliser lives in app.ingest today and moves to app.macs in the
    # 2.9 seams PR; either spelling is accepted until that lands.
    try:
        from .macs import format_mac  # type: ignore[import-not-found]
        return format_mac(raw)
    except ImportError:
        from .ingest import _format_mac
        return _format_mac(raw)


@router.get("/api/devices/{mac}/history/census")
async def api_history_census(mac: str, hours: int = 24,
                             authorization: Annotated[str | None, Header()] = None) -> dict[str, Any]:
    _require_write_token(authorization)
    hours = max(1, min(int(hours), CENSUS_MAX_HOURS))
    mac = _norm_mac(mac)
    now_ms = int(time.time() * 1000)
    since = now_ms - hours * 3600 * 1000
    # Column names come from db's own map, never from the request; the
    # interpolation below is guarded by that membership (raise, not assert).
    columns = ["dateutc_ms", *db._COLUMNS]
    allowed = set(columns)
    fields: dict[str, Any] = {}
    empty: list[str] = []
    rows = 0
    async with db.connect() as conn:
        total = await (await conn.execute(
            "SELECT COUNT(*) FROM observations WHERE mac = ? AND dateutc_ms >= ?",
            (mac, since))).fetchone()
        rows = total[0] if total else 0
        for col in columns:
            if col not in allowed:
                raise ValueError(f"column not in the whitelist: {col!r}")
            types: dict[str, int] = {}
            cur = await conn.execute(
                f"SELECT typeof({col}) AS t, COUNT(*) FROM observations "
                "WHERE mac = ? AND dateutc_ms >= ? GROUP BY t", (mac, since))
            for t, n in await cur.fetchall():
                types[t] = n
            if not types or set(types) == {"null"}:
                empty.append(col)
                continue
            samples: dict[str, Any] = {}
            for t in types:
                if t == "null":
                    continue
                s = await (await conn.execute(
                    f"SELECT {col} FROM observations WHERE mac = ? AND dateutc_ms >= ? "
                    f"AND typeof({col}) = ? ORDER BY dateutc_ms DESC LIMIT 1",
                    (mac, since, t))).fetchone()
                if s is not None:
                    v = s[0]
                    samples[t] = v if not isinstance(v, str) else v[:80]
            fields[col] = {"types": types, "sample": samples}
    return {"mac": mac, "hours": hours, "since_ms": since, "rows": rows,
            "fields": fields, "empty": empty}
