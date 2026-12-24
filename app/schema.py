"""The database's shape: the DDL and the migration that brings any older
database up to it (2.9).

`SCHEMA` is every CREATE TABLE / CREATE INDEX (IF NOT EXISTS, so it is
re-run on every boot), and `init_db` is the boot-time migration: the
ALTERs that reach a table CREATE IF NOT EXISTS cannot (the alert_prefs
lesson: a column added to the CREATE never reaches an existing database),
the completion keys for the backfills a kill must not skip, the
late-column lists the insights and OAuth modules own, and the two probes
db.py keeps because they set its own flags (the chart index, SQLite's
math functions). The order inside init_db is load-bearing and is
commented step by step; the map directory outage
(docs, ref_map_directory_outage) is the standing reminder that a
migration is tested from the OLD schema, never only from an empty file.

Until 2.9 all of this was the first 1,100 lines of db.py and init_db
its largest function (2.9 architecture review, backend A5). db.py
imports this module and keeps `db.SCHEMA` and `db.init_db` for its
callers; this module reaches db's connection machinery, backfills and
caches as `db.<name>` at call time, so the two import each other at the
top without either needing the other finished (the DDL below is defined
before the package imports for the same reason). Settings are db's
business: the database path arrives as an argument, resolved there from
the binding the test suite reloads together with db.
"""
from __future__ import annotations

import logging
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    mac          TEXT PRIMARY KEY,
    name         TEXT,
    location     TEXT,
    info_json    TEXT,
    last_seen_ms INTEGER,
    -- 2.0 operator rename. `name` stays whatever the source posts (an
    -- Ecowitt gateway only knows its model, so it arrives as "Ecowitt
    -- (GW3000B)"); this is the override the operator typed, NULL when they
    -- never did. Every reader goes through effective_device_name() so the
    -- two can't leak differently per surface.
    display_name TEXT,
    -- 2.4 item 7: per sensor calibration, a JSON object of field →
    -- offset or scale. NULL for a station nobody has corrected, which is
    -- almost all of them. Applied at ingest (see app/calibration.py for
    -- why there and not on read).
    calibration_json TEXT
);

CREATE TABLE IF NOT EXISTS observations (
    mac            TEXT NOT NULL,
    dateutc_ms     INTEGER NOT NULL,
    data_json      TEXT NOT NULL,
    tempf          REAL,
    feels_like     REAL,
    dew_point      REAL,
    humidity       REAL,
    tempinf        REAL,
    humidityin     REAL,
    baromrelin     REAL,
    baromabsin     REAL,
    windspeedmph   REAL,
    windgustmph    REAL,
    maxdailygust   REAL,
    winddir        REAL,
    hourlyrainin   REAL,
    eventrainin    REAL,
    dailyrainin    REAL,
    weeklyrainin   REAL,
    monthlyrainin  REAL,
    yearlyrainin   REAL,
    uv             REAL,
    solarradiation REAL,
    -- Lightning (Tempest; AcuRite Atlas can report it too). INTEGER on the
    -- counts so bucketed history serializes them as JSON ints — the app
    -- decodes strikes as Int? and a 731.0 would fail the whole row's decode.
    lightningcount        INTEGER,
    lightning_last_1hr    INTEGER,
    lightning_distance_mi REAL,
    -- Air quality (AirGradient, 1.8; AmbientWeather PM-capable stations can
    -- feed these too). µg/m³ for PM, ppm for CO₂, Sensirion index values
    -- for TVOC/NOx — no display conversion exists, stored as reported.
    pm1            REAL,
    pm25           REAL,
    pm10           REAL,
    co2            REAL,
    tvoc_index     REAL,
    nox_index      REAL,
    -- 1.9 field-survey additions (AWN-native names — the cross-vendor
    -- survey: AmbientWeather device spec ⊇ Ecowitt protocol; WeeWX's
    -- wview_extended carries the same families). Promoted to columns so
    -- their history survives data_json trimming; NULL columns cost ~a
    -- byte per row. Batteries follow the stored convention (1 ok, 0 low;
    -- leak: 0 ok, 1 leak, 2 offline).
    battout        INTEGER,
    battin         INTEGER,
    batt1 INTEGER, batt2 INTEGER, batt3 INTEGER, batt4 INTEGER,
    batt5 INTEGER, batt6 INTEGER, batt7 INTEGER, batt8 INTEGER,
    batt_25        INTEGER,
    batt_co2       INTEGER,
    batt_lightning INTEGER,
    leak1 INTEGER, leak2 INTEGER, leak3 INTEGER, leak4 INTEGER,
    temp1f REAL, temp2f REAL, temp3f REAL, temp4f REAL,
    humidity1 REAL, humidity2 REAL, humidity3 REAL, humidity4 REAL,
    soilhum1 REAL, soilhum2 REAL, soilhum3 REAL, soilhum4 REAL,
    soiltemp1f REAL, soiltemp2f REAL, soiltemp3f REAL, soiltemp4f REAL,
    -- 2.4 item 5: channels 5 to 8. A WH51 gateway takes eight probes and
    -- a WN34 eight more, and a garden with four beds has four probes in
    -- it, so the second half of the range is not exotic.
    soilhum5 REAL, soilhum6 REAL, soilhum7 REAL, soilhum8 REAL,
    soiltemp5f REAL, soiltemp6f REAL, soiltemp7f REAL, soiltemp8f REAL,
    leafwetness1 REAL, leafwetness2 REAL,
    lightning_last_3hr     INTEGER,
    lightning_last_strike_ms INTEGER,
    PRIMARY KEY (mac, dateutc_ms)
);

CREATE INDEX IF NOT EXISTS idx_obs_mac_date
    ON observations (mac, dateutc_ms DESC);

-- idx_obs_chart (the covering index for the chart-history aggregation) is
-- deliberately NOT created here. The init_db probe owns it — missing or
-- stale, it rebuilds inline on small archives and defers to a background
-- task on big ones. An unconditional CREATE INDEX IF NOT EXISTS in this
-- every-boot script rebuilt a missing index INLINE during executescript:
-- on a 1M+-row archive that outlives Fly's health-check window, the
-- machine is killed mid-CREATE, and the next boot starts the same build
-- again — the exact v1.8.0 crash-loop, reachable again whenever the
-- deferred rebuild's DROP+CREATE is interrupted (R11 V3).

-- Records (db.records) do MIN/MAX + first-occurrence lookups per metric over
-- the full per-mac history. windgustmph + dailyrainin aren't in idx_obs_chart,
-- so those two records fell to full heap scans of the fat data_json rows
-- (~1 KB each) — 60s+ on a season of data. This covering index keeps the
-- peak-gust / wettest-day records index-only like the rest. Additive
-- (new name) so it builds once and doesn't disturb idx_obs_chart.
CREATE INDEX IF NOT EXISTS idx_obs_records
    ON observations (mac, dateutc_ms, windgustmph, dailyrainin);

-- Operator-set per-device location (lat/lon), entered from the iOS app's
-- per-device Location setting. Takes precedence over the ingest-time default
-- (config.forecast_lat/lon) so a station the operator pinned to a specific
-- place isn't overwritten by the next reading. Overlaid onto info.coords in
-- list_devices; the top-ordered device drives the forecast + sun/moon dial.
CREATE TABLE IF NOT EXISTS device_location (
    mac         TEXT PRIMARY KEY,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    label       TEXT,
    updated_ms  INTEGER
);

-- Weather Underground station association: which WU station ID holds this
-- device's history. Drives the WU historical importer (and names its import
-- target); one WU station per device. 1.5 adds live upload (app/wu_upload.py):
-- upload_key is the WU *station* key (write-only over the API, like the WU
-- API key and the SMTP password — never returned by any endpoint), and
-- upload_enabled turns forwarding on. Stored on the volume rather than a
-- secret store for the same reason as alert_prefs.smtp_password: revocable,
-- single-tenant, and app-managed without a redeploy.
CREATE TABLE IF NOT EXISTS wu_station_map (
    mac            TEXT PRIMARY KEY,
    wu_station_id  TEXT NOT NULL,
    updated_ms     INTEGER,
    upload_key     TEXT,
    upload_enabled INTEGER
);

-- Small app-managed server config (write-only secrets like the WU API
-- key). DB value wins over the matching env var; NULL/absent = env.
CREATE TABLE IF NOT EXISTS server_kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

-- "discoveries" = the long-tail of RF devices the SDR happens to hear that
-- aren't our configured sensors: neighbors' weather stations, TPMS from
-- passing cars, garage remotes, utility meters, etc. Useful for "what's
-- around me?" surveys without polluting the main observations table.
CREATE TABLE IF NOT EXISTS discoveries (
    model         TEXT NOT NULL,
    sensor_id     TEXT NOT NULL,
    first_seen_ms INTEGER NOT NULL,
    last_seen_ms  INTEGER NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1,
    sample_json   TEXT,
    PRIMARY KEY (model, sensor_id)
);

CREATE INDEX IF NOT EXISTS idx_discoveries_last_seen
    ON discoveries (last_seen_ms DESC);

-- Per-device staleness-alert state. Persisted (not in-memory) so a Fly
-- restart / redeploy doesn't re-fire alerts for devices that are already
-- known-stale. `state` is 'ok' | 'stale'; `changed_ms` is when it last
-- flipped; `notified_ms` is when we last emailed about the current state.
CREATE TABLE IF NOT EXISTS device_alert_state (
    mac          TEXT PRIMARY KEY,
    state        TEXT NOT NULL,
    last_seen_ms INTEGER,
    changed_ms   INTEGER NOT NULL,
    notified_ms  INTEGER
);

-- App-managed alert PREFERENCES (distinct from secret SMTP transport, which
-- stays in env). Singleton global row + per-device overrides. NULL columns
-- mean "inherit the env default", so the app only stores what it changes.
CREATE TABLE IF NOT EXISTS alert_prefs (
    id                    INTEGER PRIMARY KEY CHECK (id = 1),
    enabled               INTEGER,   -- 0/1, NULL = on (when transport configured)
    default_threshold_min REAL,      -- NULL = env ALERT_STALE_MINUTES
    repeat_hours          REAL,      -- NULL = env ALERT_REPEAT_HOURS
    recipients            TEXT,       -- comma-separated, NULL = env ALERT_EMAIL_TO
    -- App-managed SMTP transport (NULL = fall back to the env secret). The
    -- password is write-only over the API. Stored in the DB on the Fly
    -- volume rather than Fly's secret store — fine for a revocable,
    -- single-tenant Gmail App Password; never returned by GET /api/alerts.
    smtp_host             TEXT,
    smtp_port             INTEGER,
    smtp_username         TEXT,
    smtp_password         TEXT,
    smtp_from             TEXT,
    smtp_tls              INTEGER,
    smtp_ssl              INTEGER,
    -- Storm summary (storm.py). NULL = inherit the env default, same
    -- convention as the SMTP block above, so an operator who configures it
    -- server-side is not overridden by an app that never set it.
    storm_summary         INTEGER,
    rain_start            INTEGER,
    storm_quiet_minutes   REAL,
    storm_min_total_in    REAL,
    -- 'all' (default, NULL = all) or 'device_down': which alert kinds may
    -- EMAIL. Push always delivers everything — this only scopes the email
    -- channel (user ask: device-down emails without threshold-rule emails).
    email_scope           TEXT,
    -- 1.7: 'push' | 'email' | 'both' — which channels carry STORM SUMMARIES
    -- specifically. NULL = legacy behavior (push always, email iff
    -- email_scope='all'), so nobody's delivery changes until they pick.
    storm_channels        TEXT,
    -- 2.4: the smart-alert master switch. NULL = the env SMART_ALERTS,
    -- which is the only thing that decided this before now.
    smart_alerts          INTEGER
);

CREATE TABLE IF NOT EXISTS device_alert_prefs (
    mac           TEXT PRIMARY KEY,
    monitor       INTEGER NOT NULL DEFAULT 1,   -- 0 = don't watch this device
    threshold_min REAL,                         -- NULL = use default threshold
    -- 1.7: 0 = no storm summaries for THIS station, NULL/1 = summaries on
    -- (when the global toggle is on). Doren's ask: his haptic Tempest sits
    -- feet from the Davis and reported every storm twice.
    storm_summary INTEGER
);

-- APNs device tokens registered by the iOS app. `env` records whether the
-- token came from a sandbox (dev) or production (App Store) build, since each
-- only works against the matching APNs host.
CREATE TABLE IF NOT EXISTS push_tokens (
    token        TEXT PRIMARY KEY,
    platform     TEXT NOT NULL DEFAULT 'ios',
    env          TEXT,
    created_ms   INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL
);

-- Live Activity push-to-start tokens (1.7, nowcast phase 2). One row per
-- install, exactly like push_tokens — the app re-registers whenever iOS
-- rotates the token. kind is future-proofing: v1 stores only 'start'
-- (the rain-start Activity counts down client-side and auto-dismisses via
-- stale/dismissal dates, so no per-activity update tokens are needed yet).
CREATE TABLE IF NOT EXISTS live_activity_tokens (
    token        TEXT PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'start',
    env          TEXT,
    -- 1.8: kind 'update' rows carry which Activity they update ('rain',
    -- 'storm', 'heat'). On 'start' rows the column holds whichever
    -- observer registered LAST (the route defaults it to 'rain') — an
    -- artifact, not a routing key: push-to-start tokens are app-wide,
    -- one per device, and start lookups ignore this column.
    activity     TEXT,
    created_ms   INTEGER NOT NULL,
    last_seen_ms INTEGER NOT NULL,
    -- 2.8: on 'update' rows, the station the running card belongs to
    -- (its attributes' mac). NULL = an app older than 2.8, whose cards
    -- take every station's updates as before.
    mac          TEXT
);

-- 1.8 outbound webhooks (Pillar B): alert events POSTed to user URLs,
-- HMAC-signed. last_ok_ms/last_error surface per-target health in the
-- API (the diagnostics-nobody-ships rule).
CREATE TABLE IF NOT EXISTS webhooks (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    secret      TEXT NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_ms  INTEGER NOT NULL,
    last_ok_ms  INTEGER,
    last_error  TEXT
);

-- 1.8 forecast snapshots (Pillar C): forecasts AS ISSUED, one row per
-- (provider, issue run, valid local day), so a later scorecard can
-- measure each provider's skill per lead time against the station's own
-- readings. Verification is impossible retroactively — that is the
-- entire reason this table ships a release before its UI.
-- The Zambretti daily ledger (2.0; DDL moved here from
-- zambretti_ledger.py in 2.1): one slide-rule call per station per
-- station-local day, measured once and never revised. The ledger module
-- still creates it on first use so a table dropped by hand comes back.
CREATE TABLE IF NOT EXISTS zambretti_calls (
    mac       TEXT NOT NULL,
    day       TEXT NOT NULL,      -- station-local YYYY-MM-DD
    issued_ms INTEGER NOT NULL,   -- the observation the call was read from
    slp_inhg  REAL NOT NULL,      -- sea-level pressure at issue
    trend     TEXT NOT NULL,      -- rising | steady | falling
    call      TEXT NOT NULL,      -- the slide rule's sentence
    PRIMARY KEY (mac, day)
);

CREATE TABLE IF NOT EXISTS forecast_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    provider   TEXT NOT NULL,
    issued_ms  INTEGER NOT NULL,
    valid_date TEXT NOT NULL,     -- local YYYY-MM-DD
    lead_days  INTEGER NOT NULL,
    tmax_f     REAL,
    tmin_f     REAL,
    pop        REAL,              -- precipitation probability, %
    precip_in  REAL,
    lat        REAL,              -- 2.6: the sky this run was fetched for
    lon        REAL               --      (NULL on rows filed before 2.6)
);
CREATE INDEX IF NOT EXISTS idx_fsnap_valid
    ON forecast_snapshots (provider, valid_date);
-- 2.7: "collecting since" per forecast source reads each provider's runs
-- in issue order (forecast_snapshots.archive_span).
CREATE INDEX IF NOT EXISTS idx_fsnap_issued
    ON forecast_snapshots (provider, issued_ms);

-- 1.8 Storm Watch Live Activity bookkeeping, one row per open episode:
-- which episode the Activity was started for (so a restart never
-- push-starts a duplicate) and when we last pushed an update (throttle).
-- Separate from storm_state on purpose: that row is rewritten wholesale
-- by upsert_storm_state at every transition.
CREATE TABLE IF NOT EXISTS storm_watch_la (
    mac                TEXT PRIMARY KEY,
    episode_started_ms INTEGER NOT NULL,
    last_push_ms       INTEGER NOT NULL
);

-- Server-side threshold alert rules (e.g. tempf above 100). target_mac NULL =
-- any device. comparator: above|below|equalTo. threshold is API-native units
-- (°F, mph, in, inHg). Edge-triggered: alert_rule_state tracks per-(rule,device)
-- triggered state so we fire once on crossing and re-arm when it clears.
CREATE TABLE IF NOT EXISTS alert_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    target_mac  TEXT,
    field       TEXT NOT NULL,
    comparator  TEXT NOT NULL,
    threshold   REAL NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_ms  INTEGER NOT NULL,
    -- Per-rule urgency (1.8; 'major' added 1.9): 'minor' | 'standard' |
    -- 'major' | 'urgent' — users pick how loud each rule is. NULL =
    -- minor, the default.
    severity    TEXT
);

CREATE TABLE IF NOT EXISTS alert_rule_state (
    rule_id    INTEGER NOT NULL,
    mac        TEXT NOT NULL,
    triggered  INTEGER NOT NULL DEFAULT 0,
    changed_ms INTEGER,
    -- Re-arm dwell clock (1.7): when a triggered rule's value first cleared
    -- the deadband, or NULL when it hasn't / the clearance broke. The rule
    -- re-arms only after the value stays clear for the whole dwell window —
    -- the value-only deadband couldn't hold against wind's sample-to-sample
    -- noise (Doren, 2026-08-23: wind alerts every ~8 min all afternoon).
    clear_since_ms INTEGER,
    PRIMARY KEY (rule_id, mac)
);

-- Edge-trigger state for the built-in smart alerts (frost / heat / pressure
-- drop). kind = the smart-alert type; mirrors alert_rule_state so each fires
-- once on clear→triggered and re-arms when the condition clears.
-- Storm-summary tracker (storm.py). Deliberately tiny: only enough to know
-- whether an event is open and when rain was last seen. Every number in the
-- summary is computed from `observations` when the storm closes, so this row
-- cannot drift out of step with the history.
CREATE TABLE IF NOT EXISTS storm_state (
    mac            TEXT PRIMARY KEY,
    started_ms     INTEGER,
    last_rain_ms   INTEGER,
    -- Last cumulative counter reading, so the next tick can tell whether rain
    -- fell. Stored with its field name because yearly and daily are different
    -- scales and comparing across them would fabricate a huge increment.
    counter_field  TEXT,
    counter_value  REAL,
    -- Timestamp of that counter reading. A storm opens when the counter
    -- RISES, which is one reading after the rain actually began — without
    -- this the window would start late and drop the very increment that
    -- opened the event.
    counter_ms     INTEGER
);

-- New devices on probation. A MAC that looks like a bit-flipped twin of an
-- existing device (see app/device_probation.py) accumulates sightings here
-- instead of going straight into `devices`. A real station clears the bar in
-- minutes; a one-off corrupt packet never does, and its row is pruned.
CREATE TABLE IF NOT EXISTS pending_devices (
    mac         TEXT PRIMARY KEY,
    first_ms    INTEGER NOT NULL,
    -- Last sighting that COUNTED, not the last one seen. Receivers emit
    -- duplicates seconds apart, so the gap is measured against counted
    -- sightings or one burst would clear the bar on its own.
    last_ms     INTEGER NOT NULL,
    hits        INTEGER NOT NULL DEFAULT 1,
    -- The known MAC this looks like a corruption of, kept for the log and
    -- for /api/devices diagnostics.
    suspect_of  TEXT
);

CREATE TABLE IF NOT EXISTS smart_alert_state (
    mac        TEXT NOT NULL,
    kind       TEXT NOT NULL,
    triggered  INTEGER NOT NULL DEFAULT 0,
    changed_ms INTEGER,
    PRIMARY KEY (mac, kind)
);

-- App-managed push-relay config (single row). Lets the iOS app point this
-- backend at a hosted push relay without a redeploy: the app does the App
-- Attest handshake with the relay, gets a token, and PUTs {url,token} here.
-- The token is write-only over the API (GET reports only whether it's set).
-- Resolved DB-over-env by apns.effective_relay (mirrors the SMTP pattern).
CREATE TABLE IF NOT EXISTS push_relay (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    relay_url   TEXT,
    relay_token TEXT,
    updated_ms  INTEGER
);

-- App-minted read-only share tokens (Settings "Share read-only access").
-- Complements the GUEST_API_TOKENS env secret with the same trust model:
-- stored on the volume like alert_prefs.smtp_password and
-- wu_station_map.upload_key — revocable one by one, single-tenant, and
-- app-managed without a redeploy. Read-only is enforced where the env
-- guests are: membership in valid tokens, never in write_tokens.
-- Historical-import ledger (1.9): one row per (station, day) an importer
-- has fully processed. Re-runs SKIP ledgered days — both to stop
-- re-imported "extras" refilling days that history thinning has since
-- slimmed down, and to stop burning WU API quota re-fetching archives we
-- already hold. `source` names the importer ("wu"); force re-imports
-- delete the rows first.
-- Neighbour stations (2.5): nearby Weather Underground stations drawn
-- beside yours in the Charts comparison. NEVER devices rows (decided
-- 2026-09-21): somebody else's station has no alerts, rollups, records
-- or share uploads. app/neighbors.py owns both tables; rows are WU's
-- five-minute AVERAGES, stored API-native.
CREATE TABLE IF NOT EXISTS neighbor_stations (
    station_id  TEXT PRIMARY KEY,
    name        TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    qc_status   INTEGER,           -- WU: 1 passed, 0 failed, -1 unchecked
    seen_ms     INTEGER NOT NULL,  -- last time a near search listed it
    fetched_ms  INTEGER            -- last recent-day fetch
);
CREATE TABLE IF NOT EXISTS neighbor_observations (
    station_id   TEXT NOT NULL,
    ts_ms        INTEGER NOT NULL,
    tempf        REAL,
    humidity     REAL,
    dew_point    REAL,
    feels_like   REAL,
    windspeedmph REAL,
    windgustmph  REAL,
    winddir      REAL,
    baromrelin   REAL,
    dailyrainin  REAL,
    PRIMARY KEY (station_id, ts_ms)
) WITHOUT ROWID;
-- The retention sweep and the drift check filter on ts_ms across every
-- station, which the (station_id, ts_ms) key cannot serve (R25-33). Safe in
-- this every-boot script, unlike idx_obs_chart above: the table is bounded
-- (KEEP_MS, eight days of about ten stations), so the build is instant.
CREATE INDEX IF NOT EXISTS neighbor_observations_ts ON neighbor_observations(ts_ms);

-- Sensor checks (2.5, C4): readings the plausibility bands refused, per
-- station, UTC day and field. Written from an in-memory buffer the alert
-- tick flushes (a faulting anemometer can post every few seconds, and
-- ingest must not grow a write per reading). Accepted counts are read
-- from observations when asked; only the refusals need remembering.
CREATE TABLE IF NOT EXISTS sensor_qc_daily (
    mac      TEXT NOT NULL,
    day      TEXT NOT NULL,       -- YYYY-MM-DD, UTC
    field    TEXT NOT NULL,
    rejected INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (mac, day, field)
) WITHOUT ROWID;

-- 2.5.2 (R25-A05): the 5-minute slots a station's readings were RECEIVED
-- in, by the server's clock. The arrival strip reads these instead of the
-- readings' own timestamps, so an import or a relay flushing a backlog no
-- longer paints an outage green. One row per station per slot, swept past
-- ARRIVAL_RX_KEEP_MS; history before stamping began (server_kv
-- arrival_rx.since_ms) still reads the timestamps.
CREATE TABLE IF NOT EXISTS arrival_rx (
    mac     TEXT NOT NULL,
    slot_ms INTEGER NOT NULL,
    PRIMARY KEY (mac, slot_ms)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS imported_days (
    mac         TEXT NOT NULL,
    day         TEXT NOT NULL,        -- YYYY-MM-DD
    source      TEXT NOT NULL,
    imported_ms INTEGER,
    PRIMARY KEY (mac, day, source)
);

-- Stored reports (2.1). The morning report and every storm summary kept
-- as a row you can open again: the Reports pane lists them, a push or a
-- Live Activity tap deep-links straight into one. Written at the moment
-- the report is SENT, from the same object the email was rendered from,
-- so the page and the mail can never disagree about the numbers.
--
-- `payload_json` is the wire the apps decode (app/reports.py builds it,
-- bin/tests/test_report_wire_parity.py pins it against the Swift structs).
-- `dedupe` makes the write idempotent: the morning report retries its
-- phone half on its own stamp and a failed storm summary re-attempts next
-- tick, and neither may leave a second row behind.
CREATE TABLE IF NOT EXISTS reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    mac          TEXT,                  -- NULL: server-wide (the morning report)
    ts_ms        INTEGER NOT NULL,      -- when the report was made
    for_date     TEXT,                  -- the local day it describes, ISO
    title        TEXT NOT NULL,
    summary      TEXT,                  -- the one line the list shows
    payload_json TEXT NOT NULL,
    dedupe       TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS reports_ts ON reports(ts_ms DESC);
CREATE INDEX IF NOT EXISTS reports_kind_ts ON reports(kind, ts_ms DESC);

-- Closed, reported storm episodes (1.9): the structured record behind
-- the Storm Report share card. Newest 50 per station; the observations
-- and rollups stay the real archive.
CREATE TABLE IF NOT EXISTS storm_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    mac             TEXT NOT NULL,
    started_ms      INTEGER NOT NULL,
    ended_ms        INTEGER NOT NULL,
    total_in        REAL NOT NULL,
    peak_rate_in_hr REAL,
    max_gust_mph    REAL,
    min_tempf       REAL,
    max_tempf       REAL,
    -- 2.0 storm-close capture ("The Storm That Broke the Heat"). These are
    -- the ONLY numbers in this repo that cannot be recomputed later:
    -- history thinning keeps one observation per bucket beyond the detail
    -- window, so the minute-by-minute readings either side of a storm are
    -- gone within days and the before/after pair can never be rebuilt from
    -- what survives. They are therefore MEASURED AT CLOSE, in the same
    -- moment the summary is sent, and written here beside the episode.
    --
    -- Every one of them is OPTIONAL in the strict sense. Every storm closed
    -- before 2.0 carries NULL forever, and so does a station with no dew
    -- sensor or no barometer. NULL means "we did not capture this" — never
    -- zero, never a placeholder. A consumer that cannot find these fields
    -- declines to tell the story; see stories.storm_broke_the_heat.
    --
    -- The windows are PERMANENT, because a row captured under one
    -- definition can never be re-measured under another: see
    -- _STORM_EDGE_MS and _storm_close_capture below for what they are and
    -- why. Also in the ALTER list.
    pre_tempf            REAL,   -- hottest reading in the hour BEFORE it opened
    post_tempf           REAL,   -- coolest reading in the hour AFTER it closed
    temp_drop_f          REAL,   -- pre − post, signed (°F, a DEPARTURE)
    pressure_change_inhg REAL,   -- mean(after) − mean(before), signed
    dew_change_f         REAL    -- mean(after) − mean(before), signed
);

-- OAuth 2.1 for the MCP server (2.1; app/oauth.py). This backend is its
-- own authorization server so claude.ai / ChatGPT connectors, which speak
-- OAuth and cannot send a bearer header, can reach POST /mcp. Codes and
-- tokens are stored as SHA-256 hashes only; the raw strings live in the
-- issuing response and nowhere else. Every table is bounded: codes expire
-- in five minutes and are single-use, access tokens in an hour, refresh
-- tokens in thirty days (rotated on use, by `family`), rows per client
-- capped, idle clients swept. Rotating API_TOKEN leaves these alone;
-- revoking a client (DELETE /api/oauth/clients/{id}) is the kill switch.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id     TEXT PRIMARY KEY,
    client_name   TEXT,
    redirect_uris TEXT NOT NULL,      -- JSON array; exact-match at authorize
    created_ms    INTEGER NOT NULL,
    last_used_ms  INTEGER,
    approved_ms   INTEGER             -- the owner's approval (SEC-1); NULL = pending
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash      TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    code_challenge TEXT NOT NULL,     -- PKCE S256
    scope          TEXT NOT NULL,
    resource       TEXT NOT NULL,     -- RFC 8707 audience: this server's /mcp
    role           TEXT NOT NULL,     -- owner | guest, from the token typed
    created_ms     INTEGER NOT NULL,
    expires_ms     INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash   TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,       -- access | refresh
    client_id    TEXT NOT NULL,
    scope        TEXT NOT NULL,
    role         TEXT NOT NULL,
    family       TEXT NOT NULL,       -- one login; rotation deletes by family
    created_ms   INTEGER NOT NULL,
    expires_ms   INTEGER NOT NULL,
    last_used_ms INTEGER,
    consumed_ms  INTEGER,             -- a rotated refresh token: reuse = breach
    resource     TEXT                 -- RFC 8707 audience the grant named
);
CREATE INDEX IF NOT EXISTS oauth_tokens_client ON oauth_tokens(client_id, created_ms);
CREATE INDEX IF NOT EXISTS oauth_tokens_family ON oauth_tokens(family);
CREATE INDEX IF NOT EXISTS oauth_codes_client ON oauth_codes(client_id);

CREATE TABLE IF NOT EXISTS guest_tokens (
    token        TEXT PRIMARY KEY,
    label        TEXT,
    created_ms   INTEGER,
    -- Best-effort "when did this share last authenticate" (1.7). NULL =
    -- never seen (or never seen since the column was added) — the UI says
    -- "never used", not "used at epoch 0". Stamped in memory on auth and
    -- flushed when the owner lists tokens; also in the ALTER list below.
    last_used_ms INTEGER,
    -- 1.9 write-share tier ("zww_" prefix): 1 = may also hit the
    -- require_shared_write routes (station operations — never token
    -- minting, credentials, backups, or anything destructive; that set
    -- is pinned by the security invariants). Every write it makes lands
    -- in write_audit. Also in the ALTER list below.
    can_write    INTEGER NOT NULL DEFAULT 0
);

-- Change audit for write-share tokens (1.9): who changed what, when —
-- the per-device attribution the second tier requires. token_tail is the
-- LAST 6 chars (never the credential; the first 12 are the public short
-- id, so the tail is the one slice that identifies without disclosing
-- either identifier fully). Bounded: flush prunes beyond the newest 500.
CREATE TABLE IF NOT EXISTS write_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms      INTEGER NOT NULL,
    token_tail TEXT NOT NULL,
    label      TEXT,
    method     TEXT NOT NULL,
    path       TEXT NOT NULL
);

-- App-minted per-device ingest tokens (1.7). The single INGEST_TOKEN env
-- secret is shared by every board and poller, so rotating it silently
-- unpairs ALL of them at once — recovery needs physical access to each
-- board's setup key (security review 2026-08-19, finding 4). These are the
-- write-side siblings of guest_tokens: mint one per device ("915 board",
-- "WLL poller"), revoke one without touching the rest. Valid ONLY where
-- the env INGEST_TOKEN is valid (/ingest/custom, discovery) — never as a
-- read or write API credential.
CREATE TABLE IF NOT EXISTS ingest_tokens (
    token        TEXT PRIMARY KEY,
    label        TEXT,
    created_ms   INTEGER,
    last_used_ms INTEGER
);

-- Token auto-upgrade registry (1.7): one per-device assignment per station.
-- A device that authenticates with the SHARED ingest token and sends
-- X-Token-Upgrade is handed a freshly minted per-device token IN THE INGEST
-- RESPONSE — the one channel it already trusts and is already authenticated
-- on. The row remembers the assignment so re-delivery is idempotent (same
-- token every time until adopted, and again if the device loses its NVS and
-- falls back to the shared token). adopted_ms flips when the device first
-- authenticates WITH its assigned token.
CREATE TABLE IF NOT EXISTS ingest_token_assignments (
    mac        TEXT PRIMARY KEY,
    token      TEXT NOT NULL,
    created_ms INTEGER,
    adopted_ms INTEGER
);

-- Alert history (1.7, Doren: "Many times I accidentally swipe away or hit X
-- to clear the notifications ... now I have no idea what notifications I had
-- just gotten"). One row per HANDLED alert, written at the _deliver funnel so
-- every kind lands here — device-down, threshold rules, smart alerts, storm
-- summaries, rain-start nowcasts. Pruned to the newest rows on insert;
-- delivered=0 marks an alert that fired with no willing channel (muted by
-- scope / nothing configured) — it still happened, the app still shows it.
CREATE TABLE IF NOT EXISTS alert_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms     INTEGER NOT NULL,
    kind      TEXT NOT NULL,
    mac       TEXT,
    title     TEXT NOT NULL,
    body      TEXT,
    delivered INTEGER NOT NULL DEFAULT 1
);

-- Daily reference evapotranspiration (2.7, the water balance). One row per
-- station per COMPLETE local day (settings tz), written by app/daily_et.py
-- shortly after midnight or lazily on read. INCHES, API-native. A day with
-- no ET has NO row (absent is not zero; a missing row is retried), so
-- et_in and method are never NULL here. Rows for a day are deleted when
-- that day's readings change (an import, a late delivery, a restore, a
-- rollup rebuild) and recomputed on the next read.
CREATE TABLE IF NOT EXISTS daily_et (
    mac         TEXT NOT NULL,
    day         TEXT NOT NULL,        -- local YYYY-MM-DD
    et_in       REAL NOT NULL,
    method      TEXT NOT NULL,        -- 'penman-monteith' | 'hargreaves'
    computed_ms INTEGER NOT NULL,
    PRIMARY KEY (mac, day)
) WITHOUT ROWID;

-- The station logbook (2.7, app/logbook.py, docs/2.7/LOGBOOK.md): why a
-- chart jumps. source 'user' is typed by a person (backdatable, editable);
-- 'auto' is written by the server beside a calibration or location change,
-- in the same transaction, with `kind` and a JSON `detail` of the change.
-- Values in notes and detail are API-native (°F, inHg, %). Created here
-- on an older database (CREATE IF NOT EXISTS; nothing to backfill),
-- deleted with the device, brought along by a database restore.
CREATE TABLE IF NOT EXISTS logbook (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mac         TEXT NOT NULL,
    ts_ms       INTEGER NOT NULL,
    note        TEXT NOT NULL,
    field       TEXT,                 -- an API field name, or NULL
    source      TEXT NOT NULL,        -- 'user' | 'auto'
    kind        TEXT,                 -- auto: 'calibration' | 'location'
    detail_json TEXT,
    created_ms  INTEGER NOT NULL,
    updated_ms  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logbook_mac_ts ON logbook (mac, ts_ms);
"""


# 2.4 item 5: soil channels 5 to 8, their own list rather than added to
# the 1.9 dict above, because that dict also drives a chunked BACKFILL of
# data_json and these have never ridden data_json under any other name.
# There is nothing to backfill; the column is simply new.
_SOIL_5_8_COLS: dict[str, str] = {
    **{c: "REAL" for c in (
        "soilhum5", "soilhum6", "soilhum7", "soilhum8",
        "soiltemp5f", "soiltemp6f", "soiltemp7f", "soiltemp8f")},
}

# After the DDL on purpose: db.py imports this module at its top and
# binds SCHEMA from it, so whichever of the two is imported first, the
# string exists by the time the other asks for it. Everything else here
# is reached at call time.
from . import db  # noqa: E402
from . import insights as _insights  # noqa: E402
from . import oauth as _oauth  # noqa: E402

log = logging.getLogger("zasder.db")


async def _table_exists(conn, name: str) -> bool:
    row = await (await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,))).fetchone()
    return row is not None


async def _kv_in(conn, key: str) -> str | None:
    """get_kv on an already-open connection (init_db runs inside one)."""
    row = await (await conn.execute(
        "SELECT v FROM server_kv WHERE k = ?", (key,))).fetchone()
    return row[0] if row else None


async def _owe(conn, *marks: tuple[str, str]) -> None:
    """Write the marks that say a fill is owed, and commit them. Called
    BEFORE the first ALTER that makes the fill necessary: each ALTER
    autocommits, so a boot stopped between the two would otherwise leave
    the columns present, no mark, and the fill never run. Creates
    server_kv itself, because a pre-1.5 database only gets it from the
    schema script further down; the DDL is SCHEMA's own."""
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS server_kv (k TEXT PRIMARY KEY, v TEXT)")
    await conn.executemany(
        "INSERT INTO server_kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO NOTHING", marks)
    await conn.commit()


async def init_db(path: str, *, live: bool) -> None:
    """Create or migrate the database at `path`. db.init_db resolves the
    path (its own Settings binding, which the test suite reloads with it)
    and says whether it is the LIVE database: a restore migrates its
    candidate in place before the cutover (R21-02), and the in-memory auth
    caches are refreshed only for the live one, since an upload's tokens
    are not this process's."""
    if live:
        db._ensure_dir()
    async with db.open_connection(path) as conn:
        # WAL lets the constant ingest writes and the chart-history reads run
        # without blocking each other. Under the default rollback journal a
        # multi-second history aggregation holds a lock that stalls ingest for
        # its whole duration. journal_mode persists in the DB header, so this
        # is effectively a one-time switch re-asserted on every boot.
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        # Migrate observations BEFORE the schema script runs, and before the
        # idx_obs_chart probe below — the index lists lightning_last_1hr,
        # so its CREATE must not run until the column exists on a pre-1.6
        # database. (CREATE TABLE IF NOT EXISTS never adds columns, so this
        # ALTER is the only path that reaches an existing database — the
        # alert_prefs lesson.) Fresh databases skip this: the table doesn't
        # exist yet and SCHEMA below creates it with the columns in place.
        cur = await conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'")
        if await cur.fetchone():
            cur = await conn.execute("PRAGMA table_info(observations)")
            existing = {r[1] for r in await cur.fetchall()}
            lightning = [(col, decl) for col, decl in (
                ("lightningcount", "INTEGER"),
                ("lightning_last_1hr", "INTEGER"),
                ("lightning_distance_mi", "REAL"),
            ) if col not in existing]
            if lightning:
                # Completion key (2.0, the colfill pattern), durable BEFORE
                # the first ALTER. Each ALTER autocommits, and the key used
                # to be written after the schema script further down: a
                # boot killed in between left the columns present and no
                # key, so the next boot added nothing and skipped the fill
                # from data_json forever (CodeRabbit, PR #152). A kill
                # after this commit is safe either way: columns missing
                # means the ALTERs run again, columns present means the
                # key runs the fill.
                await _owe(conn, (db.LIGHTNING_BACKFILL_KEY, "1"))
            for col, decl in lightning:
                await conn.execute(
                    f"ALTER TABLE observations ADD COLUMN {col} {decl}")
            # Air quality (1.8, AirGradient). No backfill: these fields
            # never rode data_json before the poller existed.
            for col in ("pm1", "pm25", "pm10", "co2",
                        "tvoc_index", "nox_index"):
                if col not in existing:
                    await conn.execute(
                        f"ALTER TABLE observations ADD COLUMN {col} REAL")
            # 1.9 field survey (batteries, T/H channels, soil, leak, leaf,
            # the two remaining lightning fields). These DID ride
            # data_json (AWN poller rows carry the raw AWN keys), so a
            # backfill is owed — but unlike the bounded lightning one
            # below, this touches battout on essentially every row, and a
            # full-table UPDATE at boot on a multi-GB database is minutes
            # of lock plus a database-sized WAL on a volume that may not
            # have it (the chart-index lesson, v1.8.1). So: columns now,
            # backfill CHUNKED in the background — lifespan drives
            # backfill_extra_columns_chunk() until done.
            # The mark that says so is durable BEFORE the first ALTER, for
            # the lightning key's reason above: written after the schema
            # script, a boot stopped in between left the columns present,
            # no mark, and the fill never run (2.9 pre-release review).
            # JSON trimming refuses to run while it is pending: the
            # backfill reads the very JSON the trim would blank.
            extra = [(col, decl) for col, decl in db._EXTRA_1_9_COLS.items()
                     if col not in existing]
            if extra:
                await _owe(conn, (db.COLFILL_PENDING_KEY, "1"),
                           (db._COLFILL_CURSOR_KEY, "0"))
            for col, decl in extra:
                await conn.execute(
                    f"ALTER TABLE observations ADD COLUMN {col} {decl}")
            # 2.4 item 5. Added on a LIVE database as well as a fresh
            # one: a new index in SCHEMA that only works on an empty
            # database is how the map directory crash-looped on boot
            # ([[map directory outage]]), and a column is the same shape
            # of mistake.
            for col, decl in _SOIL_5_8_COLS.items():
                if col not in existing:
                    await conn.execute(
                        f"ALTER TABLE observations ADD COLUMN {col} {decl}")
        await conn.executescript(SCHEMA)
        # Insights rollup tables (see app/insights.py). Created even when
        # the INSIGHTS flag is off — empty tables cost nothing and let the
        # flag flip on without a schema step.
        if not await _table_exists(conn, "comfort_rollups"):
            # 2.0: comfort_rollups is folded at insert time from here on,
            # but an archive that predates it has years of readings the
            # ledger never saw. Mark the rollups dirty and the boot heal
            # (main.py, after the chart-index task) rebuilds every rollup
            # table from history, the same path feels_* took in 1.9. A
            # fresh database has nothing to fold and stays clean. Marked
            # before the table is created: a table that exists unmarked
            # reads as folded.
            has_obs = await (await conn.execute(
                "SELECT 1 FROM observations LIMIT 1")).fetchone()
            if has_obs:
                await _owe(conn, ("rollups_dirty", str(time.time_ns())))
        await conn.executescript(_insights.SCHEMA)
        # 2.1: a rebuild folds into staging twins and swaps at the end; a
        # process killed mid-rebuild leaves the twins behind. Harmless
        # (the live tables were never touched) but they hold a copy of
        # the ledger's worth of space, so sweep them here.
        await _insights.drop_staging(conn)
        # (The lightning completion key was written before its ALTERs,
        # above; the fill below runs whenever the key is present and
        # clears it in the UPDATE's own transaction.)
        # 2.5.2 (R25-A05): when receipt stamping began. The arrival strip
        # reads readings' own timestamps before this and receipt slots
        # after it, so the first day after the upgrade is not blank.
        await conn.execute(
            "INSERT INTO server_kv (k, v) VALUES ('arrival_rx.since_ms', ?) "
            "ON CONFLICT(k) DO NOTHING", (str(int(time.time() * 1000)),))
        await conn.commit()
        if await _kv_in(conn, db.LIGHTNING_BACKFILL_KEY) is not None:
            # One-time backfill from data_json: the poller captured
            # lightning into the blob before these columns existed
            # (deliberately — the counters are interval-scoped, so a
            # storm that passes unrecorded is gone forever). Without
            # this, every strike stored before the upgrade would be
            # invisible to records/charts even though we hold the data.
            # json_extract of a missing key is NULL and CAST(NULL) is
            # NULL, so rows without a given key stay NULL — absent is
            # not zero. The LIKE bounds the rewrite to rows that carry
            # lightning at all (one full-table read, once, at boot).
            # typeof-gated: SQLite CAST('junk' AS INTEGER) is 0, so an
            # unguarded cast would backfill a non-numeric stored value
            # as a REAL zero-strike reading — a station that never
            # measured lightning would grow a "0" lightning record
            # (CodeRabbit, 2026-08-20; the read path's
            # _normalize_lightning degrades the same junk to None).
            # Runs whenever the key is set — including a boot where the
            # columns already exist because a previous attempt died
            # mid-UPDATE (that UPDATE rolled back; the key did not).
            bf = await conn.execute(
                """
                UPDATE observations SET
                  lightningcount        = CASE WHEN typeof(json_extract(data_json, '$.lightningcount')) IN ('integer','real')
                                               THEN CAST(json_extract(data_json, '$.lightningcount') AS INTEGER) END,
                  lightning_last_1hr    = CASE WHEN typeof(json_extract(data_json, '$.lightning_last_1hr')) IN ('integer','real')
                                               THEN CAST(json_extract(data_json, '$.lightning_last_1hr') AS INTEGER) END,
                  lightning_distance_mi = CASE WHEN typeof(json_extract(data_json, '$.lightning_distance_mi')) IN ('integer','real')
                                               THEN json_extract(data_json, '$.lightning_distance_mi') END
                WHERE data_json LIKE '%"lightning%'
                """)
            if (bf.rowcount or 0) > 0:
                # The backfill rewrote observations, but daily_rollups'
                # lightning_max column stays NULL until a rebuild folds
                # history in — and records() serves long periods from
                # rollups, so an upgraded INSIGHTS install would show
                # "Most Lightning" under Today and under no other period
                # (CODE_REVIEW_R5 R5-14). The flag makes records() fall
                # back to raw until a full rebuild clears it; lifespan
                # kicks that rebuild off in the background. Nonce value
                # (not a constant) — rebuild()'s conditional clear depends
                # on it; see maintenance._mark_rollups_dirty.
                await conn.execute(
                    "INSERT INTO server_kv (k, v) VALUES "
                    "('rollups_dirty', lower(hex(randomblob(8)))) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v")
            # Same transaction as the UPDATE (and the dirty flag): the key
            # clears only if the fill committed.
            await conn.execute("DELETE FROM server_kv WHERE k = ?",
                             (db.LIGHTNING_BACKFILL_KEY,))
            await conn.commit()
        # Migrate older DBs: add any alert_prefs columns the schema gained
        # after the table was first created (SQLite CREATE IF NOT EXISTS
        # won't add columns to an existing table).
        cur = await conn.execute("PRAGMA table_info(alert_prefs)")
        existing = {r[1] for r in await cur.fetchall()}
        for col, decl in (
            ("smtp_host", "TEXT"), ("smtp_port", "INTEGER"),
            ("smtp_username", "TEXT"), ("smtp_password", "TEXT"),
            ("smtp_from", "TEXT"), ("smtp_tls", "INTEGER"), ("smtp_ssl", "INTEGER"),
            ("email_scope", "TEXT"),
            # 1.6 storm summary. Adding these to the CREATE above is not
            # enough: every existing database already HAS alert_prefs, so
            # only this ALTER path reaches them — and without it
            # get_alert_prefs' SELECT raises "no such column" and takes the
            # whole alert system down on upgrade.
            ("storm_summary", "INTEGER"), ("storm_quiet_minutes", "REAL"),
            ("storm_min_total_in", "REAL"),
            # 1.7 rain-start nowcast. Same ALTER-list rule as the storm
            # columns above it: CREATE alone never reaches existing DBs.
            ("rain_start", "INTEGER"),
            # 1.7 storm-summary channel choice (push/email/both).
            ("storm_channels", "TEXT"),
            # 1.8 heat-day Live Activity (opt-in) + its trigger threshold.
            ("heat_day", "INTEGER"), ("heat_day_threshold_f", "REAL"),
            # 1.8 quiet hours + daily digest.
            ("quiet_start_min", "INTEGER"), ("quiet_end_min", "INTEGER"),
            ("digest_hour", "INTEGER"),
            # 2.0 minute past the hour for the morning report.
            ("digest_minute", "INTEGER"),
            # 2.2 outlook report: send time + forecast source.
            ("outlook_hour", "INTEGER"), ("outlook_minute", "INTEGER"),
            ("outlook_source", "TEXT"),
            # 2.6 the outlook's second time.
            ("outlook2_hour", "INTEGER"), ("outlook2_minute", "INTEGER"),
            # 2.2 sky notes.
            ("sky_notes", "INTEGER"), ("sky_good_only", "INTEGER"),
            # 2.3 NWS relay switch (NULL = on, the pre-2.3 behaviour) and
            # the warnings-only filter (NULL = every Severe/Extreme alert).
            ("nws_push", "INTEGER"), ("nws_warnings_only", "INTEGER"),
            # 2.4 item 1: the alert FAMILIES the owner has muted, a JSON
            # list of nws_families keys (NULL/absent = nothing muted, the
            # pre-2.4 behaviour). Stored as the muted set rather than the
            # allowed one so a family added in a later release arrives
            # switched ON, which is the safe side for a weather alert.
            ("nws_families", "TEXT"),
            # 2.4 item 11 (Doren's idea, Volney decided): which palette
            # the report emails wear. NULL = dark, which is what every
            # one of them has always been.
            ("report_theme", "TEXT"),
            # 2.3 storm watch on the lock screen (NULL = on): the Live
            # Activity only ever checked the storm_summary master switch.
            ("storm_live_activity", "INTEGER"),
            # 2.3 item 5: the lightning / wind-ramp / freeze-night cards
            # (NULL = on) and their two trigger thresholds (miles, mph;
            # NULL = the module default).
            ("lightning_live_activity", "INTEGER"),
            ("wind_live_activity", "INTEGER"),
            ("freeze_live_activity", "INTEGER"),
            ("lightning_live_mi", "REAL"), ("wind_live_mph", "REAL"),
            # 2.4: the smart-alert master switch, finally reachable from
            # the app. NULL falls back to the env SMART_ALERTS, which is
            # how every box behaved until now — and since that env
            # defaults to off, the whole 1.8 derived-alert pillar
            # (lightning proximity and its all clear, frost, heat, rapid
            # pressure drop, first frost, battery and sensor-quiet) had
            # never fired for anybody (Doren, 2026-09-21, asking for a
            # feature he already owned).
            ("smart_alerts", "INTEGER"),
            # 2.6: the lightning alert gets its own switch and distance
            # (Volney 10-10: "a lightning alert for a specific distance").
            # NULL switch = follow smart_alerts, which is how it ran from
            # 1.8 to 2.5; NULL distance = any strike the detector hears.
            ("lightning_alert", "INTEGER"), ("lightning_alert_mi", "REAL"),
            # 2.8 (Doren 10-17): the good-sunset heads-up and its threshold
            # (NULL switch = off, NULL threshold = 70%).
            ("sunset_alert", "INTEGER"), ("sunset_threshold", "INTEGER"),
            # 2.8 (Doren 10-18, "push only for outlooks"): which channels
            # carry each scheduled report, 'push' | 'email' | 'both'. NULL
            # = the delivery each one always had, so nobody's reports move
            # until they pick (the storm_channels rule).
            ("digest_channels", "TEXT"), ("outlook_channels", "TEXT"),
            ("sky_channels", "TEXT"),
            # 2.8 (Doren 10-29, "how do I turn off these alerts?"): the
            # smart kinds muted one at a time, a JSON list of
            # alerts.SMART_KINDS keys. The MUTED set, never the allowed
            # one, so a kind added later arrives on (the nws_families rule).
            ("smart_muted", "TEXT"),
        ):
            if col not in existing:
                await conn.execute(f"ALTER TABLE alert_prefs ADD COLUMN {col} {decl}")
        # 2.0: the operator rename column, after devices shipped in 1.0.
        # Same lesson as alert_prefs above: CREATE IF NOT EXISTS never adds
        # a column to an existing table, and a guard here must not be an
        # `assert` (gone under python -O).
        cur = await conn.execute("PRAGMA table_info(devices)")
        existing = {r[1] for r in await cur.fetchall()}
        if "display_name" not in existing:
            await conn.execute("ALTER TABLE devices ADD COLUMN display_name TEXT")
        # 2.4 item 7, on a live database as well as a fresh one.
        if "calibration_json" not in existing:
            await conn.execute(
                "ALTER TABLE devices ADD COLUMN calibration_json TEXT")
        # 2.6 (plan item 5, R25-A06): each archived forecast run names the
        # sky it was fetched for, so a server whose forecast station moved
        # or changed scores only the runs made for the sky it has now.
        cur = await conn.execute("PRAGMA table_info(forecast_snapshots)")
        existing = {r[1] for r in await cur.fetchall()}
        for col in ("lat", "lon"):           # a literal pair, the whitelist
            if col not in existing:
                await conn.execute(f"ALTER TABLE forecast_snapshots ADD COLUMN {col} REAL")
        # 1.8: update-token discriminator, after the table shipped in 1.7.
        cur = await conn.execute("PRAGMA table_info(live_activity_tokens)")
        existing = {r[1] for r in await cur.fetchall()}
        if "activity" not in existing:
            await conn.execute(
                "ALTER TABLE live_activity_tokens ADD COLUMN activity TEXT")
        # 2.8: the station an update token's card belongs to, so one
        # station's update or end no longer reaches every station's card
        # (Doren's Davis and Tempest freeze cards both showed the Tempest).
        if "mac" not in existing:
            await conn.execute(
                "ALTER TABLE live_activity_tokens ADD COLUMN mac TEXT")
        # 1.8 per-rule urgency + severity riding the alert history.
        cur = await conn.execute("PRAGMA table_info(alert_rules)")
        existing = {r[1] for r in await cur.fetchall()}
        if "severity" not in existing:
            await conn.execute(
                "ALTER TABLE alert_rules ADD COLUMN severity TEXT")
        # 2.3 (Doren's mower): a note the owner types, appended to the push.
        if "note" not in existing:
            await conn.execute(
                "ALTER TABLE alert_rules ADD COLUMN note TEXT")
        # 2.9 (Doren's mower rules): a season, two "MM-DD" days that
        # repeat every year. NULL = all year.
        if "season_start" not in existing:
            await conn.execute(
                "ALTER TABLE alert_rules ADD COLUMN season_start TEXT")
        if "season_end" not in existing:
            await conn.execute(
                "ALTER TABLE alert_rules ADD COLUMN season_end TEXT")
        cur = await conn.execute("PRAGMA table_info(alert_log)")
        existing = {r[1] for r in await cur.fetchall()}
        if "severity" not in existing:
            await conn.execute(
                "ALTER TABLE alert_log ADD COLUMN severity TEXT")
        # 2.6 (addendum review A26-05): which threshold rule a "rule" row
        # is, so the Mac's catch-up pairs it with the rule exactly instead
        # of by its title. NULL for every other kind and for older rows.
        if "rule_id" not in existing:
            await conn.execute(
                "ALTER TABLE alert_log ADD COLUMN rule_id INTEGER")
        # 2.7 (follow-up review F27-07): the stored report a report alert
        # announced (a morning report, outlook, storm summary, sky note),
        # so a tap opens that report instead of guessing by timestamp.
        # NULL for every other kind, for a report that could not be
        # stored, and for older rows.
        if "report_id" not in existing:
            await conn.execute(
                "ALTER TABLE alert_log ADD COLUMN report_id INTEGER")
        # Same migration for device_alert_prefs: storm_summary (1.7 per-
        # station mute) came after the table shipped in 1.4. NULL = on.
        cur = await conn.execute("PRAGMA table_info(device_alert_prefs)")
        existing = {r[1] for r in await cur.fetchall()}
        if "storm_summary" not in existing:
            await conn.execute(
                "ALTER TABLE device_alert_prefs ADD COLUMN storm_summary INTEGER")
        # Same migration for alert_rule_state: the re-arm dwell clock (1.7)
        # came after the table shipped in 1.6. NULL = no clearance being
        # timed, which is exactly the pre-dwell behavior until a rule next
        # clears.
        cur = await conn.execute("PRAGMA table_info(alert_rule_state)")
        existing = {r[1] for r in await cur.fetchall()}
        if "clear_since_ms" not in existing:
            await conn.execute(
                "ALTER TABLE alert_rule_state ADD COLUMN clear_since_ms INTEGER")
        # Same migration for daily_rollups: lightning_max came after the
        # table shipped (1.6). Existing days read NULL (= "no data") until a
        # rebuild folds history in — never 0, a station with no detector
        # must stay absent from lightning records.
        # 2.2 widened the list (sums for means, the air-monitor pair,
        # indoor temperature); insights.ROLLUP_LATE_COLUMNS is the one
        # place they are named. Adding any marks the rollups dirty so
        # the lifespan rebuild folds history in (same nonce rule as the
        # backfill above).
        cur = await conn.execute("PRAGMA table_info(daily_rollups)")
        existing = {r[1] for r in await cur.fetchall()}
        late = [(col, decl) for col, decl in _insights.ROLLUP_LATE_COLUMNS
                if col not in existing]
        if late and existing:
            await conn.execute(
                "INSERT INTO server_kv (k, v) VALUES "
                "('rollups_dirty', lower(hex(randomblob(8)))) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v")
            # Durable before the first ALTER, like every mark of its kind.
            await conn.commit()
        for col, decl in late:
            await conn.execute(
                f"ALTER TABLE daily_rollups ADD COLUMN {col} {decl}")
        # 2.3 (R23): the fold's RULES have a version too. A ledger folded
        # under an older rule (the rate gate on yearly_rise) is marked
        # dirty ONCE so the lifespan rebuild re-folds history; a fresh
        # database has nothing to re-fold and just records the version.
        cur = await conn.execute("SELECT v FROM server_kv WHERE k = ?",
                               (_insights.ROLLUP_FOLD_VERSION_KEY,))
        ver_row = await cur.fetchone()
        if (ver_row[0] if ver_row else None) != str(_insights.ROLLUP_FOLD_VERSION):
            has_rollups = await (await conn.execute(
                "SELECT 1 FROM daily_rollups LIMIT 1")).fetchone()
            if has_rollups:
                await conn.execute(
                    "INSERT INTO server_kv (k, v) VALUES "
                    "('rollups_dirty', lower(hex(randomblob(8)))) "
                    "ON CONFLICT(k) DO UPDATE SET v = excluded.v")
            await conn.execute(
                "INSERT INTO server_kv (k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (_insights.ROLLUP_FOLD_VERSION_KEY, str(_insights.ROLLUP_FOLD_VERSION)))
        # Same migration for hour_rollups: feels_* came after the table
        # shipped. Existing rows get 0/0 (= "no data"), so the feels-like
        # diurnal grid stays empty until a rebuild folds history in.
        cur = await conn.execute("PRAGMA table_info(hour_rollups)")
        existing = {r[1] for r in await cur.fetchall()}
        for col, decl in (
            ("feels_sum", "REAL NOT NULL DEFAULT 0"),
            ("feels_n", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in existing:
                await conn.execute(f"ALTER TABLE hour_rollups ADD COLUMN {col} {decl}")
        # 2.1: the OAuth tables gained three columns after they first
        # shipped (approval, consumed-refresh marking, the audience). The
        # list lives with the module that owns the tables; it is applied
        # here at boot like every other ALTER, so a table created by an
        # earlier 2.1 build is current before the first request.
        for _t, _c, _d in _oauth._LATE_COLUMNS:
            cur = await conn.execute(f"PRAGMA table_info({_t})")
            if _c not in {r[1] for r in await cur.fetchall()}:
                await conn.execute(f"ALTER TABLE {_t} ADD COLUMN {_c} {_d}")
        # Same migration for wu_station_map: the 1.5 live-upload columns came
        # after the table shipped in 1.4. NULL upload_key / upload_enabled read
        # as "forwarding not configured", so existing associations keep their
        # import-only behavior.
        cur = await conn.execute("PRAGMA table_info(wu_station_map)")
        existing = {r[1] for r in await cur.fetchall()}
        for col, decl in (
            ("upload_key", "TEXT"),
            ("upload_enabled", "INTEGER"),
        ):
            if col not in existing:
                await conn.execute(f"ALTER TABLE wu_station_map ADD COLUMN {col} {decl}")
        # Same migration for guest_tokens: last_used_ms came after the table
        # shipped in 1.6. Existing shares read NULL = "never used" until
        # they next authenticate (absent is not zero — no epoch-0 stamps).
        cur = await conn.execute("PRAGMA table_info(guest_tokens)")
        existing = {r[1] for r in await cur.fetchall()}
        if "last_used_ms" not in existing:
            await conn.execute(
                "ALTER TABLE guest_tokens ADD COLUMN last_used_ms INTEGER")
        # 1.9 write-share links: the second tier. Existing rows read the
        # DEFAULT 0 = read-only — an upgrade must never widen a token the
        # owner minted as read-only.
        if "can_write" not in existing:
            await conn.execute(
                "ALTER TABLE guest_tokens ADD COLUMN "
                "can_write INTEGER NOT NULL DEFAULT 0")
        # Same migration for storm_history: the 2.0 storm-close capture
        # columns came after the table shipped in 1.9. Five plain ALTERs on
        # a table that holds at most 50 rows per station — SQLite's ADD
        # COLUMN rewrites no data and takes no table lock worth the name,
        # so this is safe at boot on an archive of any size (unlike the
        # 1.9 observations backfill two hundred lines up, which had to be
        # chunked for exactly that reason).
        cur = await conn.execute("PRAGMA table_info(storm_history)")
        existing = {r[1] for r in await cur.fetchall()}
        capture = [(col, decl) for col, decl in (
            ("pre_tempf", "REAL"), ("post_tempf", "REAL"),
            ("temp_drop_f", "REAL"), ("pressure_change_inhg", "REAL"),
            ("dew_change_f", "REAL")) if col not in existing]
        if capture:
            # Completion key, same shape as the lightning one above: the
            # ALTERs autocommit, the backfill is a separate pass that a
            # kill would otherwise skip forever on the next boot. Before
            # the first ALTER, so there is no moment without it.
            await _owe(conn, (db.STORM_CAPTURE_BACKFILL_KEY, "1"))
        for col, decl in capture:
            await conn.execute(
                f"ALTER TABLE storm_history ADD COLUMN {col} {decl}")
        if await _kv_in(conn, db.STORM_CAPTURE_BACKFILL_KEY) is not None:
            await db._backfill_storm_capture(conn)
            await conn.execute("DELETE FROM server_kv WHERE k = ?",
                             (db.STORM_CAPTURE_BACKFILL_KEY,))
            await conn.commit()
        await db._probe_chart_index(conn, live=live)
        await conn.commit()

        # 2.8.1: an Android build from mid-October 2026 registered its FCM
        # token without a platform and the column default filed it as
        # 'ios'. The hosted relay refused every batch that carried one, so
        # no iPhone on that server got a push. Re-file them as Android
        # (FCM delivers them where it is configured; elsewhere they are
        # skipped, never sent to Apple). Idempotent, and a handful of rows.
        relabeled = await db._relabel_fcm_push_tokens(conn)
        if relabeled:
            log.info("re-filed %d FCM push token(s) stored as iOS", relabeled)

        await db._probe_math_funcs(conn)

    # Load app-minted share tokens into the auth cache. Here rather than in
    # the lifespan hook so every entry point that prepares the DB (app boot,
    # tests, maintenance scripts) gets a coherent auth view.
    if live:
        await db.refresh_guest_token_cache()
        await db.refresh_ingest_token_cache()
        await db.refresh_ingest_assignment_cache()
