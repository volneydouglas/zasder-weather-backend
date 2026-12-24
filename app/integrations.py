"""App-managed cloud-source credentials (Settings → Integrations).

Env vars / Fly secrets remain the scripted-setup path; this lets the app
configure the CLOUD pollers — AmbientWeather, Davis WeatherLink, WeatherFlow
Tempest — without touching a terminal, for the user who has neither an SDR
nor a shell. Same trust model as the WU API key and the SMTP password:
values live in server_kv on the volume, the DB value wins over env, and
reads are WRITE-ONLY (status endpoints say whether a field is set, never
what it is). Required groundwork for the hosted tier, where operators have
no env access at all.

The manager owns the three pollers' lifecycle so a PUT applies immediately:
stop the old poller, rebuild from the effective (kv-over-env) credentials,
start, and re-declare source_status. Boot goes through the same path, so
app-stored credentials survive restarts identically to env ones.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import db, source_status
from .config import settings

log = logging.getLogger("integrations")

# provider -> (field, secret?, coerce). `secret` fields are write-only:
# status never returns their values, only whether they are set. Coercion
# failures surface as a 400 at the endpoint, never a stored bad value.
PROVIDERS: dict[str, list[tuple[str, bool, type]]] = {
    "awn": [("application_key", True, str), ("api_key", True, str)],
    "weatherlink": [("api_key", True, str), ("api_secret", True, str),
                    ("station_id", False, int)],
    "tempest": [("token", True, str), ("station_id", False, int),
                ("name", False, str)],
    # AirGradient (1.8): one account token covers every monitor; each
    # location becomes its own device, so there is nothing else to configure.
    "airgradient": [("token", True, str)],
    # Ecowitt cloud (2.0): the two keys from the ecowitt.net Private Center.
    # `macs` (comma list) restricts the account's device list; blank polls
    # every station on it. `name` labels the device only when exactly one
    # station is polled.
    "ecowitt-cloud": [("application_key", True, str), ("api_key", True, str),
                      ("macs", False, str), ("name", False, str)],
    # Govee (2.0): one Platform API key from the Govee Home app covers every
    # Wi-Fi device on the account; `devices` (comma list of Govee device
    # ids) narrows it; `name` labels the device only when exactly one
    # monitor is polled.
    "govee": [("api_key", True, str), ("devices", False, str),
              ("name", False, str)],
}

# Which source_status slug each provider reports under (the names the
# status page has always used).
_STATUS_SLUG = {"awn": "ambientweather", "weatherlink": "davis-cloud",
                "tempest": "tempest", "airgradient": "airgradient",
                "ecowitt-cloud": "ecowitt-cloud", "govee": "govee"}

# Fields a provider can run without.
_OPTIONAL_FIELDS = frozenset({"name", "macs", "devices"})


async def effective_wu_key() -> str | None:
    """The Weather Underground key: app-managed value over the env secret,
    the SMTP-password pattern. Powers the TWC forecast source, the
    outlook reports and the WU import. Lived in main.py until 2.9, where
    alerts.py and crawlspace_watch.py reached it through a function-body
    `from .main import ...` (2.9 architecture review, backend A4)."""
    return await db.get_kv("wu_api_key") or settings.wu_api_key


# Providers whose `station_id` picks ONE station of an account by number.
# The number is nowhere a person looks first (Thierry, 11-12, typed his
# WeatherLink login there), so the check lists what the account has.
STATION_PROVIDERS = frozenset({"weatherlink", "tempest"})


def _kv_key(provider: str, field: str) -> str:
    return f"integration.{provider}.{field}"


def _env_values(provider: str) -> dict[str, Any]:
    if provider == "awn":
        return {"application_key": settings.aw_application_key,
                "api_key": settings.aw_api_key}
    if provider == "weatherlink":
        return {"api_key": settings.weatherlink_api_key,
                "api_secret": settings.weatherlink_api_secret,
                "station_id": settings.weatherlink_station_id}
    if provider == "tempest":
        return {"token": settings.tempest_token,
                "station_id": settings.tempest_station_id,
                "name": settings.tempest_name}
    if provider == "ecowitt-cloud":
        return {"application_key": settings.ecowitt_app_key,
                "api_key": settings.ecowitt_api_key,
                "macs": settings.ecowitt_macs,
                "name": settings.ecowitt_name}
    if provider == "govee":
        return {"api_key": settings.govee_api_key,
                "devices": settings.govee_devices,
                "name": settings.govee_name}
    return {"token": settings.airgradient_token}


def _required(provider: str) -> list[str]:
    """Fields that must all be present for the provider to be configured
    (optional fields — a display name, an Ecowitt MAC filter — excluded)."""
    return [f for f, _, _ in PROVIDERS[provider] if f not in _OPTIONAL_FIELDS]


async def effective(provider: str) -> dict[str, Any]:
    """Merged credentials: an app-stored value wins field-by-field over env,
    matching the wu_api_key precedent (db.get_kv or settings...)."""
    env = _env_values(provider)
    out: dict[str, Any] = {}
    for field, _, coerce in PROVIDERS[provider]:
        raw = await db.get_kv(_kv_key(provider, field))
        if raw is not None and raw != "":
            try:
                out[field] = coerce(raw)
            except (TypeError, ValueError):
                # A corrupt stored value must degrade to "unset", not crash
                # the boot path that calls this.
                out[field] = None
        else:
            out[field] = env.get(field)
    return out


async def status() -> dict[str, Any]:
    """Presence only — this response is the read path for a screen that
    displays credentials, so it must never carry one."""
    out: dict[str, Any] = {}
    for provider, fields in PROVIDERS.items():
        eff = await effective(provider)
        field_state: dict[str, Any] = {}
        any_app = False
        for f, secret, _ in fields:
            stored = await db.get_kv(_kv_key(provider, f))
            src = "app" if stored not in (None, "") else (
                "env" if _env_values(provider).get(f) not in (None, "") else None)
            any_app = any_app or src == "app"
            field_state[f] = {"set": eff.get(f) not in (None, ""),
                              "source": src,
                              # Non-secret values are display-safe (a station
                              # id or name is not a credential).
                              **({} if secret or eff.get(f) in (None, "")
                                 else {"value": eff.get(f)})}
        configured = all(eff.get(f) not in (None, "") for f in _required(provider))
        out[provider] = {"configured": configured,
                         "source": ("app" if any_app else
                                    ("env" if configured else None)),
                         "fields": field_state}
    return out


async def store(provider: str, values: dict[str, Any]) -> None:
    """Store the provided fields (omitted fields keep their current value —
    the SMTP-password partial-update contract). Empty string clears a field
    back to the env fallback."""
    # Stage-then-commit: coerce EVERY field before writing ANY. Writing one
    # at a time meant a coercion failure on a later field left partial new
    # credentials in server_kv behind the 400 (CODE_REVIEW_R5 R5-23).
    staged: dict[str, str | None] = {}
    for field, _, coerce in PROVIDERS[provider]:
        if field not in values:
            continue
        v = values[field]
        if v in (None, ""):
            staged[field] = None
            continue
        # Store the COERCED form, not the raw input: a JSON 1.9 or true
        # survives int() at validation time, but str(raw) would persist
        # "1.9"/"True" — which the read path's int() then rejects, silently
        # degrading the field to None behind a 200 (CodeRabbit, 2026-08-20).
        staged[field] = str(coerce(v))
    for field, val in staged.items():
        await db.set_kv(_kv_key(provider, field), val)


def _check_station_id(configured: Any, stations: list[dict[str, Any]],
                      field: str) -> str | None:
    """Is the configured station id one the credentials can actually see?

    None (valid, or nothing configured — station_id is optional for Tempest
    where the poller takes the first station) or a human message NAMING the
    ids the account really has, so the fix is in the error. Ids compare as
    strings: the API returns ints, the kv store holds text."""
    if configured in (None, ""):
        return None
    ids = [str(s.get("station_id")) for s in stations
           if s.get("station_id") is not None]
    if str(configured) in ids:
        return None
    have = ", ".join(ids) if ids else "none visible to these credentials"
    return (f"{field} {configured} is not on this account "
            f"(available: {have})")


def _station_rows(provider: str, stations: Any) -> list[dict[str, str]]:
    """A vendor's station list as [{"id", "name"}], ids as text. Anything
    that is not a station with an id is skipped, not guessed at."""
    name_key = "station_name" if provider == "weatherlink" else "name"
    rows: list[dict[str, str]] = []
    for s in stations if isinstance(stations, list) else []:
        if not isinstance(s, dict) or s.get("station_id") in (None, ""):
            continue
        name = s.get(name_key)
        rows.append({"id": str(s["station_id"]),
                     "name": name.strip() if isinstance(name, str) else ""})
    return rows


def name_stations(rows: list[dict[str, str]]) -> str:
    """"246975 (Maison), 251001" for a message."""
    return ", ".join(f"{r['id']} ({r['name']})" if r["name"] else r["id"]
                     for r in rows)


async def account_stations(provider: str,
                           overrides: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """The stations the account's credentials can see (2.9), for the two
    providers that need one picked. `overrides` are credentials from a
    request that was not stored (a save refused over its station id), so
    the refusal can still name the ids. Empty when the credentials are
    missing; an upstream failure raises, and the caller decides."""
    if provider not in STATION_PROVIDERS:
        return []
    eff = await effective(provider)
    creds = [f for f in _required(provider) if f != "station_id"]
    for f in creds:
        v = (overrides or {}).get(f)
        if isinstance(v, str) and v.strip():
            eff[f] = v.strip()
    if not all(eff.get(f) not in (None, "") for f in creds):
        return []
    client: Any = None
    try:
        if provider == "weatherlink":
            from .weatherlink_client import WeatherLinkClient
            client = WeatherLinkClient(eff["api_key"], eff["api_secret"])
            found = await client.list_stations()
        else:
            from .tempest_client import TempestClient
            client = TempestClient(eff["token"])
            found = await client.stations()
    finally:
        if client is not None and hasattr(client, "aclose"):
            await client.aclose()
    return _station_rows(provider, found)


async def stations_within_budget(provider: str,
                                 overrides: dict[str, Any] | None = None,
                                 ) -> list[dict[str, str]]:
    """`account_stations`, for a response that must not wait on a vendor: nothing
    rather than an error or a hang (the list is a help, never the answer)."""
    try:
        return await asyncio.wait_for(account_stations(provider, overrides),
                                      timeout=PROBE_BUDGET_S)
    except Exception:                    # noqa: BLE001 — a help, not a result
        return []


def _check_macs(configured: Any, devices: list[dict[str, Any]]) -> str | None:
    """The Ecowitt twin of _check_station_id: every configured MAC must be a
    weather station the keys can see, and an unrestricted account must have
    at least one. The message NAMES what the account really has."""
    from .ecowitt_cloud_poller import parse_macs
    have: list[str] = []
    for d in devices:
        if d.get("type") not in (None, 1, "1"):
            continue                          # cameras: no readings
        have.extend(parse_macs(str(d.get("mac") or "")))
    wanted = parse_macs(str(configured or ""))
    if not wanted:
        if not have:
            return ("keys work but no weather station is visible on this "
                    "ecowitt.net account")
        return None
    missing = [m for m in wanted if m not in have]
    if not missing:
        return None
    avail = ", ".join(have) if have else "none visible to these keys"
    return (f"{', '.join(missing)} not on this account "
            f"(available: {avail})")


# The settings PUT awaits this probe before answering (R18 finding 6): a
# vendor that neither answers nor refuses used to hold the response for
# the client's full 15 s timeout, past most proxies' patience. The values
# are saved either way; past this budget the response says so instead of
# waiting.
PROBE_BUDGET_S = 8.0


async def probe(provider: str,
                found: list[dict[str, str]] | None = None) -> str | None:
    """`found` (2.9) is filled with the account's stations when the check
    fails over the station (none picked, or one the account does not
    have), from the listing the check already made: the caller can offer
    them without a second upstream call."""
    try:
        return await asyncio.wait_for(_probe(provider, found),
                                      timeout=PROBE_BUDGET_S)
    except asyncio.TimeoutError:
        return (f"{provider} did not answer within {PROBE_BUDGET_S:.0f} s; "
                "saved — the poller keeps trying in the background")


def _station_check(provider: str, configured: Any, stations: Any,
                   found: list[dict[str, str]] | None) -> str | None:
    msg = _check_station_id(configured, stations, "station_id")
    if msg is not None and found is not None:
        found.extend(_station_rows(provider, stations))
    return msg


async def _probe(provider: str,
                 found: list[dict[str, str]] | None = None) -> str | None:
    """One cheap authenticated upstream call with the effective credentials.
    Returns None when they work, else a short human-readable reason. Wrong
    keys used to save as a silent success — "On" in the UI, the failure
    visible only at /api/sources, which no client reads (CODE_REVIEW_R5
    R5-07, the R3-21 WU-key pattern). Same serverNote-style contract as
    that fix: the PUT still persists (upstream outages must not block
    saving), but the response carries the check result for the UI.
    Exception messages from all three clients are path-only — no
    credential ever rides one (the CR-01 redaction contract)."""
    eff = await effective(provider)
    if not all(eff.get(f) not in (None, "") for f in _required(provider)):
        if (provider in STATION_PROVIDERS
                and eff.get("station_id") in (None, "")
                and all(eff.get(f) not in (None, "")
                        for f in _required(provider) if f != "station_id")):
            # Keys and no station: nothing polls, and that used to save as
            # a silent success with the source still off (2.9; the advice
            # until now was "save with Station ID 1 and read the error").
            try:
                rows = await account_stations(provider)
            except Exception as e:       # noqa: BLE001 — reported, not lost
                return str(e) or type(e).__name__
            if not rows:
                return ("keys work but no station is visible on this "
                        "account")
            if found is not None:
                found.extend(rows)
            return ("keys work; Station ID is still needed. This account "
                    f"has: {name_stations(rows)}")
        return None                      # unconfigured — nothing to check
    client: Any = None
    try:
        if provider == "awn":
            from .ambient_client import AmbientWeatherClient
            client = AmbientWeatherClient(eff["application_key"], eff["api_key"])
            await client.list_devices()
        elif provider == "weatherlink":
            from .weatherlink_client import WeatherLinkClient
            client = WeatherLinkClient(eff["api_key"], eff["api_secret"])
            stations = await client.list_stations()
            return _station_check(provider, eff.get("station_id"), stations,
                                  found)
        elif provider == "tempest":
            from .tempest_client import TempestClient
            client = TempestClient(eff["token"])
            stations = await client.stations()
            # A valid token with a WRONG station id used to pass this probe
            # and read "On" in the app while the poller failed every cycle —
            # Doren typed 170964 (not his station) and it looked connected
            # for a day (2026-08-21, finding #20). The id must be one the
            # token can actually see.
            return _station_check(provider, eff.get("station_id"), stations,
                                  found)
        elif provider == "ecowitt-cloud":
            from .ecowitt_cloud_client import EcowittCloudClient
            client = EcowittCloudClient(eff["application_key"], eff["api_key"])
            devices = await client.list_devices()
            return _check_macs(eff.get("macs"), devices)
        elif provider == "govee":
            from .govee_cloud_client import GoveeCloudClient
            from .govee_cloud_poller import (is_supported_listing,
                                             parse_device_ids)
            client = GoveeCloudClient(eff["api_key"])
            listed = await client.list_devices()
            # The poller's own filter (2.8): air monitors and thermometers
            # both count, or a thermometer-only account read as empty
            # (CodeRabbit, PR #146).
            monitors = {str(d.get("device", "")).upper()
                        for d in listed if is_supported_listing(d)}
            wanted = parse_device_ids(eff.get("devices"))
            if wanted:
                from .govee_cloud_poller import resolve_device_ids
                resolved, missing = resolve_device_ids(wanted, sorted(monitors))
                if missing:
                    return (f"key works but these device ids are not air "
                            f"monitors or thermometers on the account: "
                            f"{', '.join(missing)}"
                            + (f" (it has: {', '.join(sorted(monitors))})"
                               if monitors else ""))
                if resolved != wanted and await db.get_kv(
                        _kv_key(provider, "devices")) not in (None, ""):
                    # A typed suffix resolved to the account's full id:
                    # store the full form so the poller, the next probe
                    # and the settings screen all show what Govee shows.
                    # Only when the list came from the app: an env-only
                    # list must stay an env setting, not become an app
                    # override that outlives the next .env edit (BE-N8).
                    await db.set_kv(_kv_key(provider, "devices"),
                                    ",".join(resolved))
            elif not monitors:
                return ("key works but no air monitors or thermometers are "
                        "visible — only Wi-Fi Govee devices appear on the API")
        else:
            from .airgradient_client import AirGradientClient
            client = AirGradientClient(eff["token"])
            locations = await client.measures_current()
            if not locations:
                return ("token works but no monitors are visible — add a "
                        "location in the AirGradient dashboard")
        return None
    except Exception as e:               # noqa: BLE001 — reported, not lost
        return str(e) or type(e).__name__
    finally:
        if client is not None and hasattr(client, "aclose"):
            await client.aclose()


async def clear(provider: str) -> None:
    for field, _, _ in PROVIDERS[provider]:
        await db.set_kv(_kv_key(provider, field), None)


class IntegrationManager:
    """Owns the cloud pollers so credential changes apply without a redeploy.

    One apply(provider) path serves boot and the PUT/DELETE endpoints alike:
    stop whatever runs, rebuild from the effective credentials, start if
    configured, and re-declare source_status either way."""

    def __init__(self) -> None:
        self._pollers: dict[str, Any] = {}
        self._clients: dict[str, Any] = {}
        # Serializes apply/teardown per provider: apply() awaits network I/O
        # (poller.start) between tearing down the old poller and registering
        # the new one, and a PUT/DELETE landing in that gap saw an empty
        # registry — its teardown was a no-op, and the in-flight apply then
        # registered a poller built from the pre-delete credentials that no
        # later teardown could reach (CODE_REVIEW_R5 R5-06). Built lazily so
        # each Lock binds to the loop that first awaits it (CLAUDE.md; the
        # suite runs one event loop per test).
        self._locks: dict[str, "asyncio.Lock"] = {}

    def _lock(self, provider: str) -> "asyncio.Lock":
        lock = self._locks.get(provider)
        if lock is None:
            lock = self._locks[provider] = asyncio.Lock()
        return lock

    async def start_all(self) -> None:
        for provider in PROVIDERS:
            await self.apply(provider)

    async def stop_all(self) -> None:
        for provider in list(PROVIDERS):
            async with self._lock(provider):
                await self._teardown(provider)

    async def _teardown(self, provider: str) -> None:
        # Bounded: a poller or client that will not close must not hold
        # the settings PUT or the lifespan (2.1 pre-release review BE-4).
        # Each poller's stop() already reaps with its own timeout; this is
        # the belt over those braces.
        from .poller_lifecycle import STOP_TIMEOUT_S
        poller = self._pollers.pop(provider, None)
        if poller is not None:
            try:
                await asyncio.wait_for(poller.stop(), timeout=STOP_TIMEOUT_S + 1)
            except asyncio.TimeoutError:
                log.warning("%s poller did not stop in time; abandoned", provider)
        client = self._clients.pop(provider, None)
        if client is not None and hasattr(client, "aclose"):
            try:
                await asyncio.wait_for(client.aclose(), timeout=STOP_TIMEOUT_S)
            except asyncio.TimeoutError:
                log.warning("%s client did not close in time; abandoned", provider)

    async def apply(self, provider: str) -> bool:
        """(Re)start the provider's poller from effective credentials.
        Returns True when a poller is running afterwards."""
        async with self._lock(provider):
            return await self._apply_locked(provider)

    async def _apply_locked(self, provider: str) -> bool:
        await self._teardown(provider)
        eff = await effective(provider)
        configured = all(eff.get(f) not in (None, "") for f in _required(provider))
        slug = _STATUS_SLUG[provider]
        source_status.declare(slug, configured)
        if not configured:
            log.info("%s not configured — poller stopped/disabled", provider)
            return False

        if provider == "awn":
            from .ambient_client import AmbientWeatherClient
            from .poller import Poller
            client = AmbientWeatherClient(eff["application_key"], eff["api_key"])
            poller = Poller(client)
        elif provider == "weatherlink":
            from .weatherlink_client import WeatherLinkClient
            from .weatherlink_poller import WeatherlinkPoller
            client = WeatherLinkClient(eff["api_key"], eff["api_secret"])
            poller = WeatherlinkPoller(client, eff["station_id"],
                                       settings.weatherlink_poll_interval_seconds)
        elif provider == "tempest":
            from .tempest_client import TempestClient
            from .tempest_poller import TempestPoller
            client = TempestClient(eff["token"])
            poller = TempestPoller(client, eff["station_id"],
                                   settings.tempest_poll_interval_seconds,
                                   eff.get("name"))
        elif provider == "ecowitt-cloud":
            from .ecowitt_cloud_client import EcowittCloudClient
            from .ecowitt_cloud_poller import EcowittCloudPoller
            client = EcowittCloudClient(eff["application_key"], eff["api_key"])
            poller = EcowittCloudPoller(client,
                                        settings.ecowitt_poll_interval_seconds,
                                        eff.get("macs"), eff.get("name"))
        elif provider == "govee":
            from .govee_cloud_client import GoveeCloudClient
            from .govee_cloud_poller import GoveeCloudPoller
            client = GoveeCloudClient(eff["api_key"])
            poller = GoveeCloudPoller(client, settings.govee_poll_interval_seconds,
                                      eff.get("devices"), eff.get("name"))
        else:
            from .airgradient_client import AirGradientClient
            from .airgradient_poller import AirGradientPoller
            client = AirGradientClient(eff["token"])
            poller = AirGradientPoller(
                client, settings.airgradient_poll_interval_seconds)
        try:
            await poller.start()
        except BaseException:
            # A start() that raises must not leak the client it was built
            # around — nothing has registered it yet.
            if hasattr(client, "aclose"):
                await client.aclose()
            raise
        self._clients[provider] = client
        self._pollers[provider] = poller
        log.info("%s poller started", provider)
        return True
