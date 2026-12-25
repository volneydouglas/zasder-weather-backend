# Zasder Weather (backend)

[![Release](https://img.shields.io/github/v/release/volneydouglas/zasder-weather-backend?label=release)](https://github.com/volneydouglas/zasder-weather-backend/releases)
[![Changelog](https://img.shields.io/badge/changelog-md-blue)](CHANGELOG.md)

Self-hosted weather-station backend. Pulls data from any combination of
**AmbientWeather cloud**, **Davis WeatherLink cloud or LAN**, **WeatherFlow
Tempest cloud**, or direct **433/915 MHz RF capture** (LilyGO ESP32+SX1276),
stores it in SQLite, and exposes a small HTTP API that a
[companion iOS app](https://zasder.com/weather) reads.

Built because [MyAcurite](https://www.acurite.com/) was killed by AcuRite in
2026 and Davis's WeatherLink Console is a paid cloud lock-in. Owning your
own backend means the data is yours, the dashboard is yours, the app keeps
working when vendors change their minds.

**Not sure what you need?** The
**[install planner](https://zasder.com/weather-helper)** asks what hardware
you have and what you want, then prints a tailored, difficulty-tagged
checklist — which LilyGO board(s) to buy, the exact commands to run, and a
ready-to-paste `setup-fly.sh` one-liner. It runs entirely in your browser
(no login, nothing stored on a server). It also has a **device finder** —
search your station by brand/model (AcuRite, LaCrosse, Oregon Scientific,
Ecowitt, Davis, …) to see how it's supported and what to buy.

If you want LLM-assisted setup (Claude Code, Cursor, Aider, etc.), read
**[AGENTS.md](AGENTS.md)** — the same setup story written for an AI agent.

## What you need

Pick **one or more** of these ingest paths. They all coexist — data shows up
as separate device rows in the iOS app.

| Path | Hardware needed | Data quality | Notes |
|---|---|---|---|
| **A. AmbientWeather cloud** | An AmbientWeather-registered station (WS-2000, WS-2902, etc.) | 60s cadence | Easiest if you already have one. Cloud-only — at the mercy of AWN's API. |
| **B. Davis WeatherLink cloud** | Davis Vantage Vue / Pro 2 + WeatherLink Console (any) | 1–5 min cadence (subscription-tier dependent) | Davis VP2 + 6313 Console works only via cloud — the new console doesn't broadcast in the legacy unencrypted protocol. |
| **C. LilyGO 433 MHz** | LilyGO T3 LoRa32 V1.6.1 board (~$20), AcuRite Atlas — or any 433 MHz OOK station via **discovery mode** | ~16s real-time | Captures AcuRite Atlas first-class; `forward_all=1` additionally posts any decoded 433 MHz weather station (LaCrosse, Oregon Scientific, AcuRite towers/5-in-1, Auriol, TFA, … ~180 protocols). |
| **D. LilyGO 915 MHz** | Second LilyGO board, Fine Offset / AmbientWeather WS-2000 outdoor + WH32B indoor — or other 915 MHz FSK stations via **discovery mode** | ~16s real-time | Captures Fineoffset family (FSK) first-class; merges WH32B indoor data into the outdoor station's tile grid. |
| **E. Davis WeatherLink Live LAN** | A WLL gateway + any always-on LAN host (Pi, Mac, NAS) | ~2s freshness | The better Davis path when the WLL and a small host share a LAN — no API key, no cloud round-trip. |
| **F. WeatherFlow Tempest cloud** | A Tempest station (no extra hardware) | 60s cadence | Free personal access token from tempestwx.com. Also configurable from the app: Settings → Integrations. |
| **G. Ecowitt gateway LAN** | Any Ecowitt gateway/console (GW1000–GW3000, HP2551-class) | 16s+ | The gateway POSTs its "Customized" upload straight to the backend — no vendor cloud, no extra hardware. HTTP-only firmware: direct against local Docker; a cloud backend needs a small LAN forwarder. |
| **H. WeeWX bridge** | A station already running under WeeWX (70+ families) | your archive interval | One extension forwards every archive record; WeeWX keeps doing everything it does today. |
| **I. Ecowitt cloud** | Any Ecowitt gateway already uploading to ecowitt.net | 60s cadence | Two free keys from your ecowitt.net profile. For an HTTPS-only backend (Fly) with no LAN forwarder; on a LAN backend prefer Path G. Also configurable from the app: Settings → Integrations. |

Board to buy for C/D: **LilyGO T3 LoRa32 V1.6.1** from the
[official LilyGO store](https://lilygo.cc/products/lora3) — variant
**"LILYGO 433MHz [Q134]"** for path C, **"Paxcounter 915MHz [Q211]"** for
path D. (Not an affiliate link; buy anywhere — just match the model and
frequency. The firmware it ships with doesn't matter, you'll flash this
repo's.)

Two deployment modes for the backend itself:

- **Cloud (Fly.io)** — recommended, and the only *supported* way to reach
  your data off your LAN. About $3.85/month (512 MB of memory and a 1 GB
  volume), works anywhere you have internet.
- **Local Docker** — runs on any always-on Linux/macOS box. LAN-only:
  exposing it to the internet (port-forward, tunnel, reverse proxy) is on
  you. Good for "I want all my data on-premise."

The iOS app ([app page](https://zasder.com/weather)) is distributed separately and connects to whichever backend URL you give it — and since app version 1.9 it can also **create the whole backend for you** (first option below).

## Quickstart: Fly.io (5 minutes)

### Easiest: straight from the iPhone or Mac app — no computer setup at all

The app has a **Guided Setup** that does everything on this page for you
(app 1.9+ on iOS, 1.7+ on the Mac):

1. Install [Zasder Weather](https://zasder.com/weather) from the App Store.
2. In the app, choose **Set up a new server**.
3. Create a free [Fly.io](https://fly.io) account (a card is required for
   their billing), open **Tokens** in the Fly dashboard, create an **org
   token**, and paste it into the app.
4. The app creates the server, storage, and secrets, deploys the backend,
   connects itself, and walks you through adding your stations.

You never touch a terminal, and the server still runs under **your** Fly
account — you own it and your data outright. The clone-and-script paths
below do exactly the same thing and remain fully supported; they're the
way to go if you're setting up from a Linux box, want local Docker, or
just prefer a shell.

### On a Mac: no Terminal required

If you'd rather not use the Terminal at all, you don't have to:

1. Click the green **Code** button at the top of this page →
   **Download ZIP**.
2. Double-click the downloaded ZIP to unpack it.
3. Inside the folder, **double-click `Zasder Weather Setup.command`**.

macOS will likely say the file is *"from an unidentified developer."* That's
expected for a script downloaded from the internet — **right-click the file
and choose Open** instead, then confirm. You only do this once.

It installs the Fly.io tool, signs you in through your browser, creates your
server, and offers to connect a Davis WeatherLink Live at the end. It asks
questions along the way — **type short answers and press return**; don't
paste commands into them.

### Or with the Terminal

```sh
# 1. Install Fly CLI
brew install flyctl
fly auth signup     # or `fly auth login`

# 2. Clone + run the path-based setup
git clone https://github.com/volneydouglas/zasder-weather-backend.git
cd zasder-weather-backend
./bin/setup-fly.sh
```

> **Paste these one line at a time**, waiting for each to finish. Lines
> starting with `#` are comments — they explain the step and do nothing if
> you paste them, so you can skip them.
>
> Once `./bin/setup-fly.sh` is running it starts **asking you questions**
> (app name, region, which stations you have). At those prompts, *type your
> answer and press return* — don't paste the next command from this page.
> Pasting a command into a question is the single most common way this goes
> wrong.

`setup-fly.sh` asks **which sources you want first** (AmbientWeather / Davis
/ Tempest / LilyGO), then only prompts for what those paths need. It generates your
tokens, creates the app + volume + secrets, deploys, and at the end prints —
**and saves to `zasder-install-summary.txt`** — the exact next steps for
each path you chose (iOS token, LilyGO provision commands, verify curls).

That summary file is written **inside the `zasder-weather-backend` folder you
just cloned**, so from that folder you can open it with:

```sh
open zasder-install-summary.txt      # macOS
cat zasder-install-summary.txt       # Linux
```

Terminal scrollback gets lost; the summary file doesn't. If you ever lose it,
`./bin/setup-fly.sh --print-tokens` reads your tokens back off the running app.

When it finishes you'll have a live backend at `https://<app>.fly.dev/`. The
status page at `/` proves it's running. Point the iOS app at that URL + the
printed `API_TOKEN` and you're done.

Stuck? Run the health checklist:

```sh
./bin/doctor.sh        # fly auth, /healthz, both tokens, volume, pollers, recent data
```

## Quickstart: local Docker

```sh
git clone https://github.com/volneydouglas/zasder-weather-backend.git
cd zasder-weather-backend
./bin/setup-local.sh   # generates tokens, asks sources + TZ, writes .env, starts the stack
```

`setup-local.sh` is the LAN counterpart to `setup-fly.sh` — same source
checklist, but it writes `.env` and runs `docker compose up -d` for you.
(Prefer to do it by hand? `cp .env.example .env`, fill `API_TOKEN` +
`INGEST_TOKEN`, then `docker compose up -d`.)

The backend listens on `http://localhost:8080/`. The iOS app needs to reach
it on your LAN — point the app at `http://<your-host-ip>:8080` and the same
`API_TOKEN` from `.env`.

> **LilyGO boards require an HTTPS backend URL.** The firmware is TLS-only
> (it always uses `WiFiClientSecure`), so a plain-`http://…:8080` local-Docker
> backend will provision fine but **never receive LilyGO data** — the POSTs
> silently fail. To use Paths C/D, either deploy to Fly.io (automatic HTTPS)
> or put a TLS-terminating reverse proxy in front of local Docker and provision
> the board with that `https://` URL.

## Path A — AmbientWeather cloud poller

Add to `.env` (or as Fly secrets):

```sh
AW_APPLICATION_KEY=<from https://ambientweather.net/account>
AW_API_KEY=<same page>
POLL_INTERVAL_SECONDS=60
```

Restart. The backend polls every 60s and stores each station's most recent
reading as a device row.

## Path B — Davis WeatherLink cloud poller

> **Have a WeatherLink Live (WLL) gateway on the same LAN as a Raspberry
> Pi?** [Path E below](#path-e--davis-weatherlink-live-lan-local-poller)
> is the better option: ~6× fresher data, no API key, no cloud round-trip.
> Use Path B (cloud) only if your WLL isn't reachable from a host that can
> POST to this backend.


1. Sign in at https://www.weatherlink.com/account
2. **Scroll to the bottom-left** of the Account page — there's a section
   labeled **"API Key v2"** (Davis tucks it below the fold; that's why most
   people can't find it). Click **Generate v2 Key**.
3. Copy the **API Key** and **API Secret** (Secret is shown ONCE).
4. Find your station ID:
   ```sh
   curl -H "X-Api-Secret: <SECRET>" \
     "https://api.weatherlink.com/v2/stations?api-key=<KEY>"
   ```
   `station_id` is in the response.
5. Add to `.env`:
   ```sh
   WEATHERLINK_API_KEY=...
   WEATHERLINK_API_SECRET=...
   WEATHERLINK_STATION_ID=...
   WEATHERLINK_NAME=Davis Vantage Pro2 (Cloud)
   WEATHERLINK_LOCATION=Your City
   # If your ISS was installed mid-year and the cloud's yearly_rainin starts at 0:
   WEATHERLINK_YEARLY_RAIN_BASELINE_IN=0
   ```

Restart. Free WeatherLink tier exposes 5-minute current-conditions; Pro+
gives 1-minute. Both work; adjust `WEATHERLINK_POLL_INTERVAL_SECONDS`
(default 60) to match your tier.

## Paths C + D — LilyGO ESP32 SDR direct

These give real-time RF capture without going through any vendor cloud. One
LilyGO board per band (one for 433 MHz Atlas, one for 915 MHz Fineoffset).

> **The backend URL you provision must be HTTPS.** The firmware is TLS-only,
> so a plain-HTTP local-Docker backend (`http://<host-ip>:8080`) will NOT
> receive LilyGO data even though provisioning appears to succeed. Use Fly.io
> (auto HTTPS) or front local Docker with a TLS-terminating reverse proxy.

See **[lilygo-relay/README.md](lilygo-relay/README.md)** for hardware, flashing,
provisioning, and field-tested gotchas. Short version:

```sh
brew install platformio
cd lilygo-relay
pio run -e t3_v161_433 -t upload    # for the 433 board
# or
pio run -e t3_v161_915 -t upload    # for the 915 board
```

After flashing, the board comes up as a `ZasderLilyGO` Wi-Fi access point
(WPA2 password `zasder-setup`). Join it from a phone, fill in your home
Wi-Fi creds, save. Then point it at
your backend. Set the two values once and reuse them so you don't fat-finger
the token (the board also advertises mDNS as `zasder-lilygo-XXXX.local`,
where `XXXX` is the last 2 bytes of its MAC):

```sh
export BACKEND_URL="https://your-app.fly.dev"
export INGEST_TOKEN="paste-token-here"      # from zasder-install-summary.txt

curl -X POST "http://zasder-lilygo-1234.local/provision" \
  --data-urlencode "backend_url=$BACKEND_URL" \
  --data-urlencode "ingest_token=$INGEST_TOKEN"
```

Data starts flowing in within seconds. `--data-urlencode` is safer than
plain `-d` because tokens and URLs can contain characters `-d` would mangle.

### Discovery mode — stations beyond Atlas/Fineoffset

Out of the box a board posts only the first-class models (Atlas on 433,
Fineoffset family on 915) and drops everything else it decodes. Flip on
**discovery mode** to forward *any* decoded weather station — the firmware
bundles the full rtl_433 decoder set (~180 protocols at 433 MHz OOK:
LaCrosse, Oregon Scientific, AcuRite 5-in-1/towers/986, Ambient F007TH,
Auriol, TFA, Nexus/Prologue, …):

```sh
curl -X POST "http://zasder-lilygo-1234.local/provision" \
  --data-urlencode "forward_all=1"     # add current_token=... once provisioned
```

- Each discovered station shows up as its own device row named
  `<Model> <id>` (e.g. `LaCrosse-TX141THBv2 3404534`) — hide any
  neighbors' sensors you don't want in the iOS app.
- Non-weather transmissions (garage doors, TPMS, smoke detectors) are
  filtered out automatically — only packets carrying temp/humidity/wind/
  rain/UV/pressure fields are forwarded.
- Turn it back off with `forward_all=0`; the flag persists across reboots
  and shows in `GET /status`.
- New hardware support arrives with rtl_433 itself — e.g. the AcuRite
  Optimus will flow through as soon as
  [merbanan/rtl_433#3444](https://github.com/merbanan/rtl_433/issues/3444)
  lands a decoder, no firmware change needed here.

Search your exact station in the
[planner's device finder](https://zasder.com/weather-helper) to see which
band/board it needs.

## Path F — WeatherFlow Tempest cloud poller

Add to `.env` (or as Fly secrets):

```sh
TEMPEST_TOKEN=<personal access token from https://tempestwx.com/settings/tokens>
TEMPEST_STATION_ID=<the number in your station's URL on that site>
```

Restart. The backend polls every 60s (`TEMPEST_POLL_INTERVAL_SECONDS` to
change), converts the metric REST payload to API-native units, and captures
lightning (strike counts + nearest-strike distance) alongside the usual
readings. `TEMPEST_NAME` overrides the station's display name.

No terminal? The app can configure this instead: **Settings →
Integrations → WeatherFlow Tempest** — app-stored values win over these
env values.

## Path G — Ecowitt gateway (LAN, direct — no relay needed)

Every Ecowitt gateway and console (GW1000 through GW3000, HP2551-class
displays) can POST its readings straight to your backend — no vendor
cloud, no extra hardware, nothing to install. In the WSView Plus app (or
the gateway's web UI): **… → Customized**, then set

- **Protocol**: Ecowitt
- **Server / IP**: your backend's LAN hostname or IP (no `http://`)
- **Path**: `/ingest/ecowitt?token=<your INGEST_TOKEN>`
- **Port**: 8080 (the docker-compose default), **Upload interval**: 16s
  or higher

**The gateway speaks plain HTTP only — it cannot do TLS.** That means
this path works directly against a backend on your own network (the
docker-compose setup above), but NOT against an HTTPS-only host like a
Fly deploy: pointed at port 443 every upload fails silently, and port 80
just gets a redirect the firmware won't follow. For a cloud-hosted
backend, run any small TLS-terminating forwarder on the LAN and aim the
gateway at it — a one-line Caddyfile does it:

```
:8081
reverse_proxy https://your-app.fly.dev {
	header_up Host your-app.fly.dev
}
```

The token rides the path because Ecowitt firmware cannot send HTTP
headers — treat that URL like the credential it contains, and remember
the gateway→backend hop is cleartext on your LAN. Readings
arrive in US-native units (the storage convention, no conversion loss),
per-sensor battery flags are normalized into the health watcher, and on
dual-rain stations (say a WS90's haptic sensor plus a WH40 tipping
gauge) the tipping gauge wins wherever both report — haptic rain
phantom-tips when the mast gets bumped.

## Path I — Ecowitt cloud poller

The same gateway, through the vendor cloud instead of your LAN. Every
Ecowitt gateway already uploads to ecowitt.net; this path polls that
account from wherever the backend runs, so it works against an
HTTPS-only host (a Fly deploy) with no forwarder on your network.
**On a LAN backend, Path G is still the better door**: 16 s cadence, no
vendor cloud in the loop. Pick one path per gateway. A gateway on both
appears twice, because the local path keys the device by a synthetic
`EC:EC:…` address (the gateway never sends its MAC) and this one by the
real MAC from the cloud.

Keys: sign in at [ecowitt.net](https://www.ecowitt.net), open your
profile (the site calls it the Private Center) and generate an
**Application Key** and an **API Key**. Then add to `.env` (or as Fly
secrets):

```sh
ECOWITT_APP_KEY=<application key>
ECOWITT_API_KEY=<API key>
```

Restart. The backend lists every weather station on the account and
polls each one every 60 s (`ECOWITT_POLL_INTERVAL_SECONDS` to change;
the station itself only uploads once a minute). Readings arrive in
US-native units on request (°F, mph, inHg, inches, W/m²) and are stored
unconverted; per-sensor batteries, the extra T/H, soil, leaf and leak
channels, and the lightning sensor's nearest strike all come through
exactly as on Path G, including the tipping-gauge-over-haptic rain rule
on dual-rain stations. On first start the poller also backfills the
last 24 hours at 5-minute resolution from the cloud's history.

Optional: `ECOWITT_MACS=88:F1:55:05:D1:63,…` polls only those stations
on an account with several; `ECOWITT_NAME` overrides the display name
when exactly one station is polled.

No terminal? The app can configure this instead: **Settings →
Integrations → Ecowitt Cloud** — app-stored values win over these env
values, and the save runs a live check of the keys.

## Path J — Govee CO₂ monitor (cloud)

Have a [GoveeLife Smart CO₂ Monitor](https://us.govee.com/) (H5140) or
one of its air-quality siblings? It only talks to Govee's cloud, so the
backend polls Govee's Platform API for it: CO₂ (the H5140 carries a
Sensirion SCD4x, the same NDIR family as an AirGradient), temperature
and humidity, and PM2.5 on the models that have it. Only Wi-Fi Govee
devices are visible to the API; a Bluetooth-only unit will not be
listed.

Key: in the Govee Home app open **Profile → About Us → Apply for API
Key**; it arrives by email. Then add to `.env` (or as a Fly secret):

```sh
GOVEE_API_KEY=<key>
```

Restart. The backend lists the account's air monitors and polls each
one every 60 s (`GOVEE_POLL_INTERVAL_SECONDS` to change; Govee allows
30 state reads a minute per device and 10,000 requests a day per
account, and the cloud value lags the display by a minute or two).
Each monitor becomes its own device on a synthetic `5D:5D:08:…`
address and gets the air card (CO₂ hero when there is no particle
sensor), never the weather-station machinery. Temperature from the
H5140 arrives in °F unlabelled and is stored as such; a device whose
listing declares Celsius is converted.

Optional: `GOVEE_DEVICES=12:BC:AC:27:6E:02:6C:7C,…` polls only those
device ids on an account with several; `GOVEE_NAME` overrides the
display name when exactly one monitor is polled.

No terminal? **Settings → Integrations → Govee** in the app; app-stored
values win over these env values, and the save runs a live check of
the key.

## Path H — already running WeeWX? Bridge it over

If WeeWX already runs your station — any of its 70+ supported station
families — one small extension sends every archive record to your backend
too. WeeWX keeps doing everything it does today.

```sh
weectl extension install /path/to/weewx-bridge   # WeeWX 5
```

Then set `server_url` and `ingest_token` under `[StdRESTful] [[Zasder]]`
in `weewx.conf` and restart WeeWX. Full details in
**[weewx-bridge/README.md](weewx-bridge/README.md)**.

## Path E — Davis WeatherLink LIVE (LAN, local poller)

If your Davis station has a **WeatherLink Live** gateway (the small box that
plugs into your router), a tiny poller on the same LAN can serve fresh
sensor data every few seconds — *much* faster than the 60-second cloud
poll, with no API key and no internet round-trip. The poller runs on any
always-on machine on the same network as the WeatherLink Live — a Raspberry
Pi, a Mac, a NAS — and POSTs to your backend's `/ingest/custom`. The backend
itself needs no extra configuration.

See **[wll-poller/README.md](wll-poller/README.md)** for the full install.

**On a Mac** — no Docker and no file editing; it asks three questions and
sets itself to start automatically at login:

```sh
cd wll-poller
bash bin/setup-macos.sh
```

**With Docker** — Raspberry Pi, Linux, or a Mac running Docker:

```sh
cd wll-poller
cp .env.example .env

# Now open .env in a text editor and fill in these four values:
#   WLL_HOST, BACKEND_URL, INGEST_TOKEN, WLL_DEVICE_NAME
open -e .env     # macOS — opens TextEdit; edit, then save with Cmd-S
# nano .env      # Raspberry Pi / Linux — edit, then Ctrl-O, Enter, Ctrl-X

docker compose up -d --build
docker logs -f wll-poller
```

Your `INGEST_TOKEN` is in the `zasder-install-summary.txt` file the installer
wrote into the folder you cloned. If you can't find it:

```sh
open "$(find ~ -name zasder-install-summary.txt -maxdepth 6 2>/dev/null | head -1)"
```

If you previously ran Path B (cloud) for the same Davis, point
`WLL_DEVICE_MAC` at the cloud poller's MAC (default
`5D:5D:05:00:00:01` already matches) so both feeds land on one device row
— WLL wins by recency on every read. Then you can disable Path B:

```sh
fly secrets unset -a <app> \
  WEATHERLINK_API_KEY WEATHERLINK_API_SECRET WEATHERLINK_STATION_ID \
  WEATHERLINK_YEARLY_RAIN_BASELINE_IN WEATHERLINK_NAME WEATHERLINK_LOCATION \
  WEATHERLINK_POLL_INTERVAL_SECONDS
```

(`WEATHERLINK_YEARLY_RAIN_BASELINE_IN` applies only to the Path B cloud
poller. The WLL local path and LilyGO boards post lifetime counters raw.)

### A note on yearly rain (LilyGO + WLL)

LilyGO boards (and WLL local) POST the sensor's **raw lifetime rain
counter**, and that's fine: daily/weekly/monthly/yearly rain shown in the
app is computed from the *changes* in that counter over stored history,
not from its absolute value, so no calibration is needed. The old
`INGEST_YEARLY_RAIN_OFFSETS` mechanism was removed in v1.3.2 (it could
corrupt rain history) — if an old config still sets it, it is ignored;
remove it.

## Device-down email alerts (optional)

The backend can email you when a device that was reporting goes quiet —
an SDR board that hangs, a dead sensor battery, an expired cloud key. It
watches every device, baselines each on first sight (so it won't nag about
ones that were already gone), alerts on the OK→stale transition, and sends
a recovery note when data resumes.

Set the SMTP transport as secrets — easiest is a Gmail **App Password**.
Piped through `fly secrets import`, the way `bin/setup-fly.sh` does it, so
the password never lands in your shell history or the process list:

```bash
read -rsp 'SMTP app password: ' SMTP_PASSWORD; echo
printf '%s\n' \
  ALERT_EMAIL_TO=you@example.com \
  SMTP_HOST=smtp.gmail.com SMTP_PORT=587 \
  SMTP_USERNAME=you@gmail.com "SMTP_PASSWORD=$SMTP_PASSWORD" \
  | fly secrets import -a <app>
```

Tune how long offline counts as "down" per device (SDRs tight, cloud feeds
looser) with `ALERT_STALE_MINUTES` + the per-MAC `ALERT_STALE_MINUTES_BY_MAC`
map (set a MAC to `0` to stop watching it). A cloud poller that keeps
failing for `SOURCE_ALERT_MINUTES` (default 60) raises one alert that names
the vendor and whether it is their outage, a rejected key, a rate limit, or
a storing error here; the app shows the same verdict on the station. See
`.env.example` for all knobs.

Everything except the SMTP password can also be managed from the **iOS app**
(Settings → Notifications) via the `/api/alerts` endpoints — recipients,
per-device on/off + thresholds, and even the SMTP server itself (the password
is write-only: the app can set it, the API never returns it). DB settings
override the env defaults and take effect within a minute, no redeploy.

**Threshold alerts** (e.g. "temp above 100°F", "any rain") are stored
server-side too, via `/api/alerts/rules`, and evaluated against incoming data
so they fire even when the app is closed. Each rule carries an urgency —
**minor / standard / major / urgent** (1.9 adds major): minor holds during
quiet hours and rides the daily digest, standard always pushes except
during quiet hours, major ignores quiet hours, and urgent additionally
arrives Time Sensitive on iOS (breaks through Focus — for alerts worth
waking up for).

**Morning report** (1.9): pick a digest hour in the app (Settings →
Notifications) and each morning you get a full weather report —
yesterday's highs, lows, rain, and gusts per station, the overnight alert
log, and today's outlook — as a formatted HTML email plus a compact push.
With the iOS app installed, the same report also lands as a lock-screen
Live Activity card that dismisses itself by mid-morning. The email half
needs the SMTP config above; the phone half works on push alone.

## Push notifications (optional)

Alerts can also arrive as mobile push, not just email. Email needs no vendor
account and is the simplest default — push is an optional upgrade:

- **iOS — your own APNs key** — if you build and ship your own iOS app under
  your own Apple Developer account, set `APNS_KEY_ID` / `APNS_TEAM_ID` /
  `APNS_KEY_P8` / `APNS_TOPIC` / `APNS_ENV` (as secrets). The backend then
  signs and sends push directly to Apple.
- **iOS — a hosted relay** — if you run the official Zasder Weather app with
  your own backend, you can't hold Apple's key for that app. Instead this
  backend forwards alerts to a relay that does: set `APNS_RELAY_URL` +
  `APNS_RELAY_TOKEN`. Enable push in the app (Settings → Notifications) and it
  obtains the token and configures the backend for you — no Apple account
  needed on your side.
- **Android — FCM** — if you build and ship your own Android app with your own
  Firebase project, set `FCM_SERVICE_ACCOUNT_JSON` (the service-account key
  JSON, as a secret; `project_id` is read from it). The backend delivers to
  Android via FCM and iOS via APNs in parallel — the alert monitor splits by
  each registered token's platform.

See `.env.example` for the blocks. Leave all of it unset to use email only.

## Sharing your station (optional)

The iOS app can mint **share links** so family or a co-op can see (or help
run) your station without holding your API token:

- **Read links** — full dashboard, charts, and history, but read-only and
  with your infrastructure hidden (no SMTP identity, no token lists, no
  backups). Revocable one by one from the app.
- **Write links** (1.9) — everything a read link shows, plus station
  operations: rename or relocate a device, toggle per-device alerts, edit
  threshold rules, register the holder's own phone for push, start a
  storm watch. Everything administrative — tokens, credentials, backups,
  updates, retention, device deletion — stays owner-only. Every write is
  attributed: `GET /api/write-audit` shows who changed what and when
  (label + token tail, never the credential itself).

Guest read tokens can also be provisioned by env (`GUEST_API_TOKENS`) for
setups without the app.

## Public dashboard (optional)

By default the status page at `/` shows the app screenshots. Set
`PUBLIC_DASHBOARD=1` to replace them with a live, read-only dashboard of your
station — current conditions plus inline 24-hour charts, and a "Get the iOS app"
link. It's fully server-rendered: no client JavaScript, no public data API. Your
`/api/*` endpoints stay token-gated; only the pre-rendered pages below are
exposed.

Since 2.6 the page links four more, published with it and 404 while it is off:

- **History** (`/weather/history`): each field over 7 days or 30 days, and
  daily highs and lows, rain and peak gust over a year.
- **Records & climate** (`/weather/records`): highs and lows for today, the
  month, the year and all time, today against the NOAA 1991-2020 normals, and
  the year's month-by-month climate table with each month's coverage.
- **Storms** (`/weather/storms`): the 50 most recent recorded storms, and the latest one at
  `/weather/storms/latest`.
- **Reports** (`/weather/reports`): the NOAA-format monthly and yearly
  climatological summaries as plain text, always-current at
  `/weather/reports/noaa/latest-month.txt` and `latest-year.txt`, and each
  year's daily summary as CSV at `/weather/data/YYYY.csv`.

They publish the station's own measurements, plus the NOAA 1991-2020 normals
on Records & climate: stations are named by a public id (never the MAC), and
no coordinates, settings or forecast text appear. A station with a lightning detector also gets a lightning card on the
main page, centred on the point the station map publishes (plain rings when
the station is not on the map).

- `PUBLIC_DASHBOARD_MACS` — unset shows your **primary** (first) station only;
  `all` shows every visible device; or a comma-separated MAC allowlist.
- `PUBLIC_DASHBOARD_FIELDS` — unset charts the core set
  (`tempf,humidity,windspeedmph,baromrelin,hourlyrainin`); pass a comma-separated
  subset to pick which, in page order.
- `PUBLIC_DASHBOARD_APP_URL` — the app-link target (defaults to the App Store
  listing).

The page auto-refreshes every 2 minutes. Leave `PUBLIC_DASHBOARD` unset (or `0`)
to keep the screenshots.

**Air-quality monitors** (an AirGradient, or any device that reports PM/CO2
with no wind, rain or pressure) can be on the page too, by MAC or through
`all`: each renders its own air card rather than a weather block. The card
is a PM2.5 hero with its US EPA (2024) band, fixed tiles for PM10, CO2 (1000
ppm reads elevated, 2000 high), the Sensirion TVOC and NOx indexes (100 is
typical), temperature and humidity only when the monitor reports them, and
a 24-hour PM2.5 chart. `PUBLIC_DASHBOARD_FIELDS` applies to weather
stations only; the primary-station fallback still prefers a weather station,
and the "Right now" strip and side-by-side charts stay weather-only. In the
app, Settings, Public web page, Choose lists monitors with an "Air quality"
caption.

### Embed it on your own website (1.6.1+)

With the dashboard on, `GET /embed` serves the dashboard **alone** — no
status chrome — with framing allowed, so you can put your weather inline
on any site you run with one iframe:

```html
<iframe src="https://YOUR-APP.fly.dev/embed" title="Weather dashboard"
        width="100%" height="1300" style="border:0" loading="lazy"></iframe>
```

Adjust `height` to taste. The embed reuses the same cached dashboard
fragment as the front page — no second dashboard build — auto-refreshes
every 5 minutes, and 404s while `PUBLIC_DASHBOARD` is off.

By default the page follows the visitor's system appearance
(`prefers-color-scheme`, dark being the base look). A site with a fixed
palette can pin it: `/embed?theme=light` or `/embed?theme=dark`. Every other page keeps strict
anti-framing headers — `/embed` is the one page designed to be framed.
Live example: <https://weather.zasder.com/embed>.

## Records & climate

`GET /api/devices/{mac}/records` returns per-metric highs & lows — with the
local time each was set — over **today / past week / this month / this year /
all-time** (temperature, feels-like, dew point, humidity, pressure, wind,
gust, UV, solar, rain). Results are cached 15 minutes per device. When the
public dashboard is on, an all-time **Records** strip (hottest, coldest, peak
gust, wettest day, high/low pressure) is rendered under the charts.

Three climate endpoints (1.9) answer the longer
questions from the same rollups: `/api/devices/{mac}/climate?year=` gives
twelve month rows (means, extremes with dates, rain, heating/cooling/
growing degree days) plus annual totals and the running **water year**
(`WATER_YEAR_START_MONTH`, default October — set `1` for calendar year);
`/api/devices/{mac}/daily-series` serves one row per local day for
year-span charts; and `/api/devices/{mac}/reports/noaa?year=[&month=]`
renders the classic NOAA-style fixed-width climate report as plain text.

## History retention (optional)

By default every reading is kept forever. On multi-year archives you can
opt into aging: raw rows older than `HISTORY_DETAIL_DAYS` are thinned to
one per `HISTORY_KEEP_INTERVAL_MINUTES`, and/or each row's raw JSON
payload (most of its bytes) is dropped past `HISTORY_JSON_DETAIL_DAYS`
while every charted field keeps its typed column. Daily rollups preserve
every day's true extremes either way, so records and climate stay exact.
The iOS app manages the same settings at `GET/PUT /api/history-retention`
(app-stored values win over env), and `GET /api/storage` shows where the
database's bytes actually live. See `.env.example` for the knobs and
floors.

**When it runs.** Thinning runs in small steps during the quiet hours you
choose: it starts at `HISTORY_THIN_WINDOW_START` (station-local, default
02:00) and works for at most `HISTORY_THIN_WINDOW_MINUTES` a night
(default 120), a couple of thousand rows per transaction with a pause
between them, then stops and picks up the next night exactly where it
left off. The JSON trim (`HISTORY_JSON_DETAIL_DAYS`) runs in the same
window with the same small steps, after thinning, sharing the night's
minutes. A big archive takes several nights the first time; readings
keep flowing the whole time, because no single step holds the database
for more than a moment. It never runs at boot: a restart waits for the
next window. `GET /api/history-retention` reports the progress
(`thin_progress.nights_remaining`), and the server logs one line per
night ("thinning: 41,200 rows in 118 min, watermark at 2024-03-11, ~6
nights to go"). Set the minutes to 0 to pause thinning without changing
the retention itself.

## Smart alerts (optional)

Set `SMART_ALERTS=1` for weather-intelligent alerts that need no threshold
config, delivered over the same email/push channels as the device-down and
threshold alerts:

- **Frost/freeze risk** — outdoor temp at/below `SMART_ALERT_FROST_F` (35°F).
- **Dangerous heat** — feels-like at/above `SMART_ALERT_HEAT_F` (105°F).
- **Rapid pressure drop** — barometer falls more than
  `SMART_ALERT_PRESSURE_DROP_INHG` (0.06 inHg) over 3 hours → storm approaching.

Each fires once when the condition starts and re-arms when it clears.

## AirGradient air quality (optional)

Have an [AirGradient](https://www.airgradient.com/) monitor? One account
token (app: **Settings → Integrations → AirGradient**) polls every monitor
on the account; each location becomes its own device with PM1/PM2.5/PM10,
CO2, and TVOC/NOx columns. Air monitors stay out of the weather-station
machinery (uploads, forecast location, NWS polling, public page) by
design. A LAN-local backend can skip the cloud entirely (1.9): set
`AIRGRADIENT_LOCAL_HOSTS` to the monitors' hostnames/IPs and the backend
reads their local API directly.

## Prometheus & Grafana (optional)

Set `PROMETHEUS_METRICS=1` to expose `GET /metrics` in Prometheus text format —
every device's latest reading as gauges (`zasder_temperature_fahrenheit`,
`zasder_pressure_inhg`, `zasder_wind_gust_mph`, …, plus
`zasder_device_last_seen_seconds`). Point Prometheus at it and build Grafana
dashboards / alerts. Example scrape:

```yaml
scrape_configs:
  - job_name: zasder-weather
    metrics_path: /metrics
    static_configs:
      - targets: ["your-backend-host"]
```

## Home Assistant (MQTT, optional)

Set `MQTT_HOST` (and `MQTT_USERNAME`/`MQTT_PASSWORD` if your broker needs auth)
to publish readings to MQTT. The backend sends retained **Home Assistant MQTT
discovery** configs, so each station's sensors appear in Home Assistant
automatically with the right units and device classes — no YAML. State is
published to `<MQTT_TOPIC_PREFIX>/<node>/state` every ~30 seconds. Tune with
`MQTT_PORT`, `MQTT_TOPIC_PREFIX`, and `MQTT_DISCOVERY_PREFIX`.

## Ask Claude or ChatGPT about your weather (MCP, optional)

The backend is also a read-only [MCP](https://modelcontextprotocol.io)
server, so an assistant you already pay for can answer questions about
your own record: "how did this August compare with the last three",
"when did the wind peak in Thursday's storm", "write me a month
summary". Nothing is stored for this: no provider key, no account. Your
assistant does the thinking; this server only answers questions about
the database it already holds, and it can only read.

Endpoint: `POST https://<your-app>.fly.dev/mcp`, Streamable HTTP
transport, JSON-RPC over plain JSON responses, no sessions to manage.
Two ways in: the same `Authorization: Bearer <API_TOKEN>` as every
`/api/*` route (a read-only guest token works too, and reads exactly
what it reads elsewhere), or OAuth, which the server provides itself for
the connectors that need it.

Tools: `list_stations`, `current_conditions`, `history` (up to 31 days,
bucketed past six hours), `daily_summary` (per-day extremes, up to a
year), `records`, `insights`, `stories`, `reports` + `report` (the stored
morning reports and storm summaries), `storm_history`, `noaa_report`.
Every value is in the storage units (°F, mph, inHg, inches, W/m², UV
index) and a sensor a station lacks comes back `null`.

Connecting depends on the client:

- **claude.ai custom connectors**: Settings → Connectors → Add custom
  connector, paste `https://<your-app>.fly.dev/mcp`, leave the client ID
  and secret blank. Claude discovers the server's own OAuth endpoints,
  registers itself, and opens a consent page on your server. The page
  names the app and the address it will be sent back to, and asks for a
  **connect code**: in Zasder Weather open Settings → Server & Backups →
  Connected apps and mint one (it works once and expires in ten
  minutes). Typing it approves the app and connects it. Nothing is
  granted until you do; a registration nobody approved can neither be
  logged into nor redirected to. What Claude keeps is an access token
  that expires in an hour and renews itself for thirty days.
  Once an app is approved, its consent page also accepts the server's
  API token, or a read-only guest link token (which gives the connector
  guest access: the same coarse coordinates and no location label a
  guest sees in the app).
- **ChatGPT connectors** (Developer mode / MCP connectors): the same URL,
  no client credentials, the same consent page and connect code.
- **Claude Code**: `claude mcp add --transport http zasder https://<your-app>.fly.dev/mcp --header "Authorization: Bearer <API_TOKEN>"`,
  or omit the header and let it run the OAuth flow.
- **Claude Desktop, Cursor and other clients that take a config file**:
  the URL through the client's remote-server settings (OAuth), or the
  bearer header via the `mcp-remote` bridge with
  `--header "Authorization: Bearer <API_TOKEN>"`.

The OAuth pieces, for the curious: RFC 9728 protected-resource metadata
at `/.well-known/oauth-protected-resource/mcp`, RFC 8414 authorization
server metadata at `/.well-known/oauth-authorization-server`, RFC 7591
dynamic registration at `POST /oauth/register`, `GET /oauth/authorize`
(the consent page), `POST /oauth/token` (PKCE S256, rotating refresh
tokens; reuse of a rotated refresh token revokes the whole session),
`POST /oauth/revoke`. All endpoints are rate-limited per address; codes
and tokens are stored hashed, and an access token is bound to the
server address it was issued for. Connected apps are listed at
`GET /api/oauth/clients` (with whether each is approved), approved with
`POST /api/oauth/clients/{id}/approve`, cut off with
`DELETE /api/oauth/clients/{id}`, and connect codes are minted at
`POST /api/oauth/connect-code` (all owner token). Rotating `API_TOKEN`
does not revoke OAuth sessions; the delete does.

Two settings: `MCP_ENABLED=0` removes the MCP server and every OAuth
endpoint, discovery documents included (a guest instance whose operator
wants no anonymous registration surface). `PUBLIC_BASE_URL` (for example
`https://weather.example.com`) fixes the server's OAuth identity instead
of deriving it from each request's `Host` header; set it on any
deployment behind a proxy.

The server checks the `Origin` header (a browser-borne request from
another site is refused) and caps every query, so one question cannot
read the whole archive.

## Reports, storm ledger, server name and recommendations (2.1)

Four settings arrived with 2.1. All are app-managed (Settings → Server &
Backups on the iPhone and Mac); the environment value is the fallback
and a value saved from the app wins.

| Setting | Default | What it bounds |
|---|---|---|
| `REPORTS_MAX_ROWS` | 900 (30..5000) | Stored reports: morning, storm and climate rows the server keeps (`GET/PUT /api/reports/retention`) |
| `STORM_HISTORY_MAX` | 200 (10..1000) | Closed storms kept per station in the storm ledger the Storm Report card reads (`GET/PUT /api/storms/retention`) |
| `SERVER_NAME` | the public page's location | What this server calls itself in the apps; `GET /api/session` reports it with the token's role (`GET/PUT /api/config/server-name`) |
| `SERVER_ADVICE` | 1 | The Server Recommendations card. It reads the machine and volume through `FLY_API_TOKEN` (the same app-scoped deploy token automatic updates use) and offers volume and memory changes that cost money, each behind a confirmation in the app. `0` turns it off; without `FLY_API_TOKEN` it reports unavailable |

## Upgrading

The backend checks GitHub once a day and shows an **"update available"** banner
on the status page (and at `GET /api/version`) when a newer release exists.
Disable with `UPDATE_CHECK=0`. See [CHANGELOG.md](CHANGELOG.md) for what changed.

The check works on every install. Acting on it from inside the apps (the
**Update backend** button) swaps the machine's own image on Fly.io; on a
Docker or bare install the button works once you opt in to an
[update request file](#update-request-file-docker-and-bare-installs-optional),
and otherwise says so and names the upgrade that works there,
`./bin/upgrade.sh` or the Docker commands below. Automatic updates are
Fly.io only.

### Automatic updates (Fly.io, optional)

If you said yes during setup, your instance updates **itself**: about two days
after an official release ships, it verifies the release image exists, swaps
its own machine onto it, and restarts (sub-minute; your `/data` volume and
settings are untouched). The delay exists so a bad release can be pulled
before any auto-updater picks it up; the updater also never crosses a major
version (those may carry manual steps) and never downgrades.

Enable it later on an existing instance:

```sh
# Piped: the token (FlyV1 fm2_…, the interior space is part of it) never
# touches your shell history or the process list.
fly tokens create deploy --app <your-app> |     # app-scoped, deploy-only
  fly secrets set FLY_API_TOKEN=- AUTO_UPDATE=1 --app <your-app>
```

Turn it off any time with `fly secrets set AUTO_UPDATE=0 --app <your-app>` —
and if you want the deploy *capability* gone too, not just unused, remove the
token: `fly secrets unset FLY_API_TOKEN --app <your-app>`.
The full knob list (delay hours, image repository) is in `.env.example`.

**Major versions** (1.9+): the one-tap update in the app normally stops at
a major-version boundary, because a major can carry manual steps. A release
that needs none *vouches* for itself (an `upgrade.json` at its tag stating
the oldest version it installs onto hands-free), and the one-tap path then
works across the boundary too. Unvouched majors keep the classic
follow-the-release-notes flow, and automatic updates never cross a major
either way.

### Update request file (Docker and bare installs, optional)

Off Fly there is no machine for the Update button to rewrite, and the
server will not run commands on your host. Set `UPDATE_REQUEST_FILE` to an
absolute path and the button instead **writes the release tag it vetted**
(one line, for example `v2.5.0`) to that file and answers "update
requested". It passes the same checks as on Fly first: a newer release,
same major unless the release vouches for the jump, and a published image.
The file is replaced whole (temp file, then rename), so a watcher never
reads half a line. `GET /api/version` reports `"one_tap": "request_file"`
and, until the running version catches up, the pending
`"update_request": {"tag": ..., "requested_ms": ...}`.

What acts on the file is yours: a systemd path unit, a launchd
`WatchPaths` job, a cron line, or nothing. The apps wait about 90 seconds
for the new version to answer, so a watcher that fires on the change
fits; a nightly timer still works, the app just stops waiting first.

Docker Compose on Linux, with systemd. The path is inside the container,
so put it on a bind mount the host can see and that the server's user
(uid 1000) can write:

```yaml
# docker-compose.override.yml, beside docker-compose.yml
services:
  zasder-weather:
    environment:
      UPDATE_REQUEST_FILE: /update/request
    volumes:
      - ./update:/update
```

```sh
mkdir -p update && sudo chown 1000:1000 update
docker compose up -d
```

```ini
# /etc/systemd/system/zasder-update.path
[Unit]
Description=Zasder Weather update request

[Path]
PathChanged=/opt/zasder-weather/update/request

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/zasder-update.service
[Unit]
Description=Upgrade Zasder Weather

[Service]
Type=oneshot
# The user that owns the checkout and is in the docker group.
User=youruser
WorkingDirectory=/opt/zasder-weather
ExecStart=/opt/zasder-weather/bin/upgrade.sh --docker --request /opt/zasder-weather/update/request
```

```sh
sudo systemctl daemon-reload && sudo systemctl enable --now zasder-update.path
```

`--request` installs **exactly the release the server vetted**: it reads
the file, refuses anything that is not a plain `vX.Y.Z`, and pulls that
tag's image (compose reads it as `ZASDER_IMAGE_TAG`) rather than whatever
`:latest` points at by then. `--docker` matters too: `upgrade.sh`
otherwise picks the Fly path whenever `fly.toml` is present and `fly` is
installed. Before writing the file the server takes the same pre-upgrade
snapshot of the database the Fly path takes (`weather.db.pre-upgrade-<tag>.db`
beside it, when the volume has room), so a migration that goes wrong has a
way back.

Native macOS (a venv under launchd, no Docker), from adam8833's setup.
Put `UPDATE_REQUEST_FILE=/Users/YOU/.local/state/zasder/update-request`
in `.env` (bare installs read `.env` for this since 2.5), and give a
LaunchAgent that path in `WatchPaths`:

```xml
<key>Label</key><string>com.zasder.updaterequest</string>
<key>ProgramArguments</key>
<array>
  <string>/bin/bash</string>
  <string>/Users/YOU/bin/zasder-update.sh</string>
  <string>--request</string>
  <string>/Users/YOU/.local/state/zasder/update-request</string>
</array>
<key>WatchPaths</key>
<array><string>/Users/YOU/.local/state/zasder/update-request</string></array>
```

The script is yours. A good one reads the tag and removes the file
(launchd fires again on the removal, so treat an empty or missing file as
nothing to do), refuses anything but `vX.Y.Z` or a tag that does not
exist after `git fetch --tags`, backs up the database, runs
`git checkout --detach <tag>` and `pip install -r requirements.txt`,
restarts the server with `launchctl kickstart -k`, and polls
`/api/version` until it reports the new version. Keep the virtualenv
outside the checkout (say `~/.local/share/zasder/venv`), so that nothing
a release changes in the repo can touch it. On a failure it puts
the previous commit and the database backup back and restarts. adam's
runs about four seconds from tap to healthy.

To upgrade, from the repo directory:

```sh
./bin/upgrade.sh          # auto-detects Fly.io or Docker
```

`upgrade.sh` handles one Fly-specific wrinkle for you: `setup-fly.sh` pinned
your app name and region into `fly.toml`, which is a tracked file, so your
checkout is permanently "modified". The script saves that file to
`fly.toml.bak`, fast-forwards, and re-applies your app name and region.

By hand:

```sh
# Fly.io — prefer ./bin/upgrade.sh, which handles all of this for you.
#
# By hand: setup-fly.sh pins your app name and region into fly.toml, which is
# tracked, so a plain `git pull` stops with "local changes" the moment a
# release edits that file. Do NOT `git stash pop` across it — if the release
# also changed fly.toml (precisely when you needed the stash) the pop
# conflicts, the && chain stops, and you are left mid-conflict with no deploy.
cp fly.toml fly.toml.bak && git checkout -- fly.toml && git pull --ff-only
# then copy `app` and `primary_region` back from fly.toml.bak into fly.toml
fly deploy

# Docker (published image — no local rebuild)
git pull && docker compose pull && docker compose up -d
```

The SQLite schema **auto-migrates on boot** (idempotent `CREATE TABLE IF NOT
EXISTS` + `ALTER`), and your `/data` volume is never touched — upgrades are
safe and reversible (pin an older tag to roll back). Docker users pull the
published image from
`ghcr.io/volneydouglas/zasder-weather-backend` (pin a version by replacing
`:latest` with e.g. `:1.0.0` in `docker-compose.yml`).

## What's in this repo

```
app/                    FastAPI app — pollers, ingest routes, /api/*, status page
tests/                  pytest suite (run `pytest -q`)
lilygo-relay/           ESP32+SX1276 firmware (PlatformIO project)
wll-poller/             Davis WeatherLink Live LAN poller (Path E)
weewx-bridge/           WeeWX extension → /ingest/custom (Path H)
mcp/                    Legacy stdio MCP bridge (1.8, six tools) — the MCP server itself is POST /mcp, see above
bin/setup-fly.sh        Path-based Fly.io setup (sources → app, volume, secrets, summary)
bin/setup-local.sh      Guided local Docker setup (tokens, .env, docker compose up)
bin/doctor.sh           Health checklist (auth, /healthz, tokens, volume, pollers, data)
docker-compose.yml      Local-deployment compose file
README.md               (this file — human-oriented)
API.md                  The stable API for third-party clients
AGENTS.md               LLM-friendly deployment guide
.env.example            Annotated environment template
```

## API (selected endpoints)

**Building your own client?** Start with **[API.md](API.md)**: the stable
endpoints (current conditions, history, forecast, recent alerts, version),
their fields, units and null rules, and the promise that goes with them.
Within a major version a stable field is never removed, renamed or
retyped; new fields are only ever added. Everything else below works but
can change between releases.

Every `/api/*` route except `/api/version` requires
`Authorization: Bearer <API_TOKEN>`. The apps call these. Public-readable status page at `/`. This table names the
endpoints a self-hoster is most likely to script against; it is not the
whole surface (the server has about 120 routes). The OAuth endpoints
under `/oauth/*` and the two `/.well-known/*` documents (2.1) are open by
design: they are how claude.ai and ChatGPT connectors sign in, and they
grant nothing until a connect code minted in the app (or, for an app you
already approved, the API token) is typed on the consent page.

| Method | Path | Notes |
|---|---|---|
| GET | `/` | HTML status page (no auth) |
| GET | `/healthz` | Liveness + running version, no auth |
| GET | `/api/version` | Running version, latest release, whether an update is available, and the `capabilities` a client can check for (no auth). Stable, see [API.md](API.md) |
| GET | `/api/devices` | All devices + latest reading |
| DELETE | `/api/devices/{mac}` | Remove a retired device + all its observations + alert state (token-gated) |
| PUT | `/api/devices/{mac}/name` | Rename a station: `{"name": "Back yard"}` (1-64 characters) overrides the name the source posts everywhere it appears (app, widgets, alerts, digest, public page); `""` or `null` goes back to the station's own name. `/api/devices` reports the effective `name`, the override as `display_name`, and the posted name as `source_name` |
| GET | `/api/devices/{mac}/current` | Composite latest-non-null per field |
| GET | `/api/devices/{mac}/history?hours=24` | Time series, auto-bucketed for 3d/7d/30d. Optional `end_ms=` sets the window END (epoch ms) to page back through older/imported history |
| GET | `/api/devices/{mac}/summary?field=tempf&hours=24` | Min/max/avg/median + when |
| GET | `/api/devices/{mac}/records` | All-time / yearly / monthly / weekly / today highs & lows per metric, with when each was set |
| GET | `/api/devices/{mac}/climate?year=` | Monthly climate rows (means, extremes, rain, degree days) + annual totals + water year |
| GET | `/api/devices/{mac}/daily-series` | One row per local day (min/max/mean temp, rain, peak gust) for year-span charts |
| GET | `/api/devices/{mac}/reports/noaa?year=[&month=]` | Classic NOAA-style fixed-width climate report, plain text |
| GET | `/api/devices/{mac}/storms` | Recent closed storm episodes — the structured stats behind each storm summary |
| GET/PUT | `/api/history-retention` | History-aging settings (thin/JSON windows, the nightly quiet-hour window) + thinning progress — app-stored values win over the `HISTORY_*` env vars |
| GET | `/api/write-audit` | Attribution log for write-share links: who changed what, when (owner-only) |
| GET | `/api/sources` | Health of each ingest source (last success, last error) — tells a dead API key from dead hardware |
| GET | `/api/insights?mac=` | Server-side statistics rollups (on by default since 1.9; `INSIGHTS=0` disables) |
| GET | `/api/devices/{mac}/stories` | Story cards: server-written, shareable weather stories ranked by interest (`limit` 1-12, `min_score` 0-1, `family`, and the reader's `temp_unit`/`wind_unit`/`rain_unit`/`pressure_unit`); 404 when Insights is off |
| POST | `/api/insights/rebuild` | Force a rollup rebuild (optional `?mac=`) — normally unneeded, a backfill self-schedules on boot |
| POST | `/api/import/wu` | Start a Weather Underground history import into a device (`dry_run` supported); progress at GET `/api/import/wu/status` |
| GET/PUT | `/api/config/wu-key` | Server-stored WU API key (write-only — GET reports only configured/source; falls back to the `WU_API_KEY` env var) |
| GET/PUT | `/api/devices/{mac}/wu-station` | WU station ID associated with a device — the import target mapping, plus live WU forwarding: `upload_key` (the WU *station* key, write-only — GET reports only `upload_key_set`) and `upload_enabled` turn on per-reading uploads to wunderground.com, keeping a WU station alive when MyAcurite/other forwarding shuts down. Upload health appears in `/api/sources` (`wu_upload` block) |
| GET | `/api/config/backup` | Export of operator config (alerts, rules, names…) — no tokens, no SMTP password |
| POST | `/api/config/restore` | Restore a config export onto a fresh instance |
| GET | `/api/forecast?lat=&lon=` | 7-day forecast (Open-Meteo) |
| GET/PUT | `/api/alerts` | Device-down alert prefs (app-managed; SMTP password write-only) |
| PUT | `/api/devices/{mac}/alert` | Per-device monitor toggle + threshold |
| GET/POST/PATCH/DELETE | `/api/alerts/rules` | Threshold alert rules (e.g. tempf above 100), evaluated server-side; PATCH toggles `enabled` |
| POST | `/api/alerts/test` | Send a test alert email to the configured recipients |
| POST | `/api/push/register` | Register a push token (iOS APNs or Android FCM — `platform` field) |
| GET/PUT | `/api/devices/{mac}/calibration` | Per-sensor offsets and scales, applied at ingest (temperature, humidity, pressure, wind, solar, UV, rain, soil) |
| GET/POST | `/api/devices/{mac}/logbook?start_ms=&end_ms=` | The station logbook: notes with a time and an optional field ("gauge cleaned"), drawn as chart markers. A calibration or location change adds an automatic entry. Writes take the owner token or a write link; `logbook.csv` exports it |
| PATCH/DELETE | `/api/devices/{mac}/logbook/{id}` | Edit (your own entries) or delete a logbook entry |
| POST | `/api/import/weewx?mac=` | Import a `weewx.sdb` uploaded as the raw body. Converts each row from its own `usUnits`; paced, cancellable |
| POST | `/api/import/csv` | Import a CSV with a caller-supplied column mapping (`mapping`, `time_column`, `time_format`, `units`); up to 16 MiB in the body, a column mapped to `intervalRainIn` is summed into the day counter. Bigger histories go through the WeeWX door. `POST /api/import/csv/file` takes the file itself as the body with the same fields in the query. Rows already stored are skipped unless `replace` is true (2.9): then what THAT station has stored between the file's first and last timestamp is removed and the file takes its place, a batch at a time, only after the whole file has been read; the station's rollups are rebuilt afterwards. Run it with `dry_run` first: the status then carries `in_span`, the count that would be removed |
| GET | `/api/import/archive/status` | Progress of the running WeeWX or CSV import: `state`, `read`, `inserted`, `dry_run`. Since 2.9 also `job` (the id the door that started the run answered with; the status is one record for the whole server, so act only on the job you started), `first_ms`/`last_ms` (the file's own span), `in_span` (after a dry run: this station's stored rows inside that span), `replace`/`replaced` (a replace run and the rows it removed), and for a file declared US `celsius_suspected` with `temp_lo`/`temp_hi`: a warning that every temperature was at or under 45, never a conversion |
| POST | `/api/push/test` | Send a test notification to the registered devices (owner token, one per minute). `{"kind": "live_activity"}` starts a short-lived test Live Activity instead |
| GET/PUT | `/api/push/relay` | App-managed relay config (URL + token); token write-only, never returned. PUT enforces `https://` + rejects private/loopback hosts |
| GET | `/api/storage` | Where the database's bytes live: per-table sizes, the data_json split, thinning state |
| POST | `/api/update/check` | Run the daily release check right now (the background check is once a day) |
| POST | `/ingest/custom` | Source posts a normalized observation. `Authorization: Bearer <INGEST_TOKEN>` |
| POST | `/ingest/ecowitt` | Ecowitt gateway "Customized" upload (form-encoded; imperial or metric consoles both work — metric keys are converted on ingest). Set the gateway's path to `/ingest/ecowitt?token=<INGEST_TOKEN>` — Ecowitt firmware can't send headers |
| POST | `/ingest/discovery` | Source posts a `(model, id)` RF sighting |
| GET | `/api/discoveries?since_hours=24` | Long-tail RF device survey |
| POST | `/mcp` | Read-only MCP server (Streamable HTTP, JSON-RPC): `list_stations`, `current_conditions`, `history`, `daily_summary`, `records`, `insights`, `stories`, `reports`, `report`, `storm_history`, `noaa_report`. Accepts the bearer API token or an OAuth access token; GET and DELETE answer 405 |
| GET | `/api/reports?kind=&limit=` | Stored reports newest first (morning, storm, climate); `GET /api/reports/{id}` serves one; `GET /api/reports/morning/preview` builds today's without storing it (2.1) |
| POST | `/api/reports/run` | Build and store a climate report now: `{kind, mac, year[, month]}` with `kind` = `noaa_month` or `noaa_year` (2.1) |
| GET/PUT | `/api/reports/retention` | How many reports the server keeps (`REPORTS_MAX_ROWS` is the fallback) (2.1) |
| GET/PUT | `/api/storms/retention` | Closed storms kept per station (`STORM_HISTORY_MAX` is the fallback) (2.1) |
| GET/PUT | `/api/config/server-name` | What this server calls itself; also carried by `GET /api/session` with the token's role (2.1) |
| GET | `/api/session` | What this token may do: `can_write`, `forecast_source`, `server_name`, `role` |
| GET | `/api/server/advice` | Server Recommendations: volume and memory advice with Fly list prices; `POST /api/server/advice/apply` applies one (write token; `SERVER_ADVICE=0` disables) (2.1) |
| POST | `/api/backup/database` | Start a full-database snapshot; `GET /api/backup/database/status`, then `GET /api/backup/database` downloads it |
| POST | `/api/backup/database/restore` | Upload a snapshot to restore (write token + a one-shot challenge from `/api/backup/database/restore/challenge`; progress at `/api/backup/database/restore/status`) (2.1) |
| GET/DELETE | `/api/oauth/clients[/{id}]` | The assistants connected through OAuth, and the kill switch for one; `POST /api/oauth/clients/{id}/approve` approves a pending one, `POST /api/oauth/connect-code` mints a one-use connect code for the consent page (2.1) |
| GET | `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-authorization-server` | OAuth discovery for `/mcp` (open) (2.1) |
| POST | `/oauth/register`, `/oauth/token`, `/oauth/revoke`; GET/POST `/oauth/authorize` | The OAuth 2.1 flow claude.ai and ChatGPT connectors use (open, rate-limited; the consent page asks for a connect code minted in the app, or the API token once the app is approved) (2.1) |

## Tests

```sh
pytest -q                    # backend (auto-discovered)
cd lilygo-relay && pio test  # firmware unit tests (small)
```

## License

MIT for backend + setup scripts. `lilygo-relay/` ships under GPL-3.0
because it links against
[rtl_433_ESP](https://github.com/NorthernMan54/rtl_433_ESP) which is GPL.
The GPL is contained to that subdirectory; everything else stays MIT.

## Credits

Zasder Weather is built by Volney Douglas at Zasder LLC. Two people
outside the project shaped a good part of what it does:

- **Doren Michael**, the first person to run this backend for his own
  station and a frequent contributor since 1.5: months of field
  testing on a Davis and a Tempest, the alert history and duplicate
  chip, the current-conditions share card, the tap-a-day request that
  became Explore, the Weather Underground row in the networks list, the
  Govee monitor, the per-network cadence and Save and verify, the
  station-order fix, and a stream of bug reports with screenshots that
  arrived before the bug did.
- **TheBig-O**, who runs the backend under local Docker and keeps the
  self-hosted path honest.

Thank you both.

## Acknowledgments

- [rtl_433](https://github.com/merbanan/rtl_433) — the canonical RF-decode reference
- [rtl_433_ESP](https://github.com/NorthernMan54/rtl_433_ESP) — ports the decoders to ESP32
- [Open-Meteo](https://open-meteo.com/) — free forecast API
- [Fly.io](https://fly.io/) — backend hosting
