"""APNs push — token-based (.p8 / ES256) auth.

Sends alert pushes to registered iOS devices using a JWT signed with the APNs
Auth Key, over HTTP/2 to Apple. Best-effort: disabled unless apns_configured;
failures are logged and dead tokens (410 / BadDeviceToken) are pruned. Wired
into the alert monitor alongside email so a device-down alert can also push.

The .p8 is an EC P-256 private key; PyJWT[crypto] signs the provider JWT.
"""
import json
import logging
import re
import time

import httpx
import jwt

from . import db
from .config import settings
from .server_identity import SERVER_ID_KEY

log = logging.getLogger("apns")

_HOSTS = {
    "sandbox": "https://api.sandbox.push.apple.com",
    "production": "https://api.push.apple.com",
}

# APNs accepts a provider JWT for up to 1h; refresh well before that.
_jwt_cache: tuple[str, float] | None = None
_JWT_TTL = 50 * 60


# 2.8.1: what an APNs device token looks like, by the hosted relay's own
# rule (hex, 32 to 200 characters; Apple's are 64 today). An FCM
# registration token is ~140+ characters of base64-ish text with a ':'.
# An Android build from mid-October 2026 registered its FCM token without
# a platform, the column default filed it as 'ios', and the relay then
# refused EVERY batch that carried it (422 "device tokens must be hex"),
# so no iPhone on that server got a push (Mesa Arts and Atlas, found at
# the 2.8.0 release).
_HEX = frozenset("0123456789abcdefABCDEF")
RELAY_BATCH_MAX = 50          # RelayPush.tokens max_length


def is_apns_token(token: str | None) -> bool:
    return (isinstance(token, str) and 32 <= len(token) <= 200
            and all(c in _HEX for c in token))


def looks_like_fcm(token: str | None) -> bool:
    """An FCM registration token: long, not hex, with the ':' that splits
    its instance id from the rest. Shape only; FCM is the judge."""
    return (isinstance(token, str) and len(token) >= 100 and ":" in token
            and not is_apns_token(token))


def make_jwt(team_id: str, key_id: str, key_p8: str, now: float | None = None) -> str:
    """ES256 provider JWT for APNs. Pure — unit-tested with an ephemeral key."""
    # `now is None`, not `now or ...`: now=0 is a legitimate pinned iat (epoch)
    # and the falsy-default form silently substituted wall-clock time for it.
    return jwt.encode(
        {"iss": team_id, "iat": int(time.time() if now is None else now)},
        key_p8, algorithm="ES256", headers={"kid": key_id},
    )


def _provider_jwt() -> str:
    global _jwt_cache
    now = time.time()
    if _jwt_cache and now - _jwt_cache[1] < _JWT_TTL:
        return _jwt_cache[0]
    tok = make_jwt(settings.apns_team_id, settings.apns_key_id, settings.apns_key_p8, now)
    _jwt_cache = (tok, now)
    return tok


# The interruption levels this backend will ever stamp on a push (1.9).
# "time-sensitive" needs the app's Time Sensitive entitlement and breaks
# through Focus modes; "active" is the platform default. "critical" is
# deliberately absent — that's an Apple-granted entitlement we don't hold.
INTERRUPTION_LEVELS = ("active", "time-sensitive")


# Where a push may send the app when the user taps it (2.1). A ROUTE, not
# a payload: the value lands in userInfo["route"] and the app matches it
# against routes it already knows, so a push can never talk the app into
# an arbitrary URL. Shape is "<verb>" or "<verb>/<id>"; anything else is
# dropped rather than forwarded.
_ROUTE_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}(/[A-Za-z0-9_.-]{1,64})?$")


def valid_route(route: str | None) -> str | None:
    """The route to stamp, or None. Deliberately total: every caller can
    hand this whatever it has, and a malformed value degrades to a push
    that opens the app normally."""
    if not route or not isinstance(route, str):
        return None
    return route if _ROUTE_RE.match(route) else None


# Which server a push came from (2.3, Sites). The app can hold several
# owned servers, each pushing through its own relay key to the same
# phone; without a sender stamp a tapped report opened in whichever site
# was in view. The value is `server_identity.ensure_server_id()`'s UUID,
# read from the same kv row. Shape-checked like `route`: one token of safe
# characters, never interpolated into aps.
_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{8,64}$")


def valid_server_id(server_id: str | None) -> str | None:
    """The server id to stamp, or None. Total, like valid_route: an odd
    value degrades to a push that opens the app on the default site."""
    if not server_id or not isinstance(server_id, str):
        return None
    return server_id if _SERVER_ID_RE.match(server_id) else None


async def current_server_id() -> str | None:
    """This server's identity as minted at boot, or None before the first
    boot minted one (or when the database cannot answer): a push must
    never fail for want of a stamp."""
    try:
        return valid_server_id(await db.get_kv(SERVER_ID_KEY))
    except Exception:
        log.warning("server_id lookup failed; pushing without a sender stamp",
                    exc_info=True)
        return None


# The two tones the app ships (2.4, item 1). An APNs payload can name
# "default" or a file INSIDE the app; iOS will not lend an app one of its
# own UISounds, so these are ours, generated by bin/make-alert-sounds.py.
# Keyed by the delivery tier alerts.py already sorts everything into, so
# a tornado warning and an urgent rule alert sound alike because they ARE
# alike, and a watch is audibly quieter than both.
#
# A phone whose app predates the files gets the default tone rather than
# silence (the documented fallback is for a sound OVER 30 seconds; the
# missing-file case is not written down, so this is the one line here
# that wants a look on a real device before the release).
SOUND_FOR_TIER = {
    "warning": "zw-warning.caf",
    "major": "zw-watch.caf",
    "watch": "zw-watch.caf",
}


def sound_for(tier: str | None) -> str:
    """The sound filename for a delivery tier, or "default"."""
    return SOUND_FOR_TIER.get(tier or "", "default")


def build_payload(title: str, body: str,
                  interruption_level: str | None = None,
                  route: str | None = None,
                  server_id: str | None = None,
                  sound: str | None = None) -> dict:
    """Standard alert aps payload. `interruption_level` is only stamped
    when it's a non-default level we know — an unknown string must not
    reach Apple, and omitting the key IS "active".

    `route` (2.1) rides ALONGSIDE aps, which is where APNs puts custom
    keys and where iOS hands them back as userInfo. Validated, never
    interpolated into aps itself. `server_id` (2.3) rides the same way,
    with or without a route: a plain alert still says which site sent it."""
    aps: dict = {"alert": {"title": title, "body": body},
                 "sound": sound or "default"}
    if interruption_level in INTERRUPTION_LEVELS and \
            interruption_level != "active":
        aps["interruption-level"] = interruption_level
    out: dict = {"aps": aps}
    r = valid_route(route)
    if r:
        out["route"] = r
    sid = valid_server_id(server_id)
    if sid:
        out["server_id"] = sid
    return out


def build_live_activity_start(attributes_type: str, attributes: dict,
                              content_state: dict, title: str, body: str,
                              now_s: int, stale_s: int, dismiss_s: int) -> dict:
    """ActivityKit push-to-start payload (1.7, nowcast phase 2). Start-only
    by design: the Activity's countdown renders client-side from the epoch
    in content-state (Text(timerInterval:)), and stale/dismissal dates make
    it expire on its own — so one push runs the whole lifecycle with no
    per-activity update-token round trip."""
    return {"aps": {
        "timestamp": now_s,
        "event": "start",
        "content-state": content_state,
        "attributes-type": attributes_type,
        "attributes": attributes,
        "alert": {"title": title, "body": body},
        "stale-date": stale_s,
        "dismissal-date": dismiss_s,
    }}


def build_live_activity_update(content_state: dict, now_s: int,
                                event: str = "update",
                                stale_s: int | None = None,
                                dismiss_s: int | None = None,
                                alert: tuple[str, str] | None = None) -> dict:
    """ActivityKit update/end payload (1.8, Storm Watch / Heat Day). Unlike
    the one-shot start above, these Activities track live station numbers,
    so the server pushes fresh content-state to each activity's own update
    token. `alert` (title, body) makes an update audible — used only for
    the final "storm ended" beat; routine number refreshes stay silent."""
    aps: dict = {"timestamp": now_s, "event": event,
                 "content-state": content_state}
    if stale_s is not None:
        aps["stale-date"] = stale_s
    if dismiss_s is not None:
        aps["dismissal-date"] = dismiss_s
    if alert is not None:
        aps["alert"] = {"title": alert[0], "body": alert[1]}
    return {"aps": aps}


def _resolve_env(t: dict) -> tuple[str | None, bool]:
    """(env, came_from_the_token) for one token row.

    env is None when neither the token nor APNS_ENV names a host we know —
    the caller must then refuse to send rather than default to a host."""
    stored = (t.get("env") or "").strip()
    if stored in _HOSTS:
        return stored, True
    configured = (settings.apns_env or "").strip()
    if configured in _HOSTS:
        return configured, False
    return None, False


async def _push_tokens(tokens: list[dict], title: str, body: str,
                       payload: dict | None = None,
                       push_type: str = "alert") -> dict:
    """Sign with the local APNs key and POST to Apple for each token. `tokens`
    is a list of {token, env?} dicts. Returns {sent, dead, failed} where `dead`
    lists tokens Apple says are gone (caller prunes). Does NOT touch the DB —
    shared by send_to_all (own-key path) and the hosted relay.

    `payload`/`push_type` override the standard alert shape — the Live
    Activity path sends a prebuilt ActivityKit payload with push-type
    `liveactivity`, whose topic carries Apple's mandatory suffix."""
    payload = payload if payload is not None else build_payload(title, body)
    topic = settings.apns_topic
    if push_type == "liveactivity":
        topic = f"{topic}.push-type.liveactivity"
    elif push_type == "widgets":
        # iOS 26 push-updated widgets: same mandatory-suffix rule.
        topic = f"{topic}.push-type.widgets"
    headers = {
        "authorization": f"bearer {_provider_jwt()}",
        "apns-topic": topic,
        "apns-push-type": push_type,
        "apns-priority": "10",
    }
    sent = failed = 0
    dead: list[str] = []
    async with httpx.AsyncClient(http2=True, timeout=15.0) as client:
        for t in tokens:
            tok = t["token"]
            env, env_from_token = _resolve_env(t)
            if env is None:
                # Fail loudly instead of guessing a host. Guessing used to mean
                # sandbox, and a production token POSTed to the sandbox host
                # comes back 400 BadDeviceToken — which this function reads as
                # "dead" and send_to_all then DELETES. One misspelled APNS_ENV
                # silently wiped every registered token.
                failed += 1
                log.error("APNS_ENV is %r — expected 'sandbox' or 'production'; "
                          "refusing to guess a host for %s…",
                          settings.apns_env, tok[:8])
                continue
            host = _HOSTS[env]
            try:
                r = await client.post(f"{host}/3/device/{tok}", headers=headers, json=payload)
            except Exception as e:
                failed += 1
                log.warning("apns post failed for %s…: %s", tok[:8], e)
                continue
            if r.status_code == 200:
                sent += 1
                continue
            reason = ""
            try:
                reason = r.json().get("reason", "")
            except Exception:
                pass
            if reason == "BadDeviceToken" and not env_from_token:
                # BadDeviceToken also means "right token, wrong environment".
                # We only sent to `env` because the token didn't record its
                # own, so we can't tell the two apart — and pruning on a guess
                # is unrecoverable, while a failed send is retried next tick.
                failed += 1
                log.warning("apns BadDeviceToken for %s… on the %s host; the "
                            "token has no stored env, so it is NOT being "
                            "pruned — check APNS_ENV", tok[:8], env)
            elif r.status_code == 410 or reason in (
                    "BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"):
                dead.append(tok)
                log.info("dead token %s… (%s %s)", tok[:8], r.status_code, reason)
            else:
                failed += 1
                log.warning("apns %s for %s…: %s", r.status_code, tok[:8], reason or r.text[:120])
    return {"sent": sent, "dead": dead, "failed": failed}


async def _push_via_relay(tokens: list[str], title: str, body: str,
                          url: str, token: str,
                          la_payload: dict | None = None,
                          push_type: str = "liveactivity",
                          interruption_level: str | None = None,
                          route: str | None = None,
                          server_id: str | None = None,
                          tier: str | None = None) -> dict:
    """Send through a shared relay instead of signing locally. For self-hosters
    who don't run their own APNs key: the relay holds the key, fans out to
    Apple, and returns dead tokens for us to prune. POSTs only {tokens, title,
    body, env} (+ the optional constrained interruption_level, 1.9) — the
    relay enforces that shape."""
    # 2.8.1: one token the relay cannot take sank the whole batch (its
    # schema answers 422 for every token), so drop them here, count them
    # failed, and never prune them: they are another platform's tokens,
    # not dead ones. send_to_all reroutes FCM-shaped rows before this.
    bad = [t for t in tokens if not is_apns_token(t)]
    if bad:
        log.warning("relay push: skipping %d token(s) that are not APNs "
                    "device tokens", len(bad))
        tokens = [t for t in tokens if is_apns_token(t)]
        if not tokens:
            return {"sent": 0, "dead": [], "failed": len(bad)}
    if len(tokens) > RELAY_BATCH_MAX:
        # The relay takes at most 50 tokens per request (and refused a
        # bigger batch outright); send in slices and add the answers up.
        total = {"sent": 0, "dead": [], "failed": len(bad)}
        for i in range(0, len(tokens), RELAY_BATCH_MAX):
            part = await _push_via_relay(
                tokens[i:i + RELAY_BATCH_MAX], title, body, url, token,
                la_payload=la_payload, push_type=push_type,
                interruption_level=interruption_level, route=route,
                server_id=server_id, tier=tier)
            total["sent"] += part.get("sent", 0)
            total["dead"] += part.get("dead", [])
            total["failed"] += part.get("failed", 0)
        return total
    res = await _relay_post(tokens, title, body, url, token,
                            la_payload=la_payload, push_type=push_type,
                            interruption_level=interruption_level,
                            route=route, server_id=server_id, tier=tier)
    if bad:
        res["failed"] = res.get("failed", 0) + len(bad)
    return res


def _rejects_tokens(r: httpx.Response) -> bool:
    """A 422 that names the tokens, not an unknown field: retrying without
    the extras cannot help, so do not spend a second call on it."""
    try:
        detail = r.json().get("detail")
    except Exception:
        return False
    if not isinstance(detail, list):
        return False
    return any(isinstance(d, dict) and "tokens" in (d.get("loc") or [])
               for d in detail)


async def _relay_post(tokens: list[str], title: str, body: str,
                      url: str, token: str,
                      la_payload: dict | None = None,
                      push_type: str = "liveactivity",
                      interruption_level: str | None = None,
                      route: str | None = None,
                      server_id: str | None = None,
                      tier: str | None = None) -> dict:
    env = (settings.apns_env or "").strip()
    if env not in _HOSTS:
        # Same refuse-to-guess semantics as _resolve_env on the own-key path:
        # a misspelled APNS_ENV used to silently coerce to "production", the
        # relay then stamped every token with the wrong environment, Apple
        # answered BadDeviceToken, and send_to_all pruned them all.
        log.error("APNS_ENV is %r — expected 'sandbox' or 'production'; "
                  "refusing to relay-push %d token(s)",
                  settings.apns_env, len(tokens))
        return {"sent": 0, "dead": [], "failed": len(tokens)}
    payload = {"tokens": tokens, "title": title, "body": body, "env": env}
    if (interruption_level in INTERRUPTION_LEVELS
            and interruption_level != "active"):
        # Only when non-default: a pre-1.9 relay (extra=forbid) rejects
        # unknown fields, so plain pushes must stay byte-identical.
        payload["interruption_level"] = interruption_level
    if la_payload is not None:
        # Live Activity through the relay: the raw ActivityKit payload rides
        # alongside; a pre-1.7 relay rejects unknown fields loudly rather
        # than delivering it as a mangled alert (Pydantic extra=forbid), so
        # the caller sees failed, not silent wrong-shape pushes.
        payload["push_type"] = push_type
        payload["payload"] = la_payload
    stamped_route = valid_route(route)
    if stamped_route and la_payload is None:
        # Alert pushes only. Same shape rule as interruption_level: the
        # relay does not forward it, it BUILDS the payload from it, so the
        # payload lock stands. Omitted when there is no route so a pre-2.1
        # relay (extra=forbid) still sees a byte-identical body.
        payload["route"] = stamped_route
    if tier in SOUND_FOR_TIER and la_payload is None:
        # 2.4 item 1: the TIER, not a filename. Omitted when it names no
        # tone so a relay older than this field sees the body it knows,
        # and the retry below drops it if one does not.
        payload["sound_tier"] = tier
    stamped_sid = valid_server_id(server_id)
    if stamped_sid and la_payload is None:
        # 2.3: the sender, same rules as `route`. The relay builds the
        # payload from it; omitted when unknown so a pre-2.3 relay sees
        # the body it knows.
        payload["server_id"] = stamped_sid
    headers = {"authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(url, headers=headers, json=payload)
            # A relay older than the field we just used answers 422
            # (extra=forbid). Degrade rather than lose the push: an urgent
            # alert that arrives quietly, or a report push that opens the
            # app instead of the report, beats one that never arrives.
            # All extras go in one retry — a 1.8 relay rejects the lot.
            extras = [k for k in ("interruption_level", "route", "server_id",
                                  "sound_tier")
                      if k in payload]
            if r.status_code == 422 and extras and not _rejects_tokens(r):
                log.warning("relay rejected %s (older relay?) — retrying as "
                            "a standard push", " and ".join(extras))
                for k in extras:
                    payload.pop(k)
                r = await client.post(url, headers=headers, json=payload)
    except Exception as e:
        log.warning("relay push failed: %s", e)
        return {"sent": 0, "dead": [], "failed": len(tokens)}
    if r.status_code != 200:
        log.warning("relay push %s: %s", r.status_code, r.text[:200])
        return {"sent": 0, "dead": [], "failed": len(tokens)}
    try:
        data = r.json()
    except ValueError:
        # A 200 with a non-JSON body (middlebox, captive portal, a broken
        # relay) is a protocol error, not a batch of dead tokens.
        log.warning("relay push returned 200 with a non-JSON body")
        return {"sent": 0, "dead": [], "failed": len(tokens)}
    return {"sent": data.get("sent", 0), "dead": data.get("dead", []),
            "failed": data.get("failed", 0)}


async def effective_relay() -> tuple[str | None, str | None]:
    """Resolve the relay (url, token) DB-over-env — the app-managed config wins
    over env defaults, mirroring how SMTP is resolved for email alerts."""
    cfg = await db.get_push_relay() or {}
    url = cfg.get("url") or settings.apns_relay_url
    token = cfg.get("token") or settings.apns_relay_token
    return url, token


async def send_live_activity_start(payload: dict, title: str, body: str,
                                   activity: str = "rain") -> dict:
    """Fan a prebuilt ActivityKit start payload out to every push-to-start
    token. Start tokens are APP-WIDE (one per device; iOS hands every
    attributes type the same token — proven live 2026-08-27), so the
    lookup ignores `activity`; the payload's attributes-type is what
    picks WHICH Activity starts. Own APNs key preferred, hosted relay
    otherwise; prunes dead tokens like send_to_all."""
    rows = await db.list_live_activity_tokens("start", activity=activity)
    if not rows:
        return {"sent": 0, "dead": [], "failed": 0}
    if settings.apns_configured:
        res = await _push_tokens(rows, title, body,
                                 payload=payload, push_type="liveactivity")
    else:
        url, relay_token = await effective_relay()
        if not (url and relay_token):
            # No channel is a NO-OP, not a failure (R16): send_to_all
            # already reads this state as "nothing to deliver to", and a
            # failed:N here made the morning-report retry loop re-run the
            # whole digest every tick until midnight on servers whose
            # push channel lapsed but whose tokens remained.
            log.info("live activity send skipped: tokens registered but "
                     "no push channel configured")
            return {"sent": 0, "dead": [], "failed": 0}
        res = await _push_via_relay([r["token"] for r in rows], title, body,
                                    url, relay_token, la_payload=payload)
    # Prune failures must not clobber a successful send (R16): APNs has
    # already accepted the deliveries, and an exception here would read
    # as sent_any=False upstream — next tick re-sends and STACKS cards,
    # the exact hole the per-half retry stamps exist to close.
    try:
        for tok in res.get("dead", []):
            await db.remove_live_activity_token(tok)
    except Exception:
        log.exception("dead live-activity token prune failed (send stands)")
    return res


# Routine card updates whose numbers have not moved are not re-sent (2.6.1,
# Doren 10-11: a 13-hour storm re-sent the same card every 3 minutes, and
# through the hosted relay those pushes spent the allowance his alerts
# needed). Per activity, the LAST update delivered: its content-state, the
# set of tokens it went to, and the stale-date it promised. A new update is
# skipped only when it repeats that state, to the same tokens, every one of
# which took it, while the promise still has REFRESH_BEFORE_STALE_S to run.
# Anything else goes: a change (A to B and back to A included), a token that
# failed or joined since, or a card nearing stale.
_LA_LAST_SENT: dict[str, tuple[str, str, int]] = {}
REFRESH_BEFORE_STALE_S = 5 * 60
# Without a stale-date in the payload: re-send unchanged numbers at most
# this often.
UNCHANGED_RESEND_S = 20 * 60


def _routine_state(payload: dict) -> str | None:
    """The content-state of a routine update as a stable string, or None
    for anything that must always go out (an end, an audible beat, a
    dismissal)."""
    aps = (payload or {}).get("aps") or {}
    if aps.get("event") != "update" or "alert" in aps or "dismissal-date" in aps:
        return None
    try:
        return json.dumps(aps.get("content-state"), sort_keys=True)
    except (TypeError, ValueError):
        return None


def _token_set(tokens: list[str]) -> str:
    import hashlib
    return hashlib.sha256("\n".join(sorted(tokens)).encode()).hexdigest()


def unchanged_update(activity: str, payload: dict, tokens: list[str]) -> bool:
    """True when this routine update repeats the last one delivered for
    `activity`, to exactly these tokens, and that one is still fresh."""
    state = _routine_state(payload)
    last = _LA_LAST_SENT.get(activity)
    if state is None or last is None:
        return False
    last_state, last_tokens, fresh_until = last
    now_s = int(payload["aps"].get("timestamp") or 0)
    return (state == last_state and _token_set(tokens) == last_tokens
            and now_s < fresh_until - REFRESH_BEFORE_STALE_S)


def _remember_update(activity: str, payload: dict, tokens: list[str],
                     res: dict) -> None:
    """Record what was delivered. Only a send every token took counts: a
    failed token must get the next identical update, not a skip."""
    state = _routine_state(payload)
    if state is None or res.get("failed") or res.get("dead") \
            or int(res.get("sent") or 0) < len(tokens):
        _LA_LAST_SENT.pop(activity, None)
        return
    aps = payload["aps"]
    now_s = int(aps.get("timestamp") or 0)
    fresh_until = int(aps.get("stale-date") or
                      (now_s + UNCHANGED_RESEND_S + REFRESH_BEFORE_STALE_S))
    _LA_LAST_SENT[activity] = (state, _token_set(tokens), fresh_until)


def _forget_others(activity: str, memo: str) -> None:
    """Drop every unchanged-skip memo for `activity` except `memo`."""
    for key in [k for k in _LA_LAST_SENT
                if k != memo and (k == activity or k.startswith(activity + ":"))]:
        del _LA_LAST_SENT[key]


async def send_live_activity_update(activity: str, payload: dict,
                                    title: str, body: str,
                                    mac: str | None = None,
                                    exact: bool = False) -> dict:
    """Fan an ActivityKit update payload out to every update token
    registered for `activity` ('rain' | 'storm' | 'heat'). Same transport
    split and dead-token pruning as send_live_activity_start. A routine
    update that repeats the last one while it is still fresh is skipped
    (`unchanged: True`), see _LA_LAST_SENT.

    `mac` (2.8): the station whose card this updates. Only that station's
    cards (and pre-2.8 apps' cards, which cannot say) receive it, and the
    unchanged-skip is kept per station, so one station's quiet card never
    hides another's change."""
    rows = await db.list_live_activity_tokens("update", activity=activity,
                                              mac=mac, exact=exact)
    if not rows:
        return {"sent": 0, "dead": [], "failed": 0}
    tokens = [r["token"] for r in rows]
    memo = (activity if mac is None
            else f"{activity}:{mac}" + (":exact" if exact else ""))
    if unchanged_update(memo, payload, tokens):
        return {"sent": 0, "dead": [], "failed": 0, "unchanged": True}
    if settings.apns_configured:
        res = await _push_tokens(rows, title, body,
                                 payload=payload, push_type="liveactivity")
    else:
        url, relay_token = await effective_relay()
        if not (url and relay_token):
            # No channel is a NO-OP, not a failure (R16): send_to_all
            # already reads this state as "nothing to deliver to", and a
            # failed:N here made the morning-report retry loop re-run the
            # whole digest every tick until midnight on servers whose
            # push channel lapsed but whose tokens remained.
            log.info("live activity send skipped: tokens registered but "
                     "no push channel configured")
            return {"sent": 0, "dead": [], "failed": 0}
        res = await _push_via_relay([r["token"] for r in rows], title, body,
                                    url, relay_token, la_payload=payload)
    # Prune failures must not clobber a successful send (R16): APNs has
    # already accepted the deliveries, and an exception here would read
    # as sent_any=False upstream — next tick re-sends and STACKS cards,
    # the exact hole the per-half retry stamps exist to close.
    _remember_update(memo, payload, tokens, res)
    if mac is None or any(r.get("mac") is None for r in rows):
        # This send wrote to cards that other stations' sends also write
        # to: every card when unscoped, or a pre-2.8 app's unscoped card.
        # Their memos no longer describe what those cards show, so the
        # next update from any other station must go out (CodeRabbit,
        # PR #131: A, then B on a shared card, then A's repeat skipped).
        _forget_others(activity, memo)
    try:
        for tok in res.get("dead", []):
            await db.remove_live_activity_token(tok)
    except Exception:
        log.exception("dead live-activity token prune failed (send stands)")
    return res


async def send_widget_refresh() -> dict:
    """iOS 26 push-updated widgets: tell every registered widget push token
    that content changed, so the Lock/Home Screen refreshes on the server's
    schedule instead of WidgetKit's guesses. The payload is the documented
    minimal shape; the OS treats it as a reload hint, not a notification."""
    rows = await db.list_live_activity_tokens("widgets")
    if not rows:
        return {"sent": 0, "dead": [], "failed": 0}
    payload = {"aps": {"content-changed": True}}
    # The relay's schema requires non-empty title/body (they feed its
    # logging/quota surface); a reload hint has no user-facing text, so
    # these placeholders never render anywhere.
    if settings.apns_configured:
        res = await _push_tokens(rows, "widgets", "refresh", payload=payload,
                                 push_type="widgets")
    else:
        url, relay_token = await effective_relay()
        if not (url and relay_token):
            return {"sent": 0, "dead": [], "failed": len(rows)}
        res = await _push_via_relay([r["token"] for r in rows],
                                    "widgets", "refresh",
                                    url, relay_token, la_payload=payload,
                                    push_type="widgets")
    # Same isolation as the Live Activity sends above (R16 f3, R17 #5): a
    # failed prune must not propagate into widget_push.check, which would
    # skip its _last_push_ms stamp and re-send reload pushes every tick for
    # the length of the outage — the WidgetKit budget this module exists
    # to protect.
    try:
        for tok in res.get("dead", []):
            await db.remove_live_activity_token(tok)
    except Exception:
        log.exception("dead widget token prune failed (send stands)")
    return res


async def push_configured() -> bool:
    """True if push can deliver — a local APNs key OR a resolved relay OR FCM."""
    if settings.apns_configured:
        return True
    from . import fcm
    if fcm.fcm_configured():
        return True
    url, token = await effective_relay()
    return bool(url and token)


async def send_to_all(title: str, body: str,
                      interruption_level: str | None = None,
                      route: str | None = None,
                      tier: str | None = None) -> dict:
    """Push to every registered token, split by platform:
      * iOS tokens → local APNs key (preferred) or the hosted relay.
      * Android tokens → FCM (HTTP v1).
    Prunes dead tokens from whichever path reports them. No-op per platform
    when that platform's push isn't configured.

    `interruption_level` (1.9): "time-sensitive" for the urgent tier —
    iOS-only, FCM ignores it (Android priority is a separate scheme).

    `route` (2.1): where a tap should land, e.g. "report/12". Both
    platforms since 2.7 (FCM data keys, with `server_id` and `tier`); on
    the iOS relay transport a relay too old to know the field is detected
    and retried without it, so a route can never cost a delivery."""
    from . import fcm
    own = settings.apns_configured
    relay_url, relay_token = await effective_relay()
    relay = bool(relay_url and relay_token)
    fcm_on = fcm.fcm_configured()

    tokens = await db.list_push_tokens()
    if not tokens:
        return {"sent": 0, "pruned": 0, "total": 0}
    # 2.3: stamp the sender so a phone holding several owned sites opens
    # the tap in the one that pushed (Sites). Resolved once per batch.
    server_id = await current_server_id()
    ios: list[dict] = []
    android: list[dict] = []
    unknown = 0
    for t in tokens:
        if t.get("platform") == "android":
            android.append(t)
        elif is_apns_token(t.get("token")):
            ios.append(t)
        elif looks_like_fcm(t.get("token")):
            # 2.8.1: an FCM token filed as iOS (the platform-less Android
            # registrations of mid-October 2026) goes where it can be
            # delivered, and never into a relay batch it would sink.
            android.append(t)
        else:
            unknown += 1
            log.warning("push token %s… is neither an APNs nor an FCM "
                        "token; skipping it", (t.get("token") or "")[:8])

    sent = pruned = 0
    failed = unknown
    dead: list[str] = []

    # iOS
    if ios and own:
        res = await _push_tokens(
            ios, title, body,
            payload=build_payload(title, body, interruption_level, route,
                                  server_id, sound=sound_for(tier)))
        sent += res.get("sent", 0)
        failed += res.get("failed", 0)
        dead += res.get("dead", [])
    elif ios and relay:
        # The relay call stamps ONE env onto the whole batch (APNS_ENV), so a
        # token that recorded a DIFFERENT env at registration would be sent to
        # the wrong Apple host, come back BadDeviceToken, and get pruned —
        # the exact token-wipe the own-key path's _resolve_env fix closed.
        # Skip mismatched tokens (undeliverable via this relay env anyway).
        resolved = (settings.apns_env or "").strip()
        sendable: list[dict] = []
        for t in ios:
            stored = (t.get("env") or "").strip()
            if stored in _HOSTS and resolved in _HOSTS and stored != resolved:
                failed += 1
                log.warning("token %s… registered env=%s but APNS_ENV=%s — "
                            "skipping (relay sends one env per batch); it is "
                            "NOT being pruned", t["token"][:8], stored, resolved)
                continue
            sendable.append(t)
        if sendable:
            res = await _push_via_relay([t["token"] for t in sendable], title,
                                        body, relay_url, relay_token,  # type: ignore[arg-type]
                                        interruption_level=interruption_level,
                                        route=route, server_id=server_id,
                                        tier=tier)
            sent += res.get("sent", 0)
            failed += res.get("failed", 0)
            # Prune only tokens whose env was their OWN stored value. For a
            # token with no recorded env, the batch env was a guess from
            # APNS_ENV — "dead" may just mean "wrong environment", and pruning
            # on a guess is unrecoverable while a failed send retries.
            env_known = {t["token"] for t in sendable
                         if (t.get("env") or "").strip() in _HOSTS}
            for tok in res.get("dead", []):
                if tok in env_known:
                    dead.append(tok)
                else:
                    failed += 1
                    log.warning("relay reported %s… dead, but its env was "
                                "guessed from APNS_ENV — not pruning; check "
                                "APNS_ENV", tok[:8])

    # Android
    if android and fcm_on:
        # F10: the same route, sender stamp and tier the iOS payload
        # carries, as FCM data keys the Android app reads.
        res = await fcm.push_tokens_fcm([t["token"] for t in android], title,
                                        body, route=route, server_id=server_id,
                                        tier=tier)
        sent += res.get("sent", 0); failed += res.get("failed", 0)
        dead += res.get("dead", [])

    # Same prune isolation as the live-activity path (R16): the sends
    # above already happened; a transient DB error must not turn them
    # into a reported non-delivery.
    try:
        for tok in dead:
            await db.remove_push_token(tok)
            pruned += 1
    except Exception:
        log.exception("dead push-token prune failed (sends stand)")

    if sent == 0 and failed == 0 and pruned == 0:
        return {"sent": 0, "skipped": "no push channel for the registered tokens"}
    return {"sent": sent, "pruned": pruned, "failed": failed, "total": len(tokens)}


def _reset_for_tests() -> None:
    """Tests: forget this module's process-global state (tests/conftest.py
    calls every imported module's `_reset_for_tests`; tests/test_state_sweep.py
    proves each one names every cache, lock, job table and counter)."""
    global _jwt_cache
    _jwt_cache = None
    _LA_LAST_SENT.clear()
