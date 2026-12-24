"""The bearer-token dependencies every /api/* route declares (2.9).

Three tiers, each a FastAPI dependency a route names in its decorator:
`require_token` (READ: the API token, the reviewer token, an env guest or
an app-minted share token), `require_write_token` (MUTATING: the API
token only) and `require_shared_write` (STATION OPS: the API token or a
zww_ write-share token, audited). `tests/test_security_invariants.py`
reads the decorators by name and pins which routes carry which, so the
three names are part of the contract; `_is_limited_read` is the handler-
side question "is this a read-only token that is not the operator's".

They lived in main.py until 2.9, where mcp.py reached them through a
function-body `from . import main` — the hub of a nine-module import
ring (2.9 architecture review, backend A4). A leaf now: it imports db and
config and nothing that imports it back, and reads `config.settings` at
call time so the per-test reload of app.config reaches it.
"""
from __future__ import annotations

import logging
import time
from typing import Annotated

from fastapi import Header, HTTPException, Request

from . import config, db
from .config import tokens_match

log = logging.getLogger("api")


def _extract_bearer(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="invalid token")
    return authorization.removeprefix("Bearer ")


# Throttled 401 logging: one line per source IP per minute, so failed bearer
# auth is at least VISIBLE (probes used to be completely silent) without a
# flood turning the log itself into the problem. Process-global like the other
# caches; plain dict is fine (mutated only on the event loop thread).
_AUTH_FAIL_LOG_TS: dict[str, float] = {}
_AUTH_FAIL_LOG_INTERVAL_S = 60.0
_AUTH_FAIL_LOG_MAX_IPS = 1024


def _log_auth_failure(request: Request | None) -> None:
    host = (request.client.host if request and request.client else "?")[:64]
    now = time.monotonic()
    last = _AUTH_FAIL_LOG_TS.get(host)
    if last is not None and now - last < _AUTH_FAIL_LOG_INTERVAL_S:
        return
    if len(_AUTH_FAIL_LOG_TS) >= _AUTH_FAIL_LOG_MAX_IPS:
        _AUTH_FAIL_LOG_TS.clear()      # cheap bound; worst case one extra line per IP
    _AUTH_FAIL_LOG_TS[host] = now
    log.warning("rejected bearer auth from %s (throttled: 1 line/min/IP)", host)


def require_token(request: Request,
                  authorization: Annotated[str | None, Header()] = None) -> None:
    """READ-allowing dep: accepts api_token, reviewer_api_token, an env
    guest token, or an app-minted share token (db.guest_token_cache). Use
    on GETs."""
    settings = config.settings
    try:
        presented = _extract_bearer(authorization)
        ok = tokens_match(presented,
                          settings.valid_api_tokens | db.guest_token_cache())
    except HTTPException:
        _log_auth_failure(request)
        raise
    if not ok:
        _log_auth_failure(request)
        raise HTTPException(status_code=401, detail="invalid token")
    # Last-used for the share screen. Second digest pass over the guest set
    # only (tokens_match doesn't say WHICH member matched); memory-only —
    # this dep is sync on the hot path, persistence happens on list.
    if tokens_match(presented, db.guest_token_cache()):
        db.touch_guest_token(presented)


def require_write_token(request: Request,
                        authorization: Annotated[str | None, Header()] = None) -> None:
    """MUTATING dep: only api_token. The reviewer/demo token is read-only,
    so it can't alter user state if the reviewer hits a write route. Use on
    every POST/PUT/PATCH/DELETE under /api/*."""
    settings = config.settings
    try:
        ok = tokens_match(_extract_bearer(authorization), settings.write_tokens)
    except HTTPException:
        _log_auth_failure(request)
        raise
    if not ok:
        # Distinguish "wrong token" from "valid but read-only". The reviewer
        # token IS valid — telling its holder "invalid token" is factually
        # wrong, reads like broken demo credentials during App Review, and
        # gives a real read-only user no clue that a fuller token exists.
        # 403 (authenticated, not permitted) vs 401 (not authenticated).
        token = _extract_bearer(authorization)
        if tokens_match(token,
                        settings.valid_api_tokens | db.guest_token_cache()):
            raise HTTPException(
                status_code=403,
                detail="this access token is read-only — backups, restores and "
                       "other changes need the server's full-access API token")
        _log_auth_failure(request)
        raise HTTPException(status_code=401, detail="invalid token")


def require_shared_write(request: Request,
                         authorization: Annotated[str | None, Header()] = None) -> None:
    """STATION-OPS dep (1.9 write-share tier): the owner's api_token OR an
    app-minted WRITE share token (zww_, guest_tokens.can_write=1).

    Scope discipline: routes opt IN to this dependency one by one, and the
    security invariants pin the exact set — station operations only
    (rename/relocate a device, per-device alert toggles, threshold rules,
    push registration for the holder's own phone, a storm-watch start).
    Everything administrative — token minting, credentials, backups,
    restores, updates, retention, webhooks, integrations, device deletion
    — stays on require_write_token (owner only). A new mutating route
    defaults to OWNER; widening it to this tier is a deliberate, reviewed
    edit, never an accident. One route splits FIELDS by tier:
    /wu-station admits shared writers for the station-ID mapping but
    refuses its credential fields in-handler (R12 W1).

    Every write-share authentication is ATTRIBUTED: the token's last-used
    stamp advances and a write_audit row (label + token tail + method +
    path) is queued — the per-device attribution the tier requires."""
    settings = config.settings
    try:
        presented = _extract_bearer(authorization)
    except HTTPException:
        _log_auth_failure(request)
        raise
    if tokens_match(presented, settings.write_tokens):
        return                                   # the owner; not audited
    if tokens_match(presented, db.write_guest_token_cache()):
        db.touch_guest_token(presented)
        db.record_write_audit(presented, request.method,
                              request.url.path)
        return
    if tokens_match(presented,
                    settings.valid_api_tokens | db.guest_token_cache()):
        raise HTTPException(
            status_code=403,
            detail="this access token is read-only — ask the station's "
                   "owner for a link that can make changes")
    _log_auth_failure(request)
    raise HTTPException(status_code=401, detail="invalid token")


def _is_reviewer(authorization: str | None) -> bool:
    """True when the presented bearer is the read-only reviewer/demo token."""
    return tokens_match(_extract_bearer(authorization),
                        config.settings.reviewer_api_token)


def _is_limited_read(authorization: str | None) -> bool:
    """True for any read-only token that is NOT the operator's own.

    Covers the reviewer/demo token and every guest share token. Both can read
    /api/* but neither should see the operator's infrastructure: the alerts
    response carries SMTP host, username and sender, which is the maintainer's
    mail setup. Sharing a station with family must not also share that.

    Guest tokens were admitted to the read surface without being added here,
    so this generalises the reviewer check rather than adding a second one.
    App-minted share tokens (db.guest_token_cache) are the same read-only
    contract as the env guests and MUST be limited identically — they were
    admitted to require_token's union without being added here, which handed
    every share-link recipient the operator view: SMTP identity from
    /api/alerts and the un-stripped home coordinates from /api/devices
    (found by the 2026-08-20 review, same day the minting shipped).
    """
    if _is_reviewer(authorization):
        return True
    presented = _extract_bearer(authorization)
    return tokens_match(presented,
                        config.settings.guest_tokens | db.guest_token_cache())


def _reset_for_tests() -> None:
    """Tests: forget the 401 log throttle (tests/conftest.py calls every
    imported module's; tests/test_state_sweep.py proves it names each)."""
    _AUTH_FAIL_LOG_TS.clear()
