"""Who this server is (2.9).

The stable server id (a UUID minted on first boot and kept in server_kv
beside the data it identifies: the station map's publisher key, the
push sender stamp), where it runs, and what it is called. They lived in
main.py until 2.9; map_beacon.py reached `ensure_server_id` through a
function-body `from .main import ...` and apns.py kept its own copy of
the kv key so it would not have to (2.9 architecture review, backend
A4). A leaf: imports db and config only, reads `config.settings` at
call time.
"""
from __future__ import annotations

import os
import uuid
from typing import Any

from . import config, db

SERVER_ID_KEY = "server_id"


async def ensure_server_id() -> str:
    """The server's stable identity: a UUID minted on first boot and kept in
    the database beside the data it identifies. Idempotent."""
    existing = await db.get_kv(SERVER_ID_KEY)
    if existing and len(existing) >= 8:
        return existing
    new = str(uuid.uuid4())
    await db.set_kv(SERVER_ID_KEY, new)
    # A concurrent first caller may have won; the stored value is the truth.
    return (await db.get_kv(SERVER_ID_KEY)) or new


def hosting_info() -> dict[str, Any]:
    """Where this server runs, from the platform's own environment. Fly
    injects FLY_APP_NAME and FLY_REGION into every machine; anything else
    is reported as 'other' rather than guessed at."""
    app_name = os.environ.get("FLY_APP_NAME")
    if app_name:
        return {"platform": "fly", "region": os.environ.get("FLY_REGION"),
                "app": app_name}
    return {"platform": "other", "region": None, "app": None}


SERVER_NAME_MAX = 60


def has_ctl(s: str) -> bool:
    """True if the string contains an ASCII control character (incl. \\n)."""
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def clean_server_name(raw: str | None) -> str | None:
    """One line, trimmed, bounded; None when empty or unprintable."""
    if raw is None:
        return None
    name = " ".join(str(raw).split())
    if not name or has_ctl(name):
        return None
    return name[:SERVER_NAME_MAX]


async def effective_server_name() -> dict[str, Any]:
    """{'name': str|None, 'source': 'app'|'env'|'location'|'none'}: the
    app-set name, else SERVER_NAME in the env, else the public dashboard's
    location, else nothing."""
    stored = clean_server_name(await db.get_kv("server_name"))
    if stored:
        return {"name": stored, "source": "app"}
    env = clean_server_name(config.settings.server_name)
    if env:
        return {"name": env, "source": "env"}
    loc = clean_server_name(config.settings.public_dashboard_location)
    if loc:
        return {"name": loc, "source": "location"}
    return {"name": None, "source": "none"}
