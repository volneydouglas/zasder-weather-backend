import re
import json as _json
import logging as _logging
import secrets as _secrets
import sys as _sys
from typing import ClassVar, Iterable
from zoneinfo import ZoneInfo as _ZoneInfo

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .envfile import ENV_FILE as _ENV_FILE

_log = _logging.getLogger("config")


def _under_pytest() -> bool:
    """True when running inside the test suite. Checked via sys.modules (not
    PYTEST_CURRENT_TEST) because Settings() is instantiated at import time —
    during test collection — before pytest sets that env var."""
    return "pytest" in _sys.modules


def tokens_match(presented: str, allowed: str | Iterable[str] | None) -> bool:
    """Constant-time token membership test.

    Replaces `presented in token_set` / `presented != expected` at every
    auth gate: plain equality short-circuits on the first differing byte,
    which leaks prefix-match length as a timing side channel. Deliberately
    checks EVERY candidate (no early return) via secrets.compare_digest.
    """
    if not presented or not allowed:
        return False
    if isinstance(allowed, str):
        allowed = (allowed,)
    # Compare BYTES, not str: compare_digest on str raises TypeError for
    # anything non-ASCII, and Starlette decodes header bytes as latin-1,
    # so `Authorization: Bearer \xe9\xe9` arrived as "éé" and 500'd every
    # gate instead of 401'ing (2026-09-01). surrogatepass so no str can
    # fail to encode; a mismatch is simply False.
    presented_b = presented.encode("utf-8", "surrogatepass")
    ok = False
    for t in allowed:
        if t and _secrets.compare_digest(
                presented_b, t.encode("utf-8", "surrogatepass")):
            ok = True
    return ok


def _normalize_mac_map(v) -> dict[str, float]:
    """Parse a JSON-string-or-dict env value into {COLONIZED_MAC: float}.

    Accepts a JSON string ('{"5d:5d:..":2.85}'), an already-parsed dict, or
    None/empty (→ {}). Keys are normalized to UPPERCASE colonized MAC form so
    downstream lookups are consistent whether the operator wrote lowercase,
    compact (AABBCC…), or colonized. Non-numeric values are dropped rather
    than raising (better than 500ing a request later). Shared by the
    rain-offset and alert-threshold settings.
    """
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return {}
        try:
            v = _json.loads(s)
        except (ValueError, TypeError):
            return {}
    if not isinstance(v, dict):
        return {}
    out: dict[str, float] = {}
    for raw_key, raw_val in v.items():
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        key = str(raw_key).upper().replace("-", "").replace(":", "")
        if len(key) == 12 and all(c in "0123456789ABCDEF" for c in key):
            key = ":".join(key[i:i + 2] for i in range(0, 12, 2))
        else:
            # A key that isn't a 12-hex MAC can never match a normalized
            # lookup MAC, so keeping it verbatim just makes the offset /
            # threshold silently never apply. Warn-and-drop so the typo is
            # visible in the logs instead of a mystery.
            _log.warning("ignoring non-MAC key %r in MAC-keyed setting", raw_key)
            continue
        out[key] = val
    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_ENV_FILE, extra="ignore")

    # Optional — only required for AmbientWeather ingest. AcuRite-only
    # deploys can leave both unset; the poller stays asleep and only the
    # /ingest/custom path is active.
    aw_application_key: str | None = None
    aw_api_key: str | None = None
    api_token: str
    # Optional secondary bearer token accepted ONLY on read endpoints
    # (GETs). Use cases:
    #   * App Store submission — give the reviewer a dedicated token in the
    #     "App Review Information" section, revoke after approval. Read-only
    #     so the reviewer can't mutate the user's alert rules / push config /
    #     device rows even if they hit POST/PUT/PATCH/DELETE routes.
    #   * Token rotation — set both, switch reading clients to the new one,
    #     then promote it to `api_token` to gain write access. (Direct
    #     rotation of `api_token` still requires a brief client update.)
    # Writes always require the primary `api_token` (see `write_tokens`).
    reviewer_api_token: str | None = None
    # Read-only tokens for people you share your station with — family, a
    # neighbour, a school. Comma-separated, so each can be revoked on its own
    # without rotating your own token and re-pairing every device you own.
    #
    # Deliberately NOT accepted on writes (see `write_tokens`): someone you
    # invited to LOOK at your weather must not be able to delete a station,
    # rewrite alert rules or wipe history. This reuses the split the reviewer
    # token already established.
    guest_api_tokens: str | None = None
    # Bearer token for /ingest/custom — write-only, used by sources that POST
    # observations (relay containers, custom SDR, etc.). Distinct from
    # api_token (read) so revoking write doesn't lock the iOS app out.
    ingest_token: str | None = None
    poll_interval_seconds: int = 60
    database_path: str = "./data/weather.db"
    forecast_lat: float | None = None
    forecast_lon: float | None = None
    # IANA timezone for daily/hourly/weekly/monthly rain rollups. Defaults to
    # UTC so the public template works anywhere; personal deploys set it to
    # their actual local zone (e.g., "America/Phoenix") so "today's rain"
    # means today in the user's wall-clock sense, not UTC's.
    timezone: str = "UTC"

    # WeatherLink v2 cloud poller (Davis Vantage Pro 2 + 6313 console).
    # All four must be set together to enable the poller; any unset and
    # the poller stays asleep (similar to aw_configured).
    weatherlink_api_key: str | None = None
    weatherlink_api_secret: str | None = None
    weatherlink_station_id: int | None = None
    weatherlink_poll_interval_seconds: int = 60
    # Friendly name + location used on the synthetic device row; if
    # unset, falls back to the WeatherLink station's own name / city.
    weatherlink_name: str | None = None
    weatherlink_location: str | None = None
    # Inches to ADD to whatever the WeatherLink API reports as
    # rainfall_year_in. Use case: the Davis ISS was installed
    # mid-year, so its own yearly counter started at 0 even though
    # actual cumulative rainfall was already higher. Other receivers
    # (AWN, Atlas) have the right total; we baseline Davis here.
    weatherlink_yearly_rain_baseline_in: float = 0.0

    # WeatherFlow Tempest cloud poller. Token + station id must BOTH be set;
    # either unset and the poller stays asleep (same shape as
    # weatherlink_configured). The token is a Personal Access Token, free for
    # station owners from the Tempest web app under Data Authorizations, and
    # it rides as a query param — see TempestError for why that matters.
    # --- New-device probation (see app/device_probation.py) -------------
    # A MAC that is a near neighbour of an existing device must be seen this
    # many times, spaced apart, before it earns a device row. Guards against
    # a bit-flipped station ID minting a phantom device that then emails a
    # device-down alert about a station that never existed. 0 disables.
    device_confirm_suspect_hits: int = 5
    device_confirm_min_gap_seconds: float = 45.0
    # Bit distance (within the last 3 octets, same first 3) at or below which
    # an unknown MAC is treated as a probable corruption of a known one.
    device_confirm_max_bits: int = 2
    # A device on probation that stops being seen for this long is forgotten,
    # so a one-off corrupt packet does not leave a row behind for good.
    device_confirm_ttl_hours: float = 168.0

    tempest_token: str | None = None
    tempest_station_id: int | None = None
    tempest_poll_interval_seconds: int = 60

    # AirGradient cloud (1.8): account API token; every location on the
    # account is polled. App-stored credentials (Settings → Integrations)
    # win over these, the standard kv-over-env rule.
    airgradient_token: str | None = None
    airgradient_poll_interval_seconds: int = 120
    # LAN polling (1.9): comma-separated monitor hosts/IPs — e.g.
    # "airgradient_84fce612345c.local,192.168.1.40". Only useful when the
    # backend can actually see that LAN (a local docker install).
    airgradient_local_hosts: str | None = None
    # Friendly name for the synthetic device row; falls back to the Tempest
    # station's own name when unset.
    tempest_name: str | None = None

    # Ecowitt cloud (2.0): application key + API key from the ecowitt.net
    # Private Center. Both required together; every weather station on the
    # account is polled unless ECOWITT_MACS (comma list) narrows it. The
    # local gateway upload (/ingest/ecowitt) stays the LAN path; this one
    # is for HTTPS-only hosts. App-stored credentials win (kv-over-env).
    ecowitt_app_key: str | None = None
    ecowitt_api_key: str | None = None
    ecowitt_macs: str | None = None
    ecowitt_name: str | None = None
    ecowitt_poll_interval_seconds: int = 60

    # Govee (2.0): one Platform API key from the Govee Home app polls every
    # Wi-Fi air monitor on the account (the H5140 CO₂ monitor and its
    # siblings talk only to Govee's cloud). GOVEE_DEVICES (comma list of
    # device ids) narrows it. App-stored credentials win (kv-over-env).
    govee_api_key: str | None = None
    govee_devices: str | None = None
    govee_name: str | None = None
    govee_poll_interval_seconds: int = 60

    # INERT since v1.3.2 — the offset calibration was removed after it
    # corrupted rain history in production (ingest.py stores counters
    # raw; period rain derives from deltas, so no calibration is
    # needed). The setting is still parsed so old .env files don't
    # crash Settings on boot, but nothing reads it. Do not re-wire
    # without reading the 1.3.2 incident notes.
    ingest_yearly_rain_offsets: dict[str, float] = {}

    @field_validator("ingest_yearly_rain_offsets", mode="before")
    @classmethod
    def _parse_offsets(cls, v):
        # JSON-string or pre-parsed dict → {COLONIZED_MAC: offset_in}.
        # See _normalize_mac_map for the accepted shapes + normalization.
        return _normalize_mac_map(v)

    # Rain-glitch guard for ALL /ingest/custom sources (SDR/LilyGO + any custom
    # relay; the built-in AWN/WeatherLink pollers don't go through /ingest, so
    # they're unaffected). A reading whose cumulative yearly rain jumps more
    # than this rate (in/hr) × elapsed-time (+ a small tip-jitter floor) is
    # dropped — all rain buckets nulled for that one reading — since real rain
    # ramps gradually while a decode glitch spikes for one reading. The next
    # real reading resumes from the last good value, so isolated spikes vanish.
    # 2 in/hr is well above any real rainfall rate. Set 0 to disable.
    ingest_max_rain_rate_in_per_hr: float = 2.0

    # Plausibility bands (records QC, 1.5). Absolute physical bounds per
    # metric field — beyond world-record extremes, so they can never clip a
    # real reading; only decode garbage (bit-flips like 3276.7°F, negative
    # rain, 3000 mph wind) gets nulled before it can reach records, rollups
    # and alerts. Field-level: the rest of the reading is kept.
    # Set false to store readings exactly as posted.
    ingest_plausibility_bands: bool = True

    # Temperature-jump guard, same family as the rain-glitch guard: a tempf
    # reading further than this from the device's last stored value (plus a
    # generous 60 °F per elapsed hour) is a decode glitch or a colliding
    # sensor, not weather — the largest real swings on record (frontal
    # passages, monsoon outflow) are ~50 °F over hours, and a station that
    # was offline accrues allowance for the gap. Rejected readings null
    # tempf/feelsLike/dewPoint for that row only; a persistent new level
    # (sensor swap) is accepted on the second consecutive sighting, exactly
    # like the rain guard's level-shift rebaseline. Set 0 to disable.
    ingest_max_temp_jump_f: float = 40.0

    # Wind-gust glitch guard. Some anemometers / the WeatherLink Live feed
    # occasionally emit a spurious high gust (e.g. 58 mph while the sustained
    # wind is 4 mph — a physically impossible ~13x gust factor). A gust ABOVE
    # ingest_gust_min_mph that also exceeds ingest_gust_max_factor × the
    # concurrent sustained wind speed is dropped (windgustmph nulled for that
    # one reading) — it's almost certainly a sensor glitch, and dropping it
    # stops false high-wind alerts and keeps it out of the peak-gust record.
    # Real gusts (including desert microbursts, which carry real sustained
    # wind) stay under these bounds. Set ingest_gust_max_factor to 0 to disable.
    ingest_gust_max_factor: float = 4.0
    ingest_gust_min_mph: float = 30.0

    # UV-without-sun guard (2.9, matt151617's mirror PR #11). UV comes from
    # the sun, so a high UV index beside almost no solar radiation is a
    # corrupted radio message or a failing sensor, not weather. Two cases,
    # both for stations that report UV AND solar radiation in one reading:
    #   - UV at or above ingest_uv_high with solar under
    #     ingest_uv_high_max_solar W/m² (Matt's rule; it fired on none of
    #     ~160,000 paired readings from four sensor makes, Nov + June);
    #   - UV at or above ingest_uv_dark with solar under
    #     ingest_uv_dark_max_solar W/m² (a false UV 3 at midnight).
    # Only uv is nulled; the rest of the reading is kept, and the drop is
    # counted for Sensor checks. The guard stands down for a station whose
    # solar sensor has shown no daylight (ingest_uv_daylight_wm2) in the
    # last ingest_uv_daylight_hours: a dead solar sensor reads 0 all day
    # and would otherwise wipe out good UV. Set ingest_uv_solar_guard false
    # to store UV exactly as posted.
    ingest_uv_solar_guard: bool = True
    ingest_uv_high: float = 5.0
    ingest_uv_high_max_solar: float = 100.0
    ingest_uv_dark: float = 2.0
    ingest_uv_dark_max_solar: float = 10.0
    ingest_uv_daylight_wm2: float = 50.0
    ingest_uv_daylight_hours: float = 48.0

    # History-write throttle (seconds). Steady high-cadence sources — e.g. a
    # 10s SDR relay — flood the observations table with near-duplicate rows
    # (roughly half of a 10s Atlas feed is byte-identical to the prior row),
    # which is the main driver of unbounded DB growth. When > 0, a reading that
    # arrives within this many seconds of the last STORED row for the same
    # device is NOT written to history — UNLESS it carries a field the last row
    # was missing, so multi-source composite posts are never dropped. The live
    # view (device lastData) is refreshed on every post regardless; only the
    # stored-history resolution is coarsened. Charts bucket windows > 6h anyway,
    # and weather changes on minute scales, so 60 is a good fit. 0 = store every
    # reading (default — no behavior change for existing deployments).
    ingest_min_interval_seconds: int = 0
    # History thinning (1.9): 0 = off (default — deleting data is opt-in).
    # When set, raw rows older than this many days are thinned to one per
    # HISTORY_KEEP_INTERVAL_MINUTES and their data_json dropped; daily
    # rollups keep every day's true extremes. Needs INSIGHTS=1.
    history_detail_days: int = 0
    history_keep_interval_minutes: int = 5
    # The quiet-hour window thinning runs in (2.0), station-local
    # (TIMEZONE): it starts at HH:MM and works for at most this many
    # minutes a night in small bounded batches, then resumes the next
    # night from where it stopped — a big archive takes several nights,
    # readings keep flowing the whole time. 0 minutes = thinning paused.
    # Never runs at boot; a restart waits for the next window start.
    history_thin_window_start: str = "02:00"
    history_thin_window_minutes: int = Field(default=120, ge=0, le=1440)
    # Rows per thinning transaction (the starting/ceiling batch; the pass
    # halves it when a transaction runs long, floor 200).
    history_thin_batch_rows: int = Field(default=2000, ge=200, le=20000)
    # data_json trimming (1.9): 0 = off. Blanks the per-row JSON payload
    # (most of each row's bytes) past this window while KEEPING every row
    # — every charted/recorded field has a typed column. App-stored
    # retention settings win over both history_* env values.
    history_json_detail_days: int = 0
    # Water-year rain (1.9): month whose 1st starts the hydrology year.
    # 10 = October, the western-US convention. 1 makes it the calendar
    # year for operators who don't want the distinction. Bounded at parse
    # time — an env typo like 13 used to 500 every climate endpoint (R11).
    water_year_start_month: int = Field(default=10, ge=1, le=12)

    # ── Sea-level pressure correction at ingest (opt-in) ─────────────────
    # Some /ingest/custom sensors post ABSOLUTE station pressure (a WH32B
    # decoded over SDR has no elevation knowledge), which reads low by a
    # fixed physical factor at altitude (~1.2 inHg at 1200 ft) next to the
    # sea-level-relative values every other source reports. When
    # station_elevation_ft > 0, readings from the MACs listed in
    # pressure_absolute_macs are converted absolute → sea-level at ingest
    # using the standard-atmosphere barometric formula. Deliberately
    # physics-based from the operator's real elevation, NOT a raw additive
    # fudge offset — the 1.3.2 rain-offset incident is what a hand-tuned
    # per-MAC constant does to stored history when it's set or removed
    # mid-stream. 0 (default) disables the correction entirely.
    station_elevation_ft: float = 0.0
    # Comma-separated MAC list (colonized or compact, any case — same
    # tolerance as PUBLIC_DASHBOARD_MACS); parsed at the ingest call site.
    # Only the listed devices are corrected: sources that already report
    # sea-level-relative pressure (AWN, Davis) must pass through untouched.
    pressure_absolute_macs: str | None = None

    # ── APNs push (token-based) ──────────────────────────────────────────
    # Server-side push for alerts, alongside email. Enabled when key_id +
    # team_id + key_p8 are set (set them as Fly secrets). Create an "Apple
    # Push Notifications service (APNs)" Auth Key in the Developer portal →
    # Keys; key_p8 is the .p8 file's full contents, key_id is its Key ID,
    # team_id is the Apple Team ID (36HL89286N). topic = app bundle id.
    # env: "sandbox" for dev/devicectl builds, "production" for App Store.
    # Only used for tokens that didn't record their own env at registration.
    # Defaults to production because that's what every App Store / TestFlight
    # install reports — defaulting to sandbox meant an operator who forgot
    # APNS_ENV got BadDeviceToken for real users' tokens (see apns.py).
    apns_key_id: str | None = None
    apns_team_id: str | None = None
    apns_key_p8: str | None = None
    apns_topic: str = "com.zasder.weather"
    apns_env: str = "production"

    @property
    def apns_configured(self) -> bool:
        return bool(self.apns_key_id and self.apns_team_id and self.apns_key_p8)

    # ── APNs relay client (for self-hosters without their own APNs key) ──
    # A self-hosted backend can deliver background push to the official iOS
    # app by routing through a shared relay instead of holding its own .p8.
    # Set BOTH to enable: send_to_all then POSTs {tokens,title,body} to the
    # relay, which holds the APNs key and fans out to Apple. The token is
    # issued by the relay operator (App Attest gated). Leave unset to push
    # with a local key (apns_* above) or to use email only. See the README
    # "Push notifications" section for the three modes.
    apns_relay_url: str | None = None      # e.g. https://weather.zasder.com/api/relay/push
    apns_relay_token: str | None = None

    @property
    def apns_relay_configured(self) -> bool:
        return bool(self.apns_relay_url and self.apns_relay_token)

    # ── Public dashboard (opt-in) ────────────────────────────────────────
    # When on, the public status page (/) becomes a live weather dashboard:
    # current conditions + 24h charts for your station(s), and the app
    # screenshots are replaced with an App Store link. OFF by default — a
    # public page that shows your live weather data should be a deliberate
    # choice. Set PUBLIC_DASHBOARD=1 to enable.
    # Weather Underground PWS-owner API key (free for uploading stations).
    # Powers the optional TWC forecast source. Server-side because the
    # forecast is fetched here; the app's import key stays per-request.
    wu_api_key: str | None = None

    # Server-side Insights (statistics rollups + /api/insights). ON by
    # default since 1.9 — the climate set, year charts, and history
    # thinning all ride the rollups, and boot self-schedules the one-time
    # background rebuild when history predates enablement. INSIGHTS=0
    # remains the opt-out.
    # Gates BOTH rollup maintenance and the endpoint; enabling on existing
    # data needs POST /api/insights/rebuild (see app/insights.py).
    insights: bool = True

    public_dashboard: bool = False
    # Which stations to show. Empty/unset = the primary (first) device only.
    # A comma-separated MAC list pins specific stations; "all" shows every one.
    public_dashboard_macs: str | None = None
    # Which 24h charts. Empty/unset = the core set (temp/humidity/wind/
    # pressure/rain/UV/solar; a field the station never reported is left
    # out). Comma-separated API field names to override, e.g.
    # "tempf,humidity,baromrelin".
    public_dashboard_fields: str | None = None
    # "Get the app" link shown in place of the screenshots. Defaults to the
    # published iOS app; point it at your own listing if you ship your own.
    public_dashboard_app_url: str = "https://apps.apple.com/us/app/zasder-weather/id6774523656"
    # The Android twin (2.8): the Google Play listing. Empty hides the link.
    public_dashboard_android_url: str = "https://play.google.com/store/apps/details?id=com.zasder.weather"
    # A rough, OPERATOR-TYPED place label shown beside the station name on
    # the public page ("Chandler, AZ"). Typed on purpose — the page refuses
    # to derive location from stored coordinates, so what appears is exactly
    # what the operator chose to reveal, at whatever coarseness they chose.
    public_dashboard_location: str | None = None
    # 2.3 shared station map: where the opt-in beacons go. The default is
    # the public directory at maps.zasder.com; a club running its own
    # directory (the directory ships open source) points here instead.
    map_directory_url: str = "https://maps.zasder.com"
    # 2.1: what this server calls itself ("Chaucer Drive"). App-managed
    # through /api/config/server-name; this env value is the fallback, and
    # the public-dashboard location the fallback's fallback. Read by the
    # apps from /api/session so a multi-server switcher (2.2) can label a
    # connection without the owner upgrading.
    server_name: str | None = None
    # 2.1: the read-only MCP server at POST /mcp and the OAuth 2.1 endpoints
    # that let claude.ai / ChatGPT connectors reach it. Off = none of those
    # routes exist (404), including the discovery documents. Guest and
    # mirror instances whose operator does not want an anonymous OAuth
    # registration surface set this to 0 (2.1 review, SEC-2).
    mcp_enabled: bool = True
    # 2.1: this server's canonical origin ("https://weather.example.com").
    # When set it is THE issuer and resource identity in the OAuth metadata
    # documents and the WWW-Authenticate challenge; unset, they are derived
    # from each request's Host header, which is only as trustworthy as the
    # proxy in front (2.1 review, SEC-5). Set it on any deployment behind
    # a proxy that passes arbitrary Host values through.
    public_base_url: str | None = None
    # 2.1 bounds and switches that used to be read with os.environ.get and
    # so ignored a value in .env on a bare uvicorn run (2.1 pre-release
    # review, §3.1). Same names, now honoured like every other setting.
    # The app-managed values (server_kv) still win over these.
    reports_max_rows: int | None = None       # REPORTS_MAX_ROWS
    storm_history_max: int | None = None      # STORM_HISTORY_MAX
    server_advice: bool = True                # SERVER_ADVICE=0 turns the card off

    # ── Staleness alerting (email) ───────────────────────────────────────
    # Email an operator when a device that was reporting goes quiet for
    # longer than its threshold (e.g. an SDR board hangs, a sensor battery
    # dies, an API key expires). Disabled unless BOTH alert_email_to and
    # smtp_host are set. Transition-based: it baselines each device on first
    # sight and only alerts on OK→stale (and a recovery note on stale→OK),
    # so it won't nag about devices that were already dead/removed.
    alert_email_to: str | None = None        # comma-separated recipients
    alert_email_from: str | None = None      # default: smtp_username
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_tls: bool = True                     # STARTTLS (port 587)
    smtp_ssl: bool = False                    # implicit TLS (port 465)
    # Default minutes-without-data before a device is "stale". SDR/LilyGO
    # boards post every ~16s so 10–15 min catches a hang fast; a 5-min-cadence
    # Davis cloud feed wants more slack — set per-device below.
    alert_stale_minutes: float = 15.0
    # Per-MAC threshold override. JSON map {MAC: minutes}; same key
    # normalization as the rain offsets. Set a MAC to 0 to stop monitoring it.
    alert_stale_minutes_by_mac: dict[str, float] = {}
    alert_check_interval_seconds: int = 60
    # 2.2 source watchdog: minutes a configured cloud poller (AirGradient,
    # Tempest, Ecowitt, Govee, WeatherLink, AmbientWeather) may keep failing
    # before one alert says so, naming the vendor and the reason. 0 disables.
    # Distinct from the device-down alert: that one says a STATION is quiet,
    # this one says WHY when the answer is the vendor's service.
    source_alert_minutes: int = 60
    # 0 = one email when a device goes stale (+ one when it recovers).
    # >0 = also re-send a reminder every N hours while it stays stale.
    alert_repeat_hours: float = 0.0

    # ── Smart (derived) alerts ───────────────────────────────────────────
    # Opt-in weather-intelligent alerts that need no per-metric threshold
    # config: frost/freeze risk, dangerous heat index, and a rapid pressure
    # drop (storm approaching). Edge-triggered like threshold rules; delivered
    # over the same email/push channels. Off by default.
    smart_alerts: bool = False
    smart_alert_frost_f: float = 35.0          # tempf at/below → frost risk
    smart_alert_heat_f: float = 105.0          # feelsLike at/above → heat danger
    smart_alert_pressure_drop_inhg: float = 0.06  # baromrelin fall over 3h → storm
    # 1.8 Pillar A rate-of-change + duration alerts, API-native units.
    smart_alert_temp_drop_f: float = 12.0       # tempf fall over 1h → front
    smart_alert_wind_ramp_mph: float = 12.0     # sustained rise over 1h
    smart_alert_pipe_freeze_f: float = 20.0     # sustained hard freeze

    # Storm summary — one notification AFTER the rain stops, reporting the
    # whole event (Doren's request, 2026-08-17). On by default because it is
    # strictly less noisy than the per-threshold rain alerts people already
    # build by hand, and it only ever fires once per storm.
    storm_summary: bool = True
    # 1.7 rain-start nowcast (Open-Meteo minutely_15). OFF by default — a
    # new outbound-polling alert kind must be an explicit choice on a
    # self-hosted box; the app exposes the toggle (DB-over-env like the
    # rest of alert_prefs).
    rain_start_alerts: bool = False
    # Quiet time after the last rain before the storm is considered over.
    storm_summary_quiet_minutes: float = 30.0
    # Below this the event is a drizzle, not a storm. Without a floor a single
    # bucket tip sends a "storm summary" of 0.01in and trains people to ignore
    # the notification that matters.
    storm_summary_min_total_in: float = 0.05

    # ── Integrations (opt-in) ────────────────────────────────────────────
    # Prometheus /metrics endpoint (open when enabled — same data class as the
    # public dashboard; point Grafana/Prometheus at it for dashboards + alerts).
    prometheus_metrics: bool = False
    # MQTT publish (Home Assistant auto-discovery). Set MQTT_HOST to enable.
    mqtt_host: str | None = None
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_topic_prefix: str = "zasder"
    mqtt_discovery_prefix: str = "homeassistant"   # HA MQTT discovery root

    @field_validator("alert_stale_minutes_by_mac", mode="before")
    @classmethod
    def _parse_alert_thresholds(cls, v):
        return _normalize_mac_map(v)

    # When set, every /current response for a device WITHOUT pressure
    # falls back to the freshest pressure (+ indoor temp/humidity) from
    # this source MAC. Use case: Atlas (no barometer) + co-located
    # WH32B-paired Crestview (or Davis) on the same property — operator
    # gets a pressure tile on the Atlas card by pointing this env at
    # whichever device actually has a barometer.
    # Set to e.g. "5D:5D:02:00:00:7D" (Crestview SDR with WH32B paired).
    shared_barometer_source_mac: str | None = None

    # Strings that ship as placeholders in .env.example and would let an
    # un-edited template run live if the operator forgets to substitute.
    # Treated as invalid by the token validators so the app refuses to
    # start instead of accepting them as live credentials.
    _PLACEHOLDER_TOKENS: ClassVar[tuple[str, ...]] = (
        "generate-a-long-random-string",
        "change-me",
        "replace_me",
        "your-token-here",
    )

    @field_validator("guest_api_tokens", mode="after")
    @classmethod
    def _validate_guest_tokens(cls, v):
        """Each guest token is accepted on /api/* exactly like the primary
        one, so a short one is a guessable backdoor into someone's history —
        the same reasoning the reviewer token's length floor documents."""
        if v is None:
            return v
        parts = [t.strip() for t in v.split(",") if t.strip()]
        for t in parts:
            low = t.lower()
            if low in cls._PLACEHOLDER_TOKENS or "replace-with" in low:
                raise ValueError(
                    f"guest_api_tokens contains a known placeholder ({t!r}). "
                    f"Generate one with `openssl rand -hex 32`.")
            if len(t) < 32 and not (t.startswith("test-") and _under_pytest()):
                raise ValueError(
                    f"each guest token must be at least 32 characters "
                    f"(got {len(t)}). Generate with `openssl rand -hex 32`.")
        return ",".join(parts) if parts else None

    @field_validator("api_token", "ingest_token", "reviewer_api_token", mode="after")
    @classmethod
    def _reject_placeholder_tokens(cls, v, info):
        if v is None:
            return v
        s = v.strip()
        if not s:
            if info.field_name == "api_token":
                # A blank/whitespace api_token used to start the app fine —
                # then valid_api_tokens filtered it out and every /api/*
                # request 401ed with zero startup diagnostic. Fail loudly at
                # boot instead; the operator can act on this, not on 401s.
                raise ValueError(
                    "api_token must not be blank. Generate one with "
                    "`openssl rand -hex 32` and set it via env/secret.")
            return None
        low = s.lower()
        if low in cls._PLACEHOLDER_TOKENS or "replace-with" in low:
            raise ValueError(
                f"{info.field_name} is set to a known placeholder "
                f"({s!r}). Generate a real one with `openssl rand -hex 32` "
                f"and set it via env/secret.")
        # Length floor for production tokens — applies to reviewer_api_token
        # too (it's accepted on /api/* just like api_token, so a short one is
        # a guessable backdoor). The `test-` prefix exemption exists so unit
        # tests can keep human-readable token strings, but it is gated on
        # actually running under pytest — otherwise `API_TOKEN=test-x` on a
        # live deploy is a 6-char guessable credential.
        if len(s) < 32 and not (s.startswith("test-") and _under_pytest()):
            raise ValueError(
                f"{info.field_name} must be at least 32 characters "
                f"(got {len(s)}). Generate with `openssl rand -hex 32`.")
        return s

    @model_validator(mode="after")
    def _guest_tokens_are_not_privileged(self):
        """A guest token must not reuse a privileged one.

        `valid_api_tokens` is a UNION and `write_tokens` is a separate set, so
        setting GUEST_API_TOKENS to the primary token produced a "read-only"
        share that was fully write-capable — verified before this guard
        existed. Reusing the ingest token is the same shape: it would let a
        guest POST observations.

        Model-level rather than a field validator because `guest_api_tokens`
        is declared before `ingest_token`, so `info.data` cannot see it.
        """
        privileged = {t.strip() for t in (self.api_token, self.ingest_token,
                                          self.reviewer_api_token) if t}
        clash = privileged & self.guest_tokens
        if clash:
            raise ValueError(
                "a guest token must not reuse api_token, ingest_token or "
                "reviewer_api_token — it would be write-capable. Generate a "
                "separate one with `openssl rand -hex 32`.")
        return self

    @model_validator(mode="after")
    def _reject_identical_tokens(self):
        # Any equality among the three tokens defeats a security boundary:
        # api==ingest → revoking write locks the app out; reviewer==api →
        # the "read-only" reviewer token silently has full write access
        # (write_tokens contains the same string) AND the primary token is
        # treated as the reviewer's, serving the app PII-stripped data.
        seen: dict[str, str] = {}
        for name, tok in (("api_token", self.api_token),
                          ("ingest_token", self.ingest_token),
                          ("reviewer_api_token", self.reviewer_api_token)):
            if not tok:
                continue
            if tok in seen:
                raise ValueError(
                    f"{name} must differ from {seen[tok]} — each token gates "
                    f"a different privilege level, so sharing one value "
                    f"collapses the boundary. Generate separate values.")
            seen[tok] = name
        return self

    @model_validator(mode="after")
    def _validate_thin_window(self):
        raw = self.history_thin_window_start.strip()
        parts = raw.split(":")
        ok = (len(parts) == 2 and all(p.isdigit() for p in parts)
              and 0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59)
        if not ok:
            raise ValueError(
                f"HISTORY_THIN_WINDOW_START {self.history_thin_window_start!r} "
                "must be HH:MM (24-hour, station-local), e.g. '02:00'.")
        # Store what was validated: a padded " 02:00" in .env otherwise
        # reaches every consumer with its whitespace still on.
        self.history_thin_window_start = raw
        return self

    @model_validator(mode="after")
    def _validate_timezone(self):
        # A typo'd TIMEZONE used to start cleanly and only surface at runtime
        # (500s on /records when the rollup path hit ZoneInfo). Fail at boot.
        try:
            _ZoneInfo(self.timezone)
        except Exception:
            raise ValueError(
                f"timezone {self.timezone!r} is not a valid IANA zone name "
                f"(e.g. 'America/Phoenix' or 'UTC').")
        return self

    @property
    def tz(self) -> _ZoneInfo:
        """The station's zone as a tzinfo (2.9). _validate_timezone proved
        the name at boot, so the `try: settings.tz except:
        UTC` that wrapped it in twenty modules guarded a case that cannot
        happen; every site reads this instead. A plain property, not a
        cached one: tests monkeypatch `timezone`, and ZoneInfo keeps its
        own per-name cache, so this is one dictionary lookup."""
        return _ZoneInfo(self.timezone)

    @property
    def weatherlink_configured(self) -> bool:
        return bool(self.weatherlink_api_key
                    and self.weatherlink_api_secret
                    and self.weatherlink_station_id)

    @property
    def tempest_configured(self) -> bool:
        return bool(self.tempest_token and self.tempest_station_id)

    @property
    def ecowitt_cloud_configured(self) -> bool:
        return bool(self.ecowitt_app_key and self.ecowitt_api_key)

    @property
    def alert_recipients(self) -> list[str]:
        return [e.strip() for e in (self.alert_email_to or "").split(",") if e.strip()]

    @property
    def transport_configured(self) -> bool:
        """An SMTP server to send through exists. Recipients + on/off can
        come from app-managed DB prefs, so the monitor starts whenever a
        transport is present and decides per-tick whether to actually send."""
        return bool(self.smtp_host)

    @property
    def alerts_configured(self) -> bool:
        """Fully configured via ENV alone (transport + a recipient). The
        monitor can also be enabled later via the app/API even if env
        recipients are unset, as long as transport_configured is true."""
        return bool(self.alert_recipients and self.smtp_host)

    @property
    def valid_api_tokens(self) -> set[str]:
        """Tokens accepted on READ endpoints (GET). Includes the optional
        reviewer/demo token so App Store reviewers can exercise the read
        surface without seeing the write-capable primary token."""
        return ({t for t in [self.api_token, self.reviewer_api_token] if t}
                | self.guest_tokens)

    @property
    def guest_tokens(self) -> set[str]:
        """Read-only share tokens, parsed from the comma-separated setting.

        Per-segment trim for the same reason hiddenMacs does it: these get
        hand-edited into a Fly secret, and "a, b" silently failing to match
        the second one is a support email nobody can diagnose.
        """
        raw = self.guest_api_tokens or ""
        return {t.strip() for t in raw.split(",") if t.strip()}

    @property
    def write_tokens(self) -> set[str]:
        """Tokens accepted on MUTATING endpoints (POST/PUT/PATCH/DELETE).
        Only the primary `api_token` — the reviewer/demo token is locked
        to reads so it can never alter user state."""
        return {self.api_token} if self.api_token else set()

    @property
    def aw_configured(self) -> bool:
        """True only when BOTH AWN keys are set to real-looking values.
        Defensive: also rejects placeholder strings like 'replace-with-*'
        so a half-edited .env.example doesn't start the AWN poller with
        garbage credentials (which hammers the AWN API with 401s and
        eventually gets rate-limited)."""
        def _real(v: str | None) -> bool:
            if not v: return False
            s = v.strip().lower()
            # Same placeholder list the token validators use — the old
            # hand-rolled check only knew "replace-with"/"replace_me", so an
            # un-edited "change-me"/"your-token-here" template still started
            # the poller with garbage credentials.
            return (bool(s) and "replace-with" not in s
                    and s not in self._PLACEHOLDER_TOKENS)
        return _real(self.aw_application_key) and _real(self.aw_api_key)


# Credential-bearing fields, by NAME (2.9): what a diagnostics bundle, a
# config export or a log line may say exists but must never quote. Derived
# from the field names with the rule tests/test_env_sweep.py applies to
# the environment, so a new *_token / *_key / *_secret / *_password field
# joins without an edit here. (The FCM service account is read from the
# environment by app.fcm at call time and is not a Settings field.)
_SECRET_NAME = re.compile(r"(tokens?|key|keys|secret|password|_p8)$")
SECRET_SETTINGS: frozenset[str] = frozenset(
    n for n in Settings.model_fields if _SECRET_NAME.search(n))

settings = Settings()
