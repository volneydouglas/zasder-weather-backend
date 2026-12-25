# Changelog

All notable changes to the Zasder Weather backend. Format based on
[Keep a Changelog](https://keepachangelog.com/); this project uses
[Semantic Versioning](https://semver.org/).

The running version is shown on the status page and at `GET /api/version`;
the backend checks GitHub daily and shows an "update available" banner
(disable with `UPDATE_CHECK=0`). To upgrade, run `bin/upgrade.sh`.

## [2.9.1] — 2026-12-24

Running the server without Docker, with its virtualenv at `.venv` in the
checkout? Skip 2.9.0 and go straight to this version.

### Fixed
- **Updating no longer replaces a bare install's virtualenv.** 2.9.0 was
  published with a `.venv` symlink in it by mistake, and checking it out
  swapped a real `.venv` folder for a link that leads nowhere, so the
  server could not start. Docker and Fly.io servers were not affected. If
  it happened to you, make the virtualenv again after updating, best
  outside the checkout: `python3 -m venv ~/.local/share/zasder/venv`, then
  `~/.local/share/zasder/venv/bin/pip install -r requirements.txt`, and
  point your service and update script at it. If you already rebuilt it as
  `.venv` inside the checkout, git refuses this update until you run
  `git rm --cached .venv` once; the folder stays. Your readings and
  settings are not in the virtualenv and were not touched. Thanks to
  adam8833 for the report (#16).
- **`bin/upgrade.sh` keeps a machine you made bigger.** A deploy sizes the
  machine from `fly.toml`, so extra memory was lost on every upgrade.
- **Server recommendations quote Fly.io's current prices.** The list had
  gone up since the figures were last read.

### Changed
- **New servers get 512 MB of memory** (256 before), from the setup script
  and from the apps. It keeps the year charts and records quick as the
  archive grows. On Fly.io's list prices that is about $1.50 a month more.
  An existing server moves to 512 MB the next time you run
  `bin/upgrade.sh`; automatic and in-app updates leave its size alone. To
  stay at 256 MB, run `fly scale memory 256` after every `bin/upgrade.sh`.

## [2.9.0] — 2026-12-23

Updating from 2.8 needs no steps. Your readings, stations, alert rules,
links and settings stay as they are.

### Added
- **An alert rule can keep a season.** Give a rule two dates and it is
  only judged between them, every year. A season can cross the new year.
  Outside it the rule stays in your list and sends nothing.
- **Seasonal heads-ups.** A reminder tied to the time of year. The first
  preset is winter storage for a robot mower.
- **Replace on import.** A CSV import can replace what a station has
  stored between the file's first and last reading, for a file that went
  in with the wrong units. Nothing is removed until the whole file has
  been read, and a US file whose temperatures look like °C says so first.
- **A week of hourly forecast.** `/api/forecast/hourly` answers up to 168
  hours (72 before) and adds the chance of rain, the sky, the wind
  direction and day or night, so the apps can open a forecast day to its
  hours.
- **Copy diagnostics.** `GET /api/diagnostics` gathers what a support
  question usually needs: version, database, disk, each source's health
  and the end of the log, with tokens and keys removed. Settings are
  listed by name, not by value, apart from the timezone and a few on/off
  switches. It needs the owner's token.
- **Rain for the week, the month and the year on the station display,**
  and a 24-hour wind rose in the display's data.

### Changed
- **The station display refreshes every 10 seconds** (30 before). A
  display that is already open needs one reload.
- **UV with no sun behind it is dropped.** A UV of 5 or more beside less
  than 100 W/m² of sun, or 2 or more in the dark, is a sensor glitch and
  no longer reaches your records. Only the UV value is dropped, it is
  counted under Sensor checks, and a station whose solar sensor is not
  working is left alone. `INGEST_UV_SOLAR_GUARD=false` turns it off. The
  idea came from a user of the project.
- **A gauge that only sends a lifetime counter** no longer shows that
  counter as the year's rain. When the year is not known it is empty, and
  the counter stays in the total.

### Fixed
- **The Weather Company forecast no longer uses up its daily allowance.**
  One answer is shared for 15 minutes by everything that asks, and after
  a refusal the server waits 10 minutes before it asks again.
- **An emptied field stays empty.** Clearing a station ID or a name under
  Data & Integrations now clears it on the server.
- **Davis and Tempest setup names your stations.** Keys saved without a
  station ID used to say "saved" while nothing was read. The check now
  says a station is still needed and lists the ones on the account.
- **A Govee device added later is found** within the hour, without a
  restart.
- **The station display's "Today" is today.** During a forecast outage, or
  just after midnight, the first day shown could be yesterday's.
- **Rain on a day that is part live and part imported adds up** in the
  readings too, not only in the day's total, so rebuilding the records
  keeps it.
- **An upgrade that is interrupted picks up where it left off.** A server
  stopped in the middle of its first start on a new version could skip
  copying some older battery, soil, leak and storm details into the
  records. No reading was lost.
- **A station whose ID is not a MAC address can place its own pin** on
  the station map. The WeeWX extension's default ID, `weewx`, was refused
  with "the shared station has no location to measure from".
- **A new crawlspace sensor starts fresh.** Choosing another sensor kept
  the last one's "already told you", so a place that was already below the
  level stayed silent.
- **A revoked station display stays revoked.** A slow older answer could
  draw readings over "This display link no longer works".
- **A Docker update you asked for is no longer dropped in silence.** On
  rare occasions `upgrade.sh --request` stopped while reading the request,
  with no message and no update.

## [2.8.2] — 2026-11-12

A Vantage Vue behind a WeatherLink Live is a station again. The Davis cloud poller recognised the ISS by two sensor type numbers, the Vantage Pro2's as the 6313 console reports it, so a Vue's record came through as "no ISS data" and the server recorded success with zero rows: keys right, station id right, a green check in the app, and no station, silently. The ISS is now recognised by its data structure (WeatherLink Live local, WeatherLink Live cloud, console) or, failing that, by its fields, and a WeatherLink Live record's rain, which arrives as bucket-tip counts with a rain size code, is converted to inches like the LAN poller already did. When nothing is recognised the log says what the station did send, once an hour, instead of a debug line nobody sees. Reported by a Vantage Vue owner on 2026-11-12.

The rain nowcast no longer announces rain that the station has already confirmed. A "rain expected" push went out with a storm watch sixteen minutes old and 0.01 in on the gauge (under the 0.02 in wet gate): an open storm episode on any station now holds the nowcast, since the Storm Watch card is the story from the first tips. And a quarter-hour bucket that has already begun reads "Rain starting now" instead of a clock time that has passed; a 15-minute model poll can land six minutes into the bucket, and "around 11:30 AM" at 11:36 read as a late delivery. It was not late, it was worded for a time that was gone.

## [2.8.1] — 2026-11-07

### Fixed
- **Push notifications to iPhones stopped on a server holding an Android
  token filed as iOS.** An Android build from mid-October registered its
  push token without saying it was Android, and the server filed it as
  an iPhone token. The hosted relay then refused the whole batch, so no
  iPhone on that server got a push. Those tokens are now re-filed as
  Android when the server starts (and delivered through FCM where it is
  set up), a new registration is filed by the token's shape, and a token
  that is not an iPhone token never goes into a relay batch again. The
  relay itself now sends to the iPhone tokens in a mixed batch and
  reports the rest, so a server that has not updated yet is helped too.
- **More than 50 iPhones on one server.** Relay pushes now go out in
  batches of 50, the relay's limit, instead of one request it refused.
- **A storm summary that cannot be delivered no longer retries forever.**
  It used to try again every minute. It still retries while the summary
  is fresh, and six hours after the rain stopped the storm is closed
  with its record and its report page kept.
- A relay refusal about the tokens is no longer mistaken for an older
  relay and sent a second time.

## [2.8.0] — 2026-11-07

### Added
- **A station display for a wall screen, a TV or a Raspberry Pi.**
  `GET /display` is a full-screen page made for a 1280x800 screen (it
  scales to any window and never scrolls): the temperature with today's
  high and low, a live wind compass, eight tiles chosen from what your
  station measures, four 24-hour charts, the 7-day forecast, a banner
  for active weather-service warnings, and a storm card while rain is
  falling. It dims after sunset (`?nodim` turns that off), can rotate
  through your stations (`?rotate=N` seconds), and hides an idle mouse
  pointer. The page itself carries no readings. It reads
  `GET /api/display` with a view-only link (the apps make one under
  Settings, Sharing, Station display, and the link goes in the address
  after `#`, which the browser never sends to the server), or
  `GET /display/data` for your public stations when `PUBLIC_DASHBOARD`
  is on. It refuses to run on an owner or read-and-write token, since a
  wall display should only be able to look. The fonts are served by
  your own server.
- **A sunset outlook.** How good tonight's sunset looks, as a score from
  0 to 100% with a verdict ("looks good", "could be nice", "fair",
  "looks dull") and the reason, from the hourly cloud forecast at the
  sunset minute: low cloud on the horizon blocks the light, broken
  middle and high cloud gives it something to light up, and rain that
  has just cleared adds a little. It is a line in the morning report and
  the evening outlook, a chip beside the sun times on the display,
  `GET /api/sunset-outlook?lat=&lon=`, and an opt-in heads-up about 45
  minutes before sunset when the score reaches your threshold
  (`sunset_alert`, `sunset_threshold`, default 70%). With no cloud
  forecast there is no score, never a zero.
- **Govee thermometers.** Govee temperature and humidity sensors such as
  the H5179 now come in through the Govee connection alongside the air
  monitors. They are filed as indoor readings, never as a weather
  station.
- **A crawlspace freeze watch.** At sunset the server checks the next 36
  hours of hourly forecast for a run of cold hours (by default 6 hours
  at or below 27°F, both adjustable) and sends one notice for the night.
  If a sensor is in the crawlspace, it also warns at 36°F and urgently
  at 32°F from the live reading. With The Weather Company as your
  forecast, its colder overnight low can start a warning but its warmer
  one never cancels one.
- **Push, email or both for each report.** The morning report, the
  evening outlook and the sky note each have their own channel
  (`digest_channels`, `outlook_channels`, `sky_channels`), like the storm
  summary. They are in the config backup.
- **Each smart watch on its own switch.** Pressure falling fast, frost,
  heat and the rest can each be turned off while the others stay on
  (`smart_muted`; `GET /api/alerts` lists the kinds in
  `smart_kind_catalogue`). A muted watch is still noted quietly, so
  turning it back on mid-event never replays it.
- **UV and solar on the public page.** A station with those sensors gets
  a UV and a Solar card with a 24-hour chart on the public main page. A
  station without them shows neither.
- **The Android app on the public page.** "Get the Android app" now sits
  beside the iOS link. `PUBLIC_DASHBOARD_ANDROID_URL` points it at
  another listing, or hides it when set empty.
- **Why the forecast fell back.** `/api/forecast` sends
  `fallback_reason` (`no_key` or `failed`) with `fallback_from`, so the
  apps can say that The Weather Company needs a WU API key on this
  server instead of saying it did not answer.
- **LilyGO relay: pair an AcuRite tower sensor with the Atlas.** The 433
  MHz relay can pair one AcuRite 592TXR, 609TXC or 606TX by its id
  (`tower_id` on `/provision`). Its temperature and humidity join the
  Atlas's station as the indoor reading (`tower_indoor=1`) or as extra
  sensor 1, and a neighbour's sensor of the same model stays ignored.
  The relay's `/status` lists the last eight sensors it heard, with
  their ids. These sensors have no barometer, so they bring no pressure.
  Reflash from the web flasher without erasing to get it.

### Changed
- **One alert per ladder.** When several rules on the same field and
  direction cross on one reading, only the highest (for "above") or
  lowest (for "below") sends, so a gust from 6 to 21 mph sends your 20
  mph alert, not your 10, 15 and 20 together. If that alert fails to go
  out, the whole ladder stays armed to try again.
- **Tonight's low, corrected for your station.** The freeze card, the
  frost line in the morning report and the outlook use the forecast low
  adjusted by how that forecast has scored at your station, when there
  are enough scored nights, and say "adjusted for your station" when
  they do. The forecast's own high and low in the outlook stay as
  issued.
- **"Frost possible tonight" on the freeze card** on a 33 to 34°F night.
- **Live Activity updates reach their own station's card.** With two
  stations, each card now shows its own station (an app older than 2.8
  still receives every update, as before).

### Fixed
- **One bad reading no longer blanks a day of history.** A weather
  service that sent text such as `--` where a number belongs had it
  stored as text, and the 24-hour history then carried that text for a
  day, which the apps could not read. Number fields now store a number
  or nothing, and the history cleans up any text already stored, so the
  apps' "vs yesterday" and "vs forecast" figures fill in again once the
  server is updated. A stored infinity no longer fails the whole window.
- **Rain today for a gauge that only counts up.** On the display, an SDR
  or LilyGO station's day and hour totals come from the rain ledger, as
  they do everywhere else.
- **The outlook email retries properly.** With the mail server down, an
  email-only outlook logged an alert and fired your webhooks on every
  retry; both now wait until the outlook is actually delivered.

## [2.7.1] — 2026-10-21

### Fixed
- **The freeze card arrives in the evening, from your forecast.** The
  Freeze night card on the lock screen read Open-Meteo's low whatever
  forecast you chose, so on a night The Weather Company called 31°F and
  Open-Meteo 36°F it never opened, and the first word of frost came from
  the station in the small hours. It now reads tonight's low from the
  forecast your outlook uses ("Forecast from", `outlook_source`), and
  falls back to Open-Meteo only when that source has filed no forecast
  for the night in the last day. The card shows the low it used, and the
  log names the source. Thanks to Doren for the report.
- **Frost possible tonight.** Frost forms on plants with the air a few
  degrees above freezing on a clear, calm night, so a forecast low of
  34°F or under now opens the card, with "Frost possible tonight" on its
  opening alert; 32°F or under is still "Freeze tonight". The bands are
  judged on the whole degree the alert prints.
- **One freeze card per place.** Stations in the same yard (within a
  kilometre, the rule the weather alerts follow since 2.7.0) share one
  card instead of one each. The place's first station leads it, any of
  its stations reading 36°F and falling can open it, and if the lead
  stops reporting another station there carries the card on. Two cards
  for one yard both showed whichever station had updated last. A card
  open during the upgrade carries on as the place's card, with no second
  start.
- **A card opened on the forecast stays open.** A card opened at 6 PM
  while the air was still in the 40s ended an hour later as "warmed up"
  and opened again on the next check. The warm-up end now counts only
  once the night has read 36°F or under.
- **A frost line in the morning report and the outlook.** When your
  forecast's low for the coming night is 34°F or under, the report says
  so in one line at the head of its forecast text ("Frost possible
  tonight, low 33F." or "Freeze tonight, low 30F."), in the email, the
  notification and the stored report. The morning report reads tonight,
  not this morning.

## [2.7.0] — 2026-10-17

### Added
- **Water balance: every day's evapotranspiration, kept.** The server
  now stores each station's reference evapotranspiration (ETo) for every
  complete day, in inches. A day whose readings cover at least 20 hours
  uses Penman-Monteith from the station's own sensors; otherwise it uses
  Hargreaves from the day's high, low and the station's latitude; a day
  with neither has no value, never a zero.
  `GET /api/devices/{mac}/water-balance` answers a window of up to 400 days
  with each day's ET, rain and running balance, weekly and monthly
  totals and which method produced them, and `water-balance.csv`
  exports the same. Yesterday is stored shortly after midnight; older
  days are worked out the first time they are asked for, a month inline
  and the rest in the background. The Watering call reads the same
  stored values, so the two always agree. A stored day is worked out
  again when readings land on it later (an import, a relay's backlog),
  when the station moves, or when its source corrects its coordinates.
  ET needs the station's location.
- **A station logbook.** Each station keeps notes with a time (which
  can be in the past), up to 280 characters and an optional field
  ("gauge cleaned", "moved the sensor"), so a jump in a chart has its
  explanation beside it. `GET`/`POST /api/devices/{mac}/logbook`,
  `PATCH`/`DELETE .../logbook/{id}` and `logbook.csv`; reading takes any
  token, writing takes the owner token or a write link. Saving a
  calibration writes an automatic entry for each field that changed, and
  moving the station writes "Station location changed". The public
  History page can show the markers and the list when the owner turns
  that on (off by default).
- **Every forecast source, scored against your yard.** Every six hours
  the archive now files Open-Meteo's GFS, ECMWF and ICON models beside
  its best match and The Weather Company, and
  `GET /api/devices/{mac}/forecast-accuracy` gains a `sources` block:
  each source's scores by lead day, how long it has been collecting, the
  source you use, and the best one for this station by a stated rule
  (the smallest typical miss on highs and lows one and two days out,
  compared on the days the sources share). Rain counts rainy days
  caught and false alarms. It needs about ten days of archive before it
  ranks. Every earlier field is unchanged. A Weather Company key the
  upstream refuses is left alone for a day or until it changes.
- **A stable API for your own clients.** `API.md` names the endpoints
  and fields a third-party client can rely on (version, devices,
  current, history, forecast, recent alerts), their units and null
  rules, and the promise: within a major version a stable field is never
  removed, renamed or retyped. A test holds the server to it.
  `GET /api/version` gains a `capabilities` list, starting with
  `"stable-api"`, so a client can check before it relies on it.
- **Alert history names the report it announced.** `/api/alerts/recent`
  rows carry `report_id` for a morning report, outlook, storm summary or
  sky note, so the apps' new Reports tab opens that exact report instead
  of matching by time. It is null for other alerts and for older rows.
- **The public page keeps itself warm.** With `PUBLIC_DASHBOARD` on, the
  server rebuilds the page before its cache runs out and refills it
  within seconds of a sharing change or a restore, so a visitor never
  waits on a cold build or sees an old copy. It never spends more than a
  quarter of its time on this, however slow the box. A page build of
  3 seconds or more is logged with its duration and why it ran.

### Changed
- **One smart alert per place.** Stations within 1 km of each other
  (by the location you set, else the source's coordinates, else the
  server's home) are one place, and a weather alert they would each send goes out once,
  from the first station, with "Also seen at ..." for the others. A
  sibling that crosses the same line within 30 minutes stays quiet. This
  covers frost, heat, pressure and temperature drops, wind ramps, pipe
  freeze, outflow, fronts, first frost and lightning. Lightning
  detectors at one place share one episode: one opening alert, and one
  all clear, which waits until no station of the place has heard a
  strike, near or far, for 30 minutes. Battery, sensor, leak, device and
  source alerts and your own threshold rules stay per station, and a
  lone station behaves exactly as before.
- **Android notifications are data-only.** The FCM message now carries
  title, body, route, server and alert tier as data at high priority, so
  the Android app draws it on the right channel in every state and a tap
  opens the right screen.
- **Weather Underground gets the whole reading.** The upload sends the
  station's full current reading (the same one the dashboard shows,
  nothing older than a few minutes) instead of only the partial post
  that happened to open the minute. An AcuRite Atlas heard over the air
  sends temperature and humidity, wind and rain, and UV and light in
  separate messages, so WU graphed it in patches and its current card
  could show wind alone. A gauge that posts only its lifetime rain
  counter now sends WU its hourly and daily rain, measured up to the
  post's own time and within its own day. Thanks to matt151617 for the
  report (issue #8).
- **Fields a station has never reported are hidden on every public
  page.** The front page, History, Records & climate and Storms leave
  out cards, columns and tiles for fields the station has never sent (a
  thermometer-only station no longer shows empty wind, pressure and rain
  charts), and Storms is offered only to a station that reports rain. A
  field that is quiet now but reported before stays, and a shared
  barometer keeps the pressure card.

### Fixed
- **The LilyGO relay forwards the Atlas's UV and light again.** The
  relay dropped both from the Atlas's UV and light message, so an Atlas
  heard by a LilyGO board had no UV or solar. A new board setting,
  `atlas_uv_lux_broken`, leaves them out for an Atlas whose light sensor
  has failed and repeats a stuck reading; every other reading still
  posts. A reading that overflows to infinity is now dropped instead of
  sent as null. Thanks to matt151617 for the report (issue #8).
- **With the history throttle on, rain still counts.** Under
  `INGEST_MIN_INTERVAL_SECONDS`, a post whose only change was a rising
  rain counter was coalesced away, so the dashboard and WU missed the
  rain. A moved counter is now always stored; a dry station coalesces as
  before.
- **A post without coordinates keeps the station's last ones** instead
  of blanking its position.
- **The daily series rounds rain to three places,** so a counter-only
  station's day no longer reads 0.11999999999999744.
- **Records & climate's difference from normal matches the numbers
  shown** ("72° vs 88°" now reads -16, not -17).

## [2.6.1] — 2026-10-12

### Fixed
- **A long storm no longer holds up your alerts.** On a server that sends
  through the hosted push relay, a storm's lock-screen card is updated
  every few minutes, and a day-long storm spent the relay's daily
  allowance; the relay then refused rain alerts and the morning report's
  notification until midnight UTC, when they all arrived at once. Card
  updates now send only when the card's numbers changed (or to keep it
  from going stale), and the relay gives lock-screen cards their own
  allowance, so they can never use up the one alerts depend on.
- **The morning report does not arrive in the evening.** A half of the
  report that keeps failing stops retrying six hours after its time, the
  same limit as a first send, instead of landing at 8 PM.
- **An ended storm's card stops its clock.** The final update carries the
  time the storm ended (`endMs`), and the 2.6.1 app shows a fixed duration
  instead of a clock that kept counting under "Storm ended".
- **Worth sharing says when.** A finished dry spell names its months
  ("18 DAYS. NOT A DROP. SEP 2026."), and The Comfortable Months counts
  most in its own season instead of leading in October.

## [2.6.0] — 2026-10-10

### Added
- **The morning report reads the same forecast as the outlook.** Its
  "Today" block now comes from the outlook's forecast source, so a
  server set to The Weather Company carries the written forecast in the
  morning email, the stored report and both apps, the same as the
  evening outlook. It used to read Open-Meteo whatever the setting said.
- **A second outlook time.** The outlook can arrive twice a day, for
  example tomorrow's at 10 PM and today's at 6:30 AM. Each time
  describes the day its own hour says (before noon today, from noon
  tomorrow); two times on the same side of noon send the one report
  once. Set it under Quiet Hours in the app.
- **Charts continue into the next hours.** `GET /api/forecast/hourly`
  answers Open-Meteo's hourly model at a station, in the station's own
  units, and the apps draw it as a dashed line after the last reading.
- **The yard correction works for The Weather Company.** Its forecasts
  are archived now, so a server reading TWC builds a correction like an
  Open-Meteo one. Without a Weather Underground key the correction says
  so instead of staying empty.
- **"How Hot Is Hot?" climbs as high as the station's summers do.** The
  heat ledger picks its steps from the station's own climate: a desert
  station's ladder reaches 115 and 120°F, a cool coast's starts at 70.
  A station with under two months of history keeps the 80 to 110 ladder.
- **Lightning on a map.** A station with a lightning detector shows each
  strike as a ring at its distance (the detector measures distance, not
  direction), coloured by age from white to dark red, with a count per
  age, a distance-over-time strip and a line saying whether the storm is
  approaching, holding or moving away. The public page draws it on an
  OpenStreetMap basemap centred on the point the station map publishes,
  and plain rings when the station is not on the map. The apps show it
  under the lightning charts. `GET /api/devices/{mac}/lightning/strikes`
  serves it: the owner gets the station's position, a guest only the
  published point.
- **A lightning alert at the distance you choose.** The lightning alert
  has its own switch and a "within N miles" setting (any distance by
  default, as before). Only a strike at or inside the distance alerts;
  every strike still restarts the 30 minute all-clear clock. Until you
  set the switch it follows Weather watches, so nothing changes for a
  server that has not touched it.
- **More public pages.** With the public dashboard on, the page now
  links History (7 days, 30 days, a year), Records & climate (highs and
  lows by period, today against the NOAA normals, the year's climate
  table with each month's coverage), Storms (the 50 most recent, with a
  fixed address for the latest one) and Reports (NOAA-format monthly and yearly summaries
  at fixed "latest" addresses, and each year's daily summary as CSV).
  They publish the station's own measurements and, on Records & climate,
  the NOAA normals; stations are named by a public id, never the MAC, and
  no coordinates or settings appear.
- **The public page links to the station's map pin** when the station
  is on the station map.

### Fixed
- **Storm Compare counts every rain counter once.** A station that
  posts both counters, switches midway, or sends a garbled or negative
  reading is measured from every usable reading, and a window with no
  usable reading says the station was not measuring instead of 0.00.
- **Each archived forecast names where it was fetched for.** Forecast
  skill compares a station only with forecasts for its own location.
- **A deleted station's numbers do not come back.** A history import or
  rollup still running during a device delete could refill its caches.
- **A restore waits for the nightly thinning and a running backup.**
  Both now count as open connections, so a restore no longer swaps the
  database under them.
- **The morning watering call runs on its own.** A slow webhook no
  longer holds up the alert checks.
- **Imports read their files without stalling the server.** The CSV
  header and the WeeWX summary are read off the event loop, and an
  upload whose client hangs up is removed.
- **`bin/upgrade.sh --request` installs the image it vetted, or
  nothing.** A compose file pointing at another image is refused.
- **Sensor checks count dew point and feels like.**
- **Turning map sharing off reaches the next visitor at once.** The
  public page's cache follows the sharing settings: a page built before a
  change is never served after it, fresh or stale, and a request already
  being built when sharing is turned off answers "not found".
- **The morning report and the outlook describe the day they name.** An
  overnight forecast issue no longer hands over yesterday's text, and a
  missing day reads as unavailable.
- **Turning the outlook off turns its second time off too,** including
  from an older app.
- **A rain counter that drops out for a reading cannot count rain
  twice,** and a lagging copy of a counter catches up instead of adding.
- **A cancelled request keeps its database connection counted until it
  closes,** so a restore cannot start under it.
- **A malformed stored coordinate is treated as no position** instead of
  failing the lightning, map or public page.
- **Rule alerts in the history name their rule** (`rule_id` on
  `/api/alerts/recent`), so the Mac app pairs each one exactly.

### Changed
- **`PUBLIC_DASHBOARD` now publishes more.** Turning the public page on
  also publishes the History, Records & climate, Storms and Reports
  pages and the yearly CSV (all opt-in with it, all 404 while it is
  off). Their addresses are listed in `AGENTS.md`'s open routes.
- The operator table in `AGENTS.md` names every update option
  (`UPDATE_REQUEST_FILE`, `UPDATE_CHECK`, `LOG_FILE`, the
  `AUTO_UPDATE` settings).
- The WeeWX extension installs from a checkout of this repository; its
  README no longer points at a download no release has carried.

## [2.5.2] — 2026-09-28

### Fixed
- **A threshold rule is only offered for retirement to a watch that is
  switched on.** With smart alerts off, a frost rule could be offered for
  retirement in favour of the frost watch, and one tap left no frost
  alert at all.
- **Rain from interval imports adds up across imports.** A day split
  across two CSV or WeeWX imports kept only the larger half, and a
  duplicated row in a CSV was counted twice. Each import now rebuilds
  the days it touched from the rows actually stored. To repair a day
  imported before 2.5.2, import the same file again.
- **The watering call does not count a day the station barely covered.**
  A day with a single reading looked like a day with no evaporation, and
  a morning of such days gave a confident "skip", webhook included.
- **The yard correction says where it was learned.** It is learned at
  the server's forecast station and is no longer handed to a station
  more than 25 km from it; a forecast source that is not archived
  (Weather Underground) answers that it cannot be corrected instead of
  an empty list.
- **The 24 hour strip counts what the server received.** An import, or
  a relay flushing a backlog after an outage, no longer paints the
  missing hours as healthy.

## [2.5.1] — 2026-09-28

### Fixed
- **Source alerts say what the day looked like again.** In 2.5.0 a
  source-down alert lost its 24 hour summary and a recovery lost how
  long the source was out.
- **A CSV mapping that would import nothing is refused.** An empty
  mapping, a misspelled column or the time column mapped as a reading
  used to report success and store readings with no values, which a
  corrected import could then not fill. Both CSV doors now check the
  mapping against the file's header first, and a row with no reading is
  skipped.
- **The update request file can never replace something vital.**
  `UPDATE_REQUEST_FILE` pointing at the database, its `-wal`/`-shm`
  files, a pre-upgrade snapshot or `.env` is refused, and the Update
  button is not offered until the path is fixed. A second tap for a
  release already requested takes no second snapshot, and a folder the
  server cannot write is reported before the snapshot rather than after.
- **A restore or a deleted station takes its 2.5 state with it**: the
  arrival strips, the sensor checks and refusal counts not yet written.
- **Rain Start off means off**: a countdown already showing ends, and
  the next few hours line stops using a prediction from before.
- **Only the owner's token can force a new nearby-station search**,
  which spends the owner's Weather Underground quota; a guest or share
  token is served the stored list.
- A station Weather Underground stops listing leaves the nearby list;
  accepted and refused readings in Sensor checks cover the same days;
  the CSV door reserves room for narrow files before the upload; the
  nearby readings are indexed by time.

## [2.5.0] — 2026-09-27

### Added
- **Every station gets its own 24 hours.** `/api/devices` now carries
  `arrival_24h` for every station: its day drawn from when its readings
  actually arrived, on a five minute grid. A station fed from your own
  network (a relay board, the WeatherLink Live bridge, a local Ecowitt
  push, your own script) has no poller and so had no health strip at all;
  it has one now. A polled station gets its own too, with its source's
  outages laid over the quiet hours, so an hour the vendor was down reads
  as the vendor's and an hour the device alone went quiet reads as the
  device's. A gap only counts against a station while this server was
  demonstrably running. The apps draw it as the footer of the Today card.
- **Nearby Weather Underground stations, on demand.** With a WU key,
  `GET /api/neighbors` finds the stations within 25 km and
  `GET /api/neighbors/{id}/history` fetches their recent days, kept in
  their own tables so they never raise an alert, a record or a share
  upload. Nothing polls: the apps fetch only when you open the Compare
  card's nearby row, and draw up to three as dashed lines. WU's own
  quality flags are honoured and your own WU station is never offered
  back to you.
- **A sensor that runs away from the street says so.**
  `GET /api/neighbors/check` compares the last day's hourly means against
  the median of the neighbours that passed WU's quality check, and flags
  a field only when the gap is large and keeps one sign for hours: a
  radiation shield in the sun, an aging hygrometer, a barometer never
  calibrated.
- **One storm, every station.** `GET /api/storms/compare` measures a
  storm's window at every weather station by the storm summary's own
  rules, so a Davis and a Tempest a few feet apart can be read side by
  side. A station with no rain counter in the window has no total rather
  than 0.00.
- **Leak detectors alert.** Ecowitt WH55 leak channels have been stored
  since 1.9 with nothing watching them. A wet channel now sends a `leak`
  alert (warning tier, it breaks quiet hours) and a `leak_cleared` when it
  dries. It is not behind the smart-alerts switch: a leak detector is a
  sensor bought to be told.
- **Rules that duplicate a built-in watch say so.**
  `GET /api/alerts/rules/overlaps` finds enabled rules the alert history
  shows firing beside a matching built-in watch (a temperature-below-33
  rule and the frost watch, a gust rule and the wind ramp), at least twice
  in 90 days, and the apps offer to turn the rule off.
- **Sensor checks.** Readings the plausibility bands refused (a 255 mph
  gust is a faulting anemometer) used to be logged and forgotten.
  They are now counted per station, day and field, and
  `GET /api/devices/{mac}/sensor-health` pairs them with what was stored
  over 30 days. Ingest gains no write per reading.
- **"Next few hours here."** `GET /api/nowcast` serves what the rain
  nowcast currently expects, and the apps compose it with the station's
  own last hour and the forecast into one line under the hero: "Rain
  expected around 7:40 PM, cooling about 4° an hour, pressure falling."
- **Which years you already have.** `GET /api/devices/{mac}/coverage`
  answers per year and month from the daily rollups and the import
  ledger, and the import page draws it, so the next import can be aimed
  at the gap.
- **The watering call.** `GET /api/devices/{mac}/watering` weighs a week
  of your own rain against reference evapotranspiration (FAO-56
  Hargreaves, from the day's high, low and your latitude, so it needs no
  solar sensor) and says water, go light, or skip. Every morning at 05:00
  local the call goes to your webhooks as a `watering` event, for an
  irrigation controller or a mower schedule. Days the station did not
  measure are left out, never counted dry.
- **The forecast, corrected by your yard.**
  `GET /api/devices/{mac}/forecast-correction` turns the forecast
  scorecard's measured bias per lead into an offset for the high and the
  low, learned over 45 days and only where the bias is at least a degree.
  The apps keep the forecast's own numbers and add a YARD line beside
  them.
- **Map location: "City" is your real town, and you can place the pin
  yourself.** City is now the centre of the nearest town of 15,000 or
  more from a bundled GeoNames gazetteer (no geocoding call leaves your
  box), and the beacon carries its name ("Chandler, AZ"). A new "a place
  you choose" puts the pin where you tap, at most 100 miles from the
  station.
- **The Update button works off Fly.io, if you opt in.** Set
  `UPDATE_REQUEST_FILE` to an absolute path and, on a Docker or bare
  install, the button writes the release tag it vetted (for example
  `v2.5.0`) to that one file instead of refusing. The server runs no
  command: a watcher you run on the host (a systemd path unit, a launchd
  `WatchPaths` job, cron) does the upgrade. The same gates as on Fly apply
  first, the tag is strictly `vX.Y.Z`, and the file is replaced whole.
  `/api/version` now reports `one_tap` (`fly`, `request_file` or null) and
  any `update_request` still waiting. The README has a Docker Compose and
  systemd example and a native macOS launchd one. Proposed, tested and
  the macOS example contributed by adam8833 (issue #5).

### Changed
- **CSV imports stream to disk.** `POST /api/import/csv/file` takes the
  file itself as the body (up to 512 MiB, the WeeWX door's limit) and
  sorts an out-of-order file through a throwaway SQLite file beside it,
  so a decade of readings never sits in memory. The JSON door and its
  16 MiB limit stay for older apps.
- **`/api/sources` says how many stations each source feeds**, so the
  apps can show a source whose keys were wrong from its first poll and
  never made a station.
- **`/api/update/check` answers in `/api/version`'s shape.**

### Fixed
- **A failing poller stopped re-announcing its outage.** With smart
  alerts off (the default), every tick cleared the watchdog's memory of
  what it had already said, so a poller down for an hour re-sent its
  alert on every tick.
- **The 24 hour source record is written on a box with no alert
  channels.** It was written after the alert tick's channel check, so a
  box with no email, push or webhook never kept one.
- **Options in `.env` work on a bare install.** Every option read outside
  the settings object came straight from the process environment, which
  Docker fills from `.env` and a bare `uvicorn` does not, so a value set
  only in `.env` was silently ignored outside Docker. Among them
  `UPDATE_REQUEST_FILE`, `AUTO_UPDATE` and its `_MIN_AGE_HOURS` and
  `_IMAGE_REPO`, `UPDATE_CHECK` and `_REPO`, `ALLOWED_HOSTS`, `DEBUG`,
  `LOG_FILE`, `MAX_REQUEST_BYTES`, `CAPTURE_TOKEN` and the capture
  database path, and the FCM settings. They all read the environment
  first and `.env` second now, like every other setting (`app/envfile.py`
  is the one door). Found by adam8833 (issue #5).

## [2.4.2] — 2026-09-25

### Fixed
- **The Update button tells a self-hoster how to update.** One-tap update
  swaps a Fly.io machine's own image, so on a Docker or bare install it can
  never work, yet pressing it said to create a Fly deploy token, which
  cannot help a server that is not on Fly (and the apps then offered to
  store one). Off Fly the server now answers that one-tap is Fly-only and
  names the upgrade that works there: `./bin/upgrade.sh`, or
  `git pull && docker compose pull && docker compose up -d`. `AUTO_UPDATE=1`
  off Fly logs the same at boot instead of asking for a token. The README
  says so too. Thanks to adam8833 for the report (issue #5).

## [2.4.1] — 2026-09-23

### Fixed
- **An embedded dashboard fits its frame again, and can shrink.** The
  `/embed` page tells the site that frames it how tall to be, and it was
  measuring the frame instead of the cards: inside an iframe the page's
  scroll height is never smaller than the frame itself, so it reported
  the embedding page's fallback height straight back. A frame could grow
  but never shrink, which left a tall empty band under the cards
  whenever the content got shorter (a narrow moment, or the records
  strip absent from a cold rebuild). It now measures the content and
  follows it both ways. Nothing to change on the embedding page.

## [2.4.0] — 2026-09-22

### Added
- **A day of health for every source, and a verdict about whose fault it
  was.** A station that stops updating looks identical whatever the
  cause, so the server now keeps a rolling 24 hours per source and says
  which leg of the chain broke: the service not answering, the station
  having nothing new while the service answers fine, or trouble on this
  server. It rides on `/api/devices` and `/api/sources` as one character
  an hour, the apps draw it as a strip under the source line, and an
  hour nobody was watching is drawn as absent rather than as healthy.
  The not-reporting email now says what the day looked like, and the
  recovery email says how long it was out.
- **Severe weather alerts, one family at a time.** The National Weather
  Service relay was all-or-nothing: a Flood Watch reached you exactly as
  loudly as a Tornado Warning, and the only control was a switch that
  turned every alert off. Eleven families — tornado, thunderstorm, flood,
  tropical, winter, heat and cold, wind and dust, fire weather, air
  quality, marine and coastal, and everything else — can now be muted
  one at a time on `PUT /api/alerts` (`nws_families`, the muted set), and
  the same setting is what the apps read, so a family muted once is muted
  on the phone, the widget, the Mac and the watch. `GET /api/alerts`
  hands back the catalogue so the apps never keep their own copy of it.
- **A warning and a watch no longer sound the same.** The app carries two
  tones of its own, a rising pair said twice for the urgent tier and a
  softer falling pair, mixed quieter, for a watch or an advisory. The
  quietest tier keeps the system sound. A phone whose app predates them
  falls back to the sound it has always played.
- **A watch is quieter than a warning.** Every relayed alert used to
  arrive time-sensitive and through quiet hours. Now the product class
  decides: a Warning still breaks through, a Watch wakes you without
  punching through Focus, an Advisory is an ordinary notification, and a
  Statement waits for the morning.
- **A station whose only rain counter is the day's now reads the
  ledger too.** That tier (a Tempest) re-scanned about half a million
  index rows on every `/current`, which on a small box measured between
  half a second and three seconds cold. The per-day ledger the live fold
  already keeps answers the same question in one primary-key range read;
  the scan stays as the fallback for anything the ledger cannot answer.
- **Report emails in a theme you choose.** Dark as before, light, follow
  the sky (dark after sunset at your station, light after sunrise), or
  follow your device. One setting under Quiet hours and reports, applied
  to the morning report, the outlook and storm summaries alike. Follow
  your device sends the light card with a request to darken it, which
  Apple Mail honours and Gmail's web client ignores; the setting says so
  rather than promising what the wire cannot deliver.
- **Three more networks to share with**: Met Office WOW, AWEKAS and
  OpenWeatherMap, beside the four that were already there. Each one gets
  its own units at the boundary (WOW imperial, AWEKAS metric,
  OpenWeatherMap SI) and each one's own published rate floor, because
  sending faster than a network asks is how a station gets blocked.
- **Per sensor calibration.** `GET/PUT /api/devices/{mac}/calibration`
  corrects a station's readings the way every other weather system does:
  an offset for a thermometer that sits warm, a scale for a rain gauge
  that under-collects. Applied wherever a reading is stored, the cloud
  pollers included, so the rollups, records, alerts and exports all
  agree with the number on the screen; a dew point or feels-like the
  console computed from the raw reading is derived again from the
  corrected one, and what was applied rides in the row so any reading
  can be turned back into what the sensor actually said. Corrections
  change the future, not the past, and the route says so. The tables
  ride the config backup with the rest of the station's preferences.
- **Nine more derived numbers**, on `GET /api/devices/{mac}/derived`.
  Vapour pressure deficit, humidex, Steadman's apparent temperature (the
  one with wind in it, so it answers on the spring days heat index and
  wind chill both ignore), the convective cloud base, and an EPA AQI
  from PM2.5 that names its own window instead of implying the 24 hour
  one. Plus four that add the day up rather than reading it: wind run,
  sunshine hours against a clear-sky envelope, Utah-model chill hours
  (which can go down on a warm afternoon, and should), and reference
  evapotranspiration by FAO-56 Penman-Monteith for the stations whose
  console does not compute its own. Each is omitted, never zeroed, when
  the sensor it needs is absent.
- **Soil, where you can see it.** Moisture and temperature probes
  (Ecowitt WH51 and WN34) have been stored since 1.9 and shown nowhere.
  The dashboard now draws a card for the channels that actually
  reported, with a bar and a plain word beside the number, and the range
  runs to all eight channels instead of stopping at four. A station with
  no probes draws nothing at all.
- **Bring your history with you.** `POST /api/import/weewx` takes a
  `weewx.sdb` uploaded as the request body and imports the `archive`
  table, converting every row from its own `usUnits` so a database that
  changed unit system part way through its life still lands correctly.
  `POST /api/import/csv` does the same for anything else that exports
  one, with a column mapping you supply, because there is no standard.
  Both are paced and cancellable, both re-run for free, and a reading
  the file does not have stays missing rather than importing as zero.
  `GET /api/import/csv/fields` hands the apps the mapping catalogue so
  they never keep their own copy, and interval rain from a WeeWX
  archive is summed per local day into the day counter the station
  would have posted, so an imported rainy day has its total.
- **When the weather changed, not just what it did.** `GET
  /api/devices/{mac}/changes` reads the station's own rows and returns
  the moments it turned: rain starting and stopping, a wind shift, the
  barometer changing direction, the window's high and low, clearing and
  clouding over. Rain comes from the day counter moving rather than the
  trailing hour total, so "stopped" is not fifty minutes late, and a
  counter that falls is midnight rather than negative rain. A wind shift
  is a vector mean against the previous half hour, because a scalar mean
  of 350 and 10 degrees is 180, which is the opposite way. Sun
  transitions need coordinates and a sustained crossing, so one cloud
  writes nothing. Each entry carries the instant, a sentence, and where
  there is a number, the value with the unit it is in, so an app can say
  it in whatever units its reader uses. Also an MCP tool
  (`weather_changes`), and it answers on a server with insights off
  because it reads raw observations.
- **The weather watches can be switched on.** Lightning proximity with
  an all clear thirty minutes after the last strike, frost and heat
  warnings, a rapid pressure drop, the season's first frost, and low
  batteries or a sensor gone quiet have all been in the server since
  1.8. Every one of them sat behind `SMART_ALERTS`, which defaults to
  off and which no app could set, so on most servers they had never
  fired at all. `PUT /api/alerts` now takes `smart_alerts`, the apps
  draw a switch for it under Rain and heat, and `GET /api/alerts`
  reports the effective value. A server whose owner set the environment
  variable keeps exactly what it was told; the switch simply overrides
  it once somebody touches it. It rides the config backup like every
  other preference, because a restore that quietly turned these back
  off would be the worst version of an old bug here.
- **A test push.** `POST /api/push/test` sends a one-off notification to
  the devices registered with this server, the way `POST /api/alerts/test`
  has always sent a test email — the only way to prove push before this
  was to invent a threshold rule the weather would cross and wait.
  `{"kind": "live_activity"}` starts a short-lived test Live Activity
  instead, which exercises the separate push-to-start token. Owner token
  only, one attempt per minute, and it says how many devices it reached.

### Changed
- **A WeatherLink Live that moves is followed.** The poller and the Mac
  app learn the gateway's own hardware id from its answers while the
  address works, and if that address goes quiet for ten minutes they
  sweep the rest of the /24 and move only to the box reporting the same
  id. A neighbour's gateway answers the same URL with the same shape, so
  an address alone is never enough to move on. Off with
  `WLL_REDISCOVER=0`; the wait is `WLL_REDISCOVER_AFTER_S`.
- **A database backup no longer sets off the disk alarm.** The
  watchdog skips its tick while a backup, a restore or a pre-upgrade
  snapshot is copying the database, a rise has to be seen on two
  consecutive ticks before it alerts, and a backup that would push the
  volume past the warn line goes to the temporary directory instead when
  there is room there. A falling reading still clears at once.

### Fixed
- **Report and summary emails no longer arrive in the wrong colours.**
  The HTML emails carried no `<head>`, so Apple Mail decided the colour
  scheme message by message and could paint a light background under a
  card drawn for dark. Both shells now declare the scheme they are
  painted in.

## [2.3.0] — 2026-09-18

### Added
- **The outlook report and the storm summary email in the morning report's
  dress.** Both now ride as HTML with the plain text as the alternative:
  the day and its sky, the numbers as tiles, the sun times, the provider's
  own forecast prose, and the credit; the storm summary shows when it
  rained and its total, peak rate, gust and temperature range as tiles.
  Threshold and device alerts stay plain text. `app/email_card.py` holds
  the shared palette and shell.
- **The outlook push carries the forecast.** The notification used to say
  "Thunderstorms, 81/63, 91% precipitation" while the email carried the
  narrative; now the push carries the narrative too, cut at a sentence end
  well inside the 4 KB push limit.

- **A switch for severe weather pushes, and warnings only.** The server
  relays Severe and Extreme National Weather Service alerts as urgent
  pushes, and until now nothing could turn that off: the app's Severe
  weather toggle governs the dashboard banner and the widget triangle on
  that device only. `nws_push` (on unless turned off) and
  `nws_warnings_only` on `PUT /api/alerts`; the apps' new Severe weather
  door writes them.
- **A reissued NWS alert no longer pushes again.** The Weather Service
  mints a new id for every update of the same alert, so an extended Flood
  Watch pushed twice and one Extreme Heat Warning pushed five times in
  three days. An Update or Cancel whose references name an alert already
  pushed is recorded without a push.

- **A note on a threshold rule, and a push that names its rule.** `note`
  on `POST`/`PATCH /api/alerts/rules` (up to 120 characters, one line) is
  appended to the alert body: "Rain Rate is 0.12 in/hr (> 0.1 in/hr). Park
  the 115H". The push carries `route: rule/<id>`, so the app can open
  whatever the phone keeps for that rule; the push itself never carries a
  link. The note rides in config backups.

- **Tapping a storm summary push opens its Storm Report, and the sky note
  has a page of its own.** The Storm Report is filed before the summary
  goes out and the push carries its route. The sky note is stored as a
  report of kind `sky` (the verdict, the sun and moon, the readings and the
  reasons behind the call) and its push opens that page. `GET
  /api/reports` lists the new kind.

- **Share on the map.** An opt-in switch (`GET`/`PUT /api/map`, owner
  token) puts the station on the shared map at maps.zasder.com: every ten
  minutes the server signs a beacon with the location snapped to a 0.5 km
  grid, the outdoor conditions, and a display name and visit link only if
  you turn them on, and posts it to the directory (`MAP_DIRECTORY_URL`,
  default `https://maps.zasder.com`). Switching off sends a signed
  withdrawal; beacons expire after three hours on their own. The station
  id is a hash, never the MAC; indoor and air-monitor readings never
  leave the server. `POST /api/map/test` sends one now. The directory
  itself ships in `map-directory/` so a club can run its own.
- **Today's highlights.** `GET /api/devices/{mac}/highlights` ranks
  today's high, overnight low, gust, rain and humidity against the
  station's own daily rollups for the same time of year, across every
  year on record: "Hottest mid-September day in 8 years", "Hotter than
  94% of mid-September days here", "No rain in 47 days". Records and
  rankings from your record, never a made-up normal; empty under two
  years of rollups and on an ordinary day. The apps show the lines under
  the hero.

- **`last_rain_day` on the highlights payload:** the last day with
  measurable rain in the station's rollups, for the apps' "when did it
  last rain" Siri answer.

- **The storm watch on the lock screen has its own switch.** `storm_live_activity`
  in the alert preferences (on by default, `GET`/`PUT /api/alerts`). The
  Live Activity used to follow only the storm-summary master switch, so
  choosing email-only summaries still put the card on the lock screen.
  Off gates the start; a card already up keeps updating and ends normally.

- **Map signing key rotation.** `POST /api/map/rotate` mints a new key
  and sends the directory the old key's blessing of it; every beacon
  carries the proof until the directory acknowledges. `GET /api/map`
  reports the public key and whether a rotation is pending. The directory
  (`map-directory/`) gained the matching check, a 16-station cap per
  server, `GET /v1/stats`, `GET /v1/stations/{id}`, an operator blocklist
  (`MAP_ADMIN_TOKEN`, `/admin`), and a strict Content-Security-Policy with
  the page's code moved out of the HTML.

- **Map location as a three-way choice, and the link is your own public
  page or nothing.** `location_precision` on `/api/map` is `exact`,
  `area` (a 0.5 km grid, the default) or `city` (a 10 km grid); the beacon
  carries `precision`. The typed visit link is gone: `visit_public_page`
  links the server's own public page, offered only while that page is on
  and the server knows its https address (`PUBLIC_BASE_URL` or Fly), and
  dropped from the next beacon the moment the page is turned off.

- **How accurate is the forecast here.** `GET /api/devices/{mac}/forecast-accuracy`
  scores the forecast archive the server has been filling since 1.8
  against the station's own readings, one row per lead time, and the
  Reports pane has a page for it. Bias is signed forecast minus measured,
  so a positive number means the model promised more than the backyard
  delivered; the mean absolute error rides beside it, because a model that
  is eight degrees high half the time and eight low the rest has no bias
  and is still wrong. Today is never scored, a station with no rain gauge
  has no rain calls to grade rather than a perfect record, and a lead
  nobody filed reads as empty rather than flawless. `available: false`
  means the archive has nothing to score yet, which on a fresh server is
  simply the truth: a forecast cannot be verified after the fact, which is
  why the collector shipped a release before anything read it.
- **The pins on the shared map show the reading you came for.** Temperature,
  feels like, rain today, rain rate, wind, gust, humidity, dew point,
  pressure or UV, chosen from a row of chips in the app and on
  maps.zasder.com. Every one of them already rode the beacon, so the
  switch costs no request and no server change. Each reading is banded on
  its own scale, because two inches of rain is not "hot" and a 70F dew
  point is not "warm", it is oppressive. A station that does not measure
  the reading you picked gets a plain grey pin and the caption counts it
  out loud, so a missing sensor never reads as a dry gauge.
- **Tapping a day in the six-day forecast reveals that day's written
  forecast.** The prose was already in the payload the strip is built
  from, so this costs no extra call. Each written half now carries the day
  it belongs to, sent as a date rather than a position, so a day the strip
  could not draw cannot shift Tuesday's forecast onto Monday. Only days
  with prose behind them offer the tap, which means an Open-Meteo forecast
  looks exactly as it did.
- **A dashboard widget the size of a Home Screen page.** Large, extra
  large, and on iOS 27 and macOS 27 the tall extra large: current
  conditions, the last 24 hours as a curve, the week ahead, sunrise and
  sunset, one line of today against the local climate normal, and your
  other stations as tiles. A tile shows what its station measures, so an
  air monitor shows its CO2 and a station that has reported nothing says
  so rather than showing a zero.

- **A pin can carry an assigned id instead of your server's address.**
  `link_mode` on `/api/map` is `direct` (the visit link is your public
  page), `id` (the default: the directory mints a short id such as
  `AZ...` on the first beacon that asks for one, and the pin links to
  `/s/<id>` on the directory) or `none`. Switching the shared station
  withdraws the old pin in the same save, the directory's refusals read
  as sentences in the app, and the public dashboard no longer prints the
  server's origin line. The operator can reissue a badly minted id with
  `POST /v1/admin/servers/{id}/public-id` (admin token; an id is never
  reissued on its own because links already handed out must keep
  working).
- **Siri answers rain totals, records, the last rain and runs a climate
  report.** Four App Intents with Shortcut phrases: Get Rain Total (today,
  this week, this month, this year, from the station's own counters; an
  absent counter is "no rain total", never zero), Get a Record (highest or
  lowest temperature, strongest gust, with the moment it happened), When
  Did It Last Rain, and Run a Climate Report. Switch Site is a shortcut
  the next launch or foreground consumes.
- **The hero row answers "is today unusual".** VS YESTERDAY and VS
  FORECAST replace the mean and median that never left each other on a
  diurnal day. Wind Speed and Wind Gust charts gain a strip of arrows
  showing where the wind came from; the dashboard curves mark sunrise,
  solar noon and sunset; the outlook report shares as a picture.
- **The Sun & Moon card gets its moon.** An arc on the ring for the hours
  the moon is up, a drawn phase glyph lit by the real illuminated
  fraction, moonrise and moonset, next full and next new, and the
  day-length change under the daylight hours. The Almanac names solar
  noon and the fully dark sky (astronomical dusk to dawn).
- **Settings say what happens.** Quiet hours list what still pushes
  overnight, a report time inside the quiet window gets a live caution,
  storm summaries show what comes while it rains. The hero reflows two by
  two at accessibility text sizes.
- **The map in the app.** A Map card under the sun dial opens the shared
  map as a page-level sheet on iOS and a Map pane on the Mac; the Sharing
  page's map section picks which station the pin carries.

- **Push from a site you own.** Under Settings → Sites, "Push from this
  site" lets a second server you own push its alerts, reports and storm
  summaries to this phone beside your default site's. The app hands the
  same relay key to each site and registers the phone there; every push
  now names the server that sent it, so tapping a notification from
  another site opens the app on that site. Guests never push; Live
  Activities and widgets stay with the default site.
- **Siri answers any one reading, and the forecast for a day.** "What's
  the gust in Zasder Weather", temperature, feels like, humidity, dew
  point, wind, rain today, rain rate, pressure, UV, solar, lightning,
  indoor temperature or air quality, in your units, with the station's
  name and the reading's age when it is stale, and a plain "isn't
  measuring" for a sensor the station lacks. "Will it rain tomorrow"
  answers the high, the low and the chance of rain as a percentage, plus
  the first sentence of the written forecast, for today, tonight,
  tomorrow or the day after.
- **Three more Live Activities: lightning, a wind ramp, a freeze night.**
  Lightning within your chosen distance opens a card with the nearest
  strike, its trend, the hour's count and a countdown to all clear. Gusts
  ramping past your threshold open one with the gust against the
  episode's peak, the direction, the sustained speed and an easing state.
  A forecast low at or below freezing, or the station itself heading
  there in the evening, opens one that follows the temperature to
  sunrise, marks the moment it froze and keeps the night's minimum. Each
  has a switch beside the Storm Watch one, and the lightning radius and
  gust threshold are set in your units (`lightning_live_activity`,
  `wind_live_activity`, `freeze_live_activity`, `lightning_live_mi`,
  `wind_live_mph` on `/api/alerts`, in config backups).
- **The map signing key can be rotated from the Sharing page**, which
  shows the key's fingerprint, asks first, and says whether the
  directory took the new key or will confirm on the next beacon.
- **The dashboard's rain periods come from the daily ledger** on a
  station that reports only a lifetime counter: today, this week, this
  month and this year sum the days' measured rain, so a day the gauge
  was reset twice, or reset and then caught more rain, reads its full
  total, and a manual change to the counter is not shown as rain.
  Readings delivered in a batch (a relay catching up, an import) are
  folded in time order, so those days keep their measured total.

### Changed
- **The day's rain from a lifetime counter is now the sum of the
  counter's rises.** `last - first` is right for a day with no reset and
  for a day with exactly one; it reads short when a gauge resets twice, or
  resets and then catches more rain than it had counted before. The new
  `yearly_rise` column on the daily rollups adds up every rise and lets
  every drop count for nothing, which is right whatever the counter did.
  A station's own daily counter still wins where it has one. Existing
  servers gain the column on upgrade and fill it in with the usual
  background rollup rebuild; until that finishes, days read exactly as
  they did before.
- **Live Activity cards adapt to the room they are given.** On a wide
  presentation the storm card stops stacking a heading over a number, the
  morning report puts yesterday and today on one line instead of dropping
  either, and the rain countdown keeps its size while everything around it
  gives way.
- **Email cards are easier to read.** Tile labels are 11px instead of 9px,
  and the outlook and storm twins print temperatures with their unit.

### Fixed
- **A database worker thread could die reporting to a loop that was
  already gone.** A task cancelled at shutdown while its connection was
  still opening never reached the close path, so aiosqlite's thread
  later raised "Event loop is closed" (a traceback on every such
  shutdown, and flaky CI). Every raw connection now uses a worker thread
  that drops a result nobody can receive and ends quietly, and shutdown
  reaps every app-owned task before the loop closes.
- **A morning report switched on in the evening said "Good morning" at
  8 PM.** The report went on the first tick at or after its clock time
  with no upper bound, so enabling or rescheduling it after that time,
  or a server down all morning, sent it on the spot. It now has a
  six-hour grace window; past that, the next morning is the first one.
- **A "Rain starting" rule fired once, ever.** The preset is Rain Rate
  above 0.00, and the re-arm deadband for rain is 0.02 in, so the rule
  waited for a rate of -0.02 before it could fire again. The deadband is
  now clamped to the sensor's scale: a dry gauge held for the dwell is
  the all-clear, and the next shower is a new alert. The same clamp
  covers wind, UV, humidity and the air fields at zero, and humidity
  at 100.
- **An upgraded NWS alert pushes even when its earlier form was held.**
  The reissue check now consults only the ids that were actually pushed,
  so a Moderate alert updated to Severe, or a Watch held by warnings-only
  that becomes a Warning, is delivered.
- **Sky notes printed sunset and sunrise in UTC.** "Sunset 11:35 PM" in
  Pennsylvania: the almanac's instants were formatted without converting
  to the server's `TIMEZONE`. The 45-minute-before-sunset timing was
  unaffected; only the printed clock was wrong.
- **A crash between the NWS ledgers' two writes could push an alert
  twice.** The pushed ledger is written before the seen ledger and folded
  into it on load.
- **The map directory's public-id index ran before the column it
  indexes existed on a live database**, which took the directory down at
  boot on upgrade. The index now follows the migration, and a test boots
  against the real pre-2.3 schema.
- **The review of the 2.3 cycle, before release (R23).** An NWS update
  chain pushed every other update, because a suppressed reissue never
  joined the pushed ledger; a chain now pushes once, and an update that
  raises severity or turns a Watch into a Warning pushes again. Config
  backups left out the NWS push switch, the warnings-only filter and the
  storm Live Activity switch. Highlights reported a dry streak on
  counter-only stations while it rained, never ranked their rain against
  prior years, and counted the current year. A lifetime-counter step that
  does not fit the time it took (a console set by hand) was credited as
  rain; existing servers re-fold their rollups once on first boot. The
  evening outlook and morning report pushes now appear in the alert
  history and reach webhooks. Stations posting non-finite or off-globe
  coordinates no longer get a location. Map sharing refuses a test beacon
  or a key rotation while the switch is off, a lost rotation
  acknowledgement no longer strands the server, and a withdrawal the
  directory missed is retried until it lands.
- **The map directory, hardened.** One station posting a malformed
  reading blanked the map for everyone; readings are stored as numbers
  and the page tolerates anything else. A stranger's bad admin tokens
  could lock the operator out; the lockout is per address. Request bodies
  are read under a hard 8 KB limit, replayed withdrawals and out-of-order
  beacons are refused, posts are limited per address, the number of
  listed servers is capped, and a pin's id-mode link opens a page naming
  the destination server before you continue. The Fly deploy waits on a
  health check and the base image is digest-pinned.
- **The apps.** The forecast accuracy page reported "needs backend 2.3"
  on every server because its window rode inside the URL path; it loads
  now, and a server with insights switched off says so. Asking Siri for
  the highest temperature this year answered with the strongest gust. VS
  FORECAST compared a rolling 24-hour high with today's forecast. "When
  did it last rain" claimed no rain on record when the server was
  unreachable. A Siri site switch was lost to the next intent, and the
  Mac ignored it with its window closed. Share on the map left a switch
  flipped when the save failed, the station map had no retry after a
  failed load, and the rain rate on a pin's card lacked its unit. The
  dashboard widget labelled the week in the phone's time zone, asked for
  the wrong station's forecast, and drew cloud icons nearly invisible in
  light mode. The rain-start and morning cards showed inches and mph
  regardless of your units.

- **The second review round (R23b).** Rain that fell across midnight
  was lost from both days on a lifetime-counter station: the first
  counter step of a day is now measured from the previous day's last
  reading, and rollups re-fold once on upgrade. The forecast scorecard
  scored a day with a single noon reading as a whole day; it now scores
  only days with twenty hours of observations, says how many it left
  out and why, and the apps' headline waits for enough of them. "No rain
  in N days" was asserted across a gap the gauge never recorded; the
  streak needs the days in between, otherwise the card says when it last
  recorded rain. Highlight lines carry their typed values and the apps
  say them in your units. A redirect from the map directory counted as
  success and dropped the retiring key. A pending withdrawal is visible
  whenever the page is reopened, and the footer no longer promises
  removal within minutes. `/api/session` names the server's timezone and
  map directory: Siri's climate report and "when did it last rain" count
  days on the server's clock, the daily-report grace note is judged on
  it, and the native map browses the directory your server publishes to.
  The map directory bounds every timestamp to what a phone can
  represent, no longer locks out a server whose clock ran fast, and a
  coordinate sent as true/false is not a place. Switching sites can no
  longer leave the previous server's sharing settings editable against
  the new one.

- **The independent deep review (R23c).** A Save and verify that
  overlapped switching map sharing off could put the pin straight back
  after the withdrawal; nothing signs once the switch is off. Rotating
  the map key while a rotation was still unacknowledged could leave the
  server with no key the directory accepted; the pending hand-over is
  resolved first, and the rotate is refused with a reason when it cannot
  be. Turning sharing back on while the directory was unreachable left
  the pin off the map for up to ten minutes once it came back; every
  message carries a strictly later stamp and an obsolete queued
  withdrawal is dropped. A database restore that failed after the live
  file was renamed away could leave the server running without its
  database; every step is inside the rollback and the database stays
  closed rather than reopen over nothing. Cancelling a restore mid-swap
  released the database while the file swap was still running.

- **The watch says which address and what it got back.** A decode error
  on the watch named the host without its port and hid the body, so a
  LAN backend on a nonstandard port could fail for weeks with "response
  wasn't valid JSON" and no way to tell why. The error now reads
  host:port, says outright when the body was empty, and quotes the first
  characters of anything else that was not JSON. The watch's manual
  entry also refused every http address, which ruled out the one
  workaround a LAN self-hoster could try; it now accepts http for an IP
  address, a .local name or an unqualified host, the same cases App
  Transport Security allows, and https anywhere.

### Changed (platform)
- **Zasder Weather requires iOS 18.** The rain-start countdown joins the
  other Live Activities on the watch Smart Stack and in CarPlay, which
  needs the iOS 18 activity families; iOS 18 runs on every iPhone that
  ran iOS 17.

## [2.2.0] — 2026-09-11

### Added
- **A quiet station now says whose fault it is.** Every device row from
  `/api/devices` carries `source_health` for stations fed by a cloud poller
  (AirGradient, Tempest, Ecowitt cloud, Govee, WeatherLink, AmbientWeather):
  whether the poller is healthy, what it last said, when the failing streak
  began, and a verdict on who has to act: the vendor's service is not
  answering (`upstream`), the saved credentials were rejected
  (`credentials`), the vendor is rate-limiting (`rate_limit`), or this
  server failed to store the readings (`ours`). `/api/sources` reports the
  same `label`, `last_error_kind` and `failing_since_ms`. Stations fed from
  your own network (relay boards, the WeatherLink Live bridge, a local
  Ecowitt push) carry `null`; their health is their own last-seen.
- **Daily climate report.** History → Reports → Run a report can build
  the NOAA-style table for a single day: one row per hour with mean, high
  and low temperature, humidity, rain, peak gust and pressure, and the
  day's totals, in the same fixed-width dress as the month and year
  reports. `POST /api/reports/run` takes `kind: noaa_day` with a `day`
  (YYYY-MM-DD); one row per station and day, a re-run updates it.
- **A connect code can be minted for one pending app.** Connected apps
  offers "Code for this app" beside Approve on a waiting registration;
  that code approves only that app on its sign-in page, so a look-alike
  registration that shows up at the same moment cannot spend it. The
  plain connect code still works for any app. An approval by code is
  logged with the app's name. (`POST /api/oauth/connect-code` takes an
  optional `client_id`.)
- **Source watchdog.** A cloud poller that keeps failing for
  `SOURCE_ALERT_MINUTES` (default 60, 0 disables) raises one alert naming
  the vendor and the reason, in the words above, and one notice when it
  answers again. Delivered like a device-down alert, so a
  device-offline-only email scope still gets it.

- **Air-monitor alert rules.** CO2 (ppm) and PM2.5 (µg/m³) join the
  threshold rule fields, read from the readings the AirGradient and Govee
  pollers already store; a weather station, which has neither, is skipped.
  Each field carries its own re-arm deadband (50 ppm, 3 µg/m³) and its own
  equality window, and every rule field now has a per-field equality
  window instead of one ±0.5 for all (a pressure rule at 29.92 inHg used
  to fire nearly always).
- **Daily rollups carry more.** Humidity, wind and pressure means, PM2.5
  and CO2 min/max/mean, indoor temperature, and the yearly rain counter's
  first and last reading of each day (ordered by the reading's own time,
  so an import folding out of order cannot swap them). The MCP
  `daily_summary` reports every `*_mean` and the air columns. Existing
  installs rebuild in the background at first boot; old days read null
  for the new fields until that finishes, never 0. A lifetime counter's
  day is now last minus first, and a reset inside the day is a fact.
- **Outlook report.** A forecast at a chosen time: tomorrow's in the
  evening, today's before noon, from Open-Meteo or The Weather Company
  through your WU key (falls back to Open-Meteo and says so). Sky, high,
  low, precipitation chance, wind, sunrise and sunset, and the provider's
  own prose when it has some. Stored in Reports, pushed with its link,
  emailed to the digest's recipients; once per local day at
  `outlook_hour`/`outlook_minute`, with `outlook_source` on the alert
  preferences. It runs even with every alert channel off, so the report
  still lands in Reports.
- **Sky notes.** From 45 minutes before sunset, once a day: sunset and the
  next sunrise, the moon's phase and how much of it is lit, and a verdict
  for the telescope scored from tonight's cloud cover (Open-Meteo hourly,
  20:00 to 02:00), the station's own humidity, dew spread and wind, and the
  moon's light (weighted like cloud, free when it is below the horizon);
  an overcast is poor whatever else is true, and every reason that cost
  points is named. `sky_notes` turns it on and `sky_good_only` holds fair
  and poor nights. Delivered through the alert channels as kind `sky`.
- **Setup links open from inside Safari.** The `/setup` page offers an
  Open in Zasder Weather button on the app's own `zasder://setup` scheme,
  because a Universal Link opened inside Safari stays a web page.

### Added (apps)
- **Siri and Shortcuts.** Get Current Conditions returns a spoken sentence
  and a typed value a Shortcut can pick apart: temperature, feels like,
  humidity, dew point, wind and gust, rain today and rate, pressure, UV,
  CO2 and PM2.5, each in your display units with the unit beside it and
  the reading's own time, and only the fields the station measured. Open a
  Chart opens the app on a station's chart. Both are offered to Siri with
  the app's name ("current conditions in Zasder Weather"). Intents talk to
  your own server, never the site in view. iPhone and Mac.
- **Outlook report and Sky notes** have their switches under Alerts →
  Quiet hours: send time and forecast source for the outlook, and the
  "Only on good nights" choice for sky notes. The outlook opens from
  Reports with its tiles, sun times, prose and source; the sky note lands
  in the alert list with a moon icon.
- **The app says whether your phone is offline or your server is down.**
  A failed refresh is classified from the error, the device's own network
  path, and a probe of the public internet: No internet connection (your
  server may be fine, the last readings stay), Your connection is having
  trouble (a captive portal or dropped link), Your server isn't reachable
  (the internet answers, your box does not), Server address not found,
  Your server returned an error, and Your server refused the token. The
  Dashboard, the header's short label and Settings → Stations all say
  which. iPhone and Mac.
- **Share this detailed chart.** The Charts page has a fourth share
  button that puts the whole page on one card: the summary tiles, the
  chart, the other fields with their sparklines and, with two or more
  stations, the comparison. It works on the live window and on any past
  day opened from Explore, which makes it the day card: the day's rain
  total, peak rate, start and duration, exportable at last.
- **Sites.** Your own server is the default site; the people who share
  a server with you give you a site. Settings → Sites lists the default
  first and the sites you have added, takes a setup code or link to add
  one, and lets you rename a site, mark a development box (it wears a
  badge) or remove it. When you have more than one site, a switcher row
  appears at the bottom of the Dashboard: tap a site and the whole app
  looks at it, for this session. Push, widgets, the Watch and every
  launch stay on the default site. Share this site creates a read-only
  or a read-and-write site link for the site in view; whoever opens it
  gets that site beside their own server, while a link opened on a phone
  with no server yet still sets it up as before. Station order and
  hidden stations are kept per site, so hiding a station at a shared
  site never hides one of yours. iPhone and Mac.

### Changed (apps)
- **Sites: the switcher sits under the header** on the Dashboard as a
  scope control (up to three sites as equal segments, more as a scrolling
  row), a switch paints the site's last-known readings at once with its
  own "as of" time, every site carries a freshness dot, a development
  site shows its badge in the header on every page, and the header's
  Updated line leads with the site's name whenever a site other than
  your own is in view. Settings → Server & Sites holds the Sites page.
- **Selectors have three tiers with one dress each.** Charts, History,
  Records, Explore and Insights use one square segmented row for the
  page's scope (station or pane), filled capsules for the choice within
  it (field or station), and an outlined bar for the range (window or
  period). Station names get room instead of truncating.
- **A site link's code pasted into Quick Setup adds a site** on a
  configured app instead of replacing your own server.
- **Settings → Server & Backups → This server says where the server
  runs** ("Hosted on Fly.io, iad", or your own machine), from the
  server's own environment.
- **Per-station preferences follow the server, not the address.** Tile
  and chart-field layouts per station are now keyed by the server's
  stable identity, so two servers that reuse a station id keep separate
  layouts and a changed address keeps yours. Layouts made before 2.2
  keep applying and move over on their next edit. Lightning-detector
  flags are kept per server the same way.
- **A quiet station says whose fault it is, on the Dashboard and under
  Settings → Stations.** While a cloud poller is failing, the station
  shows one orange line in the server's words, for example "AirGradient's
  service is not answering since 1:27 PM (6 tries, ReadTimeout). Your
  station and this server are fine." Rejected credentials point at
  Settings; a rate limit says when readings resume; a storing failure
  says it is on the server. Nothing shows while the poller is healthy or
  for stations fed from your own network. iPhone and Mac.
- **The "Air outside is wetter / drier" note shows once a day.** It used
  to sit on the Dashboard all day, every day, because a desert's indoor
  versus outdoor dew-point gap is always there. It now shows for a quarter
  hour the first time it is true each day, and again only when the gap
  moves 4°F or flips direction. Latched per station.

### Fixed (apps)
- **A Tempest day no longer double-counts after a big RainCheck
  correction.** The day tile read 0.81 in against the server's 0.51 when
  RainCheck pulled the counter down by more than a quarter in the middle
  of the morning: the size rule alone called that a midnight reset and
  restarted the day at zero. A big drop is now a reset only across a
  local-day boundary; a drop to zero still is one at any hour.
- **The station comparison for rain says it is a rate** (in/hr), so it is
  not read as a running total next to the tiles.
- **The connect code says where it goes and where it does not:** on the
  sign-in page the assistant opens, never in the assistant's own fields,
  with the server added as a remote or URL type connector.
- **A saved token no longer looks like an empty field.** The hidden
  Bearer Token field on the Server page paints its bullets whenever a
  token is stored and nobody is typing; tapping them edits as before.

## [2.1.0] — 2026-09-07

### Added
- **On the Mac, Charts fill the window:** a wider, taller plot, four stat
  tiles across, and longer sparklines. Dashboard and History use the extra
  width too, and the station name sits at the trailing edge of the header.
  The iPhone layout is unchanged.
- **Each weather network publishes the station you choose.** Every
  network page has a Station picker when you have more than one. It
  defaults to the station at the top of your list and becomes explicit on
  the first save, so reordering later does not move the feed.
- **Send to the weather networks as often as each one allows.** Every
  network page has a "Send every" picker, down to a minute for PWSWeather,
  five for Windy and CWOP, ten for WeatherCloud (their own limits), and up
  to an hour.
- **The Weather Underground row shows its sends like the others,** and the
  forwarding page says when the last upload was accepted and what the last
  failure was.
- **Windy uploads use its 2026 Stations API.** Windy retired the
  account-key upload; the Windy page now takes the station's ID and
  station password from its page under My Stations, and sends the
  documented parameter names. A duplicate report counts as delivered.
- **Save and verify on every network page.** One tap saves, sends a
  report right away, and shows the network's answer in the sheet. The
  sheet also shows what is already saved: the station ID as text, a
  secret as "Set".
- **Windy says why it refused.** A failed send shows Windy's own message
  beside the status, and the Windy page takes the station number for
  accounts with more than one station and says the station must be
  registered on stations.windy.com first.
- **Reports.** The morning report and every storm summary are now kept as
  rows you can open again, instead of a notification that scrolls away.
  A new Reports pane in History lists them newest first, alongside every
  story card the station has earned. Tapping a morning-report push, or the
  morning Live Activity on the Lock Screen, opens that morning's report
  directly: yesterday's numbers per station, today's forecast, and what
  went off overnight. `GET /api/reports` lists them, `GET /api/reports/{id}`
  serves one, and `GET /api/reports/morning/preview` builds today's on
  demand without storing or sending it, so a fresh install has something
  to read before its first 7am. Reports are written from the same object
  the email is rendered from, so the page and the mail can never disagree.
  Storage is bounded and idempotent: a retried send updates its row rather
  than stacking a second one.
- **Feels-like in the morning report.** A day that hit 93°F and felt like
  108 reads as a 93°F day without it. Reported in the email, the plain-text
  alternative, the push and the stored report, and only when it is far
  enough from the air temperature to say something the high did not.

- **Seven Big watch complications**, one per reading: Temperature, Feels
  Like, Dew Point, Humidity, Wind, Rain and UV. Each spends the whole
  slot on one number, coloured by value on the app's own scales. Dew
  point is coloured by comfort rather than temperature, because a 70°F
  dew point is oppressive, not warm. Feels Like runs its shading the
  other way so it is not mistaken for Temperature on the same face.
- **Every story card, per station.** The story-cards page now asks for
  every card a station can produce instead of the top twelve, and has a
  station picker, since a 2015-archive Davis and a week-old Tempest earn
  very different lists.

- **Climate reports in the Reports pane.** The NOAA-style monthly and
  yearly climatological summaries the Explore view has shown since 1.9
  are now report kinds you run for any station and period, stored one
  row per period, with the table verbatim and the headline numbers
  beside it. `POST /api/reports/run` builds one.
- **Where your sensors disagree.** A morning report covering two or more
  stations now says how far they spread on the high, low, humidity, gust
  and rain, naming the stations at each end. Never an average: siting
  bias is systematic and no sensor read the mean. In the email, the text
  alternative, the stored report and the app.
- **Storm ledger retention is a setting.** How many closed storms the
  server keeps per station for the Storm Report card was a hard 50; it
  is now app-managed (`/api/storms/retention`), `STORM_HISTORY_MAX` in
  the env as the fallback, 200 by default, 10 to 1,000.
- **Reports retention is a setting.** How many reports the server keeps
  is app-managed (`/api/reports/retention`), `REPORTS_MAX_ROWS` in the
  env as the fallback, 900 by default, 30 to 5,000.
- **Restore the weather database from the app.** The snapshot the app
  saves can go back onto a server from Settings, or at the end of Guided
  Setup for a fresh box that replaces one you backed up. The server asks
  for a fresh confirmation, checks the file's integrity and that it is
  not from a newer release, keeps the previous database beside it as a
  pre-restore copy, and swaps in one step.
  `POST /api/backup/database/restore/challenge`,
  `POST /api/backup/database/restore`,
  `GET /api/backup/database/restore/status`.
- **The Mac backs up the database on a schedule.** Pick a folder once
  (iCloud Drive keeps the copies in iCloud), a day or a week, and how
  many to keep; the Mac app makes the copy while it runs and catches up
  at launch.
- **Server recommendations.** A self-hosted server now reads its own Fly
  machine and volume and says when more disk or memory would help: the
  volume past 80% full or under 90 days of room at the rate the archive
  grows, memory when the process is using three quarters of it or was
  killed for running out this week. Each recommendation carries Fly's
  list price for the difference and one tap applies it after a
  confirmation that names what happens (volumes extend online; a memory
  change restarts the server). `GET /api/server/advice`,
  `POST /api/server/advice/apply`. A server without a Fly deploy token,
  or with `SERVER_ADVICE=0`, reports the feature unavailable and the apps
  show nothing.
- **Sign in with Fly.io, in beta.** Guided Setup can open Fly's own login
  page and take the token from there instead of a paste, using the same
  browser handshake flyctl uses. It is a small secondary button under the
  paste field, marked beta and use at your own risk, because the
  handshake is Fly's private one and could change without notice; pasting
  a token always works and stays the primary path. The login token is
  used only to create the server and is never stored.
- **The server names itself.** `GET /api/session` now carries
  `server_name` and `role` (owner or guest), and the name is settable from
  the app (`/api/config/server-name`), with `SERVER_NAME` in the env and
  the public page's location as fallbacks. A later release lets one app
  hold several servers, and this is the name it will show for each.
- **Glance says so.** When the dashboard density is Glance, a line under
  the stations says "Glance view · Show everything" and one tap switches
  back, so the thinned layout can never again pass for a broken one.
- **Reset display settings** in Dashboard & Charts (iPhone and Mac):
  density back to Instrument, every tile and chart field shown in stock
  order, per-station layouts cleared, watch gauges to default. Units,
  appearance, stations, alerts and the server stay.
- **Open any past day.** Select a day on any History, Explore card and
  open its hour-by-hour charts, with previous and next day controls.
- The header names what the page is showing: the station on Charts,
  the pane on History. With many stations the chips truncate to
  "Chandler Davi…"; the full name now sits in the header's empty middle.
- **Settings search on the Mac**, searching the same index as the iPhone.
- **Connected apps in Settings.** Server & Backups now lists every
  assistant that registered with your server's MCP endpoint, with Approve
  for the ones waiting and Remove to revoke everything an app holds.
  "Connect an assistant" mints the one-use connect code the assistant's
  sign-in page asks for, shows it with a Copy button and its ten-minute
  countdown, and says where to paste the server address.
- The month browser inside the History tab is now the "Explore" chip. It
  was labelled "History", which read as "History under History" once the
  header started naming the pane.
- **Connected apps need your approval.** An assistant that registers
  itself with your server is inert until you approve it: its consent
  page takes only a connect code minted in the app (ten minutes, one
  use), names the app and the address it returns to, and never redirects
  anywhere for a request it cannot honour. Once approved, the page also
  accepts the server's API token or a guest link token.
  `POST /api/oauth/connect-code`, `POST /api/oauth/clients/{id}/approve`.
- **OAuth sessions are bound and single-use under load.** A refresh token
  used again after rotation revokes the whole session; two simultaneous
  exchanges of one code or one refresh token yield one success; an access
  token is honoured only at the server address it was issued for.
  `MCP_ENABLED=0` removes the MCP server and every OAuth endpoint,
  discovery documents included. `PUBLIC_BASE_URL` fixes the server's
  OAuth identity instead of trusting the request's `Host`.
- **The Reports list speaks your units.** `GET /api/reports` accepts the
  same unit parameters as the story cards and renders each summary line
  in them.
- **No cloud poller sits on the boot path.** AmbientWeather, Tempest,
  WeatherLink and Govee join Ecowitt: the server starts and saves
  settings at once while each poller warms up in the background, and a
  poller that will not stop is abandoned after five seconds rather than
  holding the request.
- **claude.ai and ChatGPT can connect to the MCP server.** The backend is
  now its own OAuth 2.1 authorization server for `/mcp`: RFC 9728 and
  RFC 8414 discovery, RFC 7591 registration, a consent page on your own
  server where you type the API token (or a guest link token for
  read-only guest access), PKCE, hour-long access tokens and rotating
  thirty-day refresh tokens, all stored hashed. Paste `https://<host>/mcp`
  into a custom connector and sign in; nothing else to configure.
  Connected apps are listed at `GET /api/oauth/clients` and cut off with
  `DELETE /api/oauth/clients/{id}`. The bearer-token path for Claude Code
  and config-file clients is unchanged.
- **Ask Claude or ChatGPT about your own weather.** The backend is now a
  read-only MCP server at `POST /mcp` (Streamable HTTP, JSON-RPC, no
  sessions), behind the same bearer token as every `/api/*` route. Eleven
  tools cover stations, current conditions, history, daily summaries,
  records, insights, stories, stored reports, storm history and the NOAA
  report, every value in storage units and a missing sensor as null.
  Nothing is stored for it: no provider key, no account; the assistant you
  already pay for does the thinking.
- **The container no longer runs as root.** A small entrypoint hands the
  data volume to an unprivileged `app` user at boot and starts the server
  as that user; nothing about the volume, secrets, upgrades or `fly ssh
  console` changes.
- `bin/ci-green.sh` waits for a running CI (up to `CI_GREEN_WAIT_S`,
  default 20 minutes) instead of refusing and asking you to try again, and
  tells a `gh` failure apart from "no runs found".
- **1920 vs 2026, the barometer scorecard.** The Barometer Says card
  promised a scoreboard once a season of calls existed; the ledger has
  filed one slide-rule call every morning since 2.0, and this card scores
  them once thirty days have a rain outcome. One question, asked of both
  instruments: did it rain today, judged by your own gauge. The numerical
  model is scored only on days it had a forecast on file before the 09:00
  call, and the slide rule's rate on those same days sits beside it, so
  the comparison is like for like. Hedged calls ("Fine, possibly
  showers") count as dry; a day the gauge never reported is dropped, not
  counted as dry.
- The Zambretti ledger's table is created with the rest of the schema at
  boot rather than on first use; the ledger still recreates it if it is
  dropped by hand.
- **The ledger and the card now refuse the same stale trend anchor.** The
  daily Zambretti call accepted a pressure anchor up to six hours old
  while the card declined past three and a half; one constant now, both
  readers.

### Changed
- `/healthz` reports the process's effective uid and performs one read of
  the database, answering 503 when the file cannot be opened; deploy.sh
  refuses a guest tree that still carries any private module, and
  `ALLOW_RED_CI` no longer skips the uncommitted-changes check.
- `REPORTS_MAX_ROWS`, `STORM_HISTORY_MAX` and `SERVER_ADVICE` are honoured
  from `.env` like every other setting; all four 2.1 settings are
  documented in `.env.example` and the README.
- The container entrypoint only hands the data directory to the app user
  when root still owns it, refuses a bare mount root, and gives the app
  user a writable HOME; the base image is pinned by digest.
- **Ecowitt Cloud no longer sits on the boot path.** The poller used to
  look up the account and fetch a day of history for every station before
  the server finished starting, each call with a fifteen-second timeout,
  so a slow or dead ecowitt.net held every other integration and the
  settings save that restarts it. It now starts its background task at
  once and warms up inside it; the source reports "starting" until the
  first poll, and saving credentials answers within eight seconds even
  when the vendor does not.
- **Webhook delivery checks the address every time.** The private-network
  guard ran only when a webhook was registered; a host that later
  re-pointed its DNS at an internal address was delivered to. Every
  delivery now re-resolves the host, refuses private, loopback,
  link-local and carrier-grade-NAT answers, and pins the connection to
  the address it checked while still verifying the certificate against
  the hostname.
- The "Open <day>" button under an Explore card opens that day on the
  reading the card was showing, rain on rain and gust on gust, instead of
  always landing on temperature.
- The "Open <day>" button under an Explore card stays put after the
  selection gesture ends, instead of vanishing under the thumb on its way
  to it.
- Storm summary timing sliders save when you let go and say "Saved",
  instead of a Save link that gave no feedback.
- Widget captions at 9 pt where the layouts allow; the widget's UV and
  sun-arc colours are the app's own.
- **Rollup rebuilds no longer empty the ledger while they run.** A rebuild
  used to delete every rollup row first and refold from the start, so the
  Insights cards, long-period records and story cards on every station
  vanished for the whole run, and a rebuild that died left them empty. It
  now folds into staging tables and swaps them in with one short
  transaction at the end; readers see the old ledger or the new one, never
  neither, and a failed rebuild changes nothing. Readings that arrive
  while the scan runs are folded exactly once. The pause between batches
  now scales with the batch, so on a shared CPU that is being stolen the
  rebuild still holds the writer for at most a third of wall time instead
  of most of it. Leftover staging tables from a process killed
  mid-rebuild are swept at boot.
- **The write-lock watchdog names the SQL.** Its thread dump now lists
  every open transaction with the last statement it ran and how long it
  has been open, plus where a running rebuild is (phase, station,
  cursor), which is what the 2026-09-02 investigation lacked.
- Pushes may now carry a **route**: where a tap should land inside the app.
  It is a validated verb and id, never a payload, and the hosted relay
  builds the notification from it rather than forwarding it, so the relay's
  payload lock stands. A relay too old to know the field answers 422 and
  the push is retried without it, so a route can never cost a delivery.

### Fixed
- **A database restore closes the database for the seconds it takes to
  swap files.** Every other request waits or is told to retry, so
  nothing can write into the copy that is about to become the safety
  net. The uploaded file is checked against the full schema before
  anything moves; if the restored file cannot be started the previous
  database is put back automatically; a restore interrupted mid-swap is
  repaired at the next start instead of leaving an empty database.
- **After a restore the server picks up the restored settings on its
  own:** cloud pollers start, stop or switch to the restored credentials,
  and the rollups and reports rebuild, with no restart or re-save.
- **A settings backup with an unusable alert rule is refused with the
  reason** instead of replacing the working rules, and a valid rule list
  is applied all at once.
- **Changing the server is one step.** The address and token are saved
  together, so a half-edited connection can no longer send the previous
  server's token to the new one or show the previous server's weather
  under the new name. A server that answers 429 or 5xx to the capability
  check is asked again with backoff instead of being remembered.
- **Every station's current reading loads before any history,** and
  histories load only for stations on the Dashboard, so one slow station
  cannot hold the others. Weather warnings and the forecast belong to
  the station's location: a failed fetch for a new location no longer
  keeps the old location's.
- **The Reports archive has a "Load older reports" row,** so every stored
  report is reachable. Climate report creation is owner-only and says so
  to a guest.
- **The restore confirmation says when the server could not count its
  readings,** and that a restore replaces stored settings and access
  grants too. A restore whose progress the app lost offers a status check
  instead of a second upload; a failed challenge leaves no copy behind.
- **The rain networks receive the last hour's rainfall, not the rain
  rate.** The reading's hourly figure is a rate in inches per hour and was
  being sent as the hour's total, so a burst of 40 in/hr went out as forty
  inches. The hour's accumulation is derived from the counters and omitted
  when it cannot be.
- **A network publishes only the station you chose.** A chosen station
  that is silent, removed or an air monitor sends nothing and the row says
  why, instead of another station going out under its ID. Save and verify
  refuses a stale reading like the scheduled send does.
- **A station whose counter went quiet keeps its year-to-date,** a rain
  gauge that resets twice in a day or at UTC midnight on December 31 is
  read as a reset both times, and a station with no gauge has no rain
  total for that year rather than a zero.
- **The server's OAuth identity is the address you configured,** or a
  custom domain listed in ALLOWED_HOSTS, or its fly.dev name. It is logged
  at boot and shown on the status page. Changing it means connecting each
  assistant again. An assistant that rotates its refresh token thousands
  of times is cut off, so a replay can always be recognised.
- **A restore no longer loses its upload to a reader that held the
  database for an instant;** the checkpoint is retried for five seconds
  and a refused upload is kept. Reports page correctly when several were
  written in the same millisecond, the health probe answers concurrent
  checks with one read, and a cloud poller that ignores a stop request is
  abandoned after five seconds instead of holding the shutdown.
- **Every credential the app can copy now asks first and copies the same
  way,** local to this device and gone in a minute. The setup code on the
  wizard's done screen, the per-device token and the forecast key had
  copied to the shared clipboard without asking.
- **Settings sections that hide themselves on an older server come back
  when you point the app at a newer one.** They stayed hidden until the
  app restarted. A network page whose status fails to load says so and
  offers a retry instead of loading forever, Save waits while a verify is
  in flight, and a Windy page still on the retired account key says how
  to move.
- **The poll status dot's refresh is a real button VoiceOver can reach,**
  and the Connected apps buttons are full-size targets.
- **The Mac widget no longer shows a placeholder after every launch,** and
  the watch complication drops its last reading when the server or token
  changes. A restore says "Preparing" while it reads the file and can be
  cancelled during that step.
- **Settings, four small moves after a review against Apple's, Google's
  and Microsoft's settings guidance.** Connected apps sits under Sharing
  with the read link, write link and public page, since it is one more
  grant of access; Reset display settings is the last row of Dashboard
  and Charts, after everything it resets; the search result for the
  alert-rules page now carries the row's own name, Email and device
  monitoring; and the Mac's Server tab follows the iPhone's order.
- **The current reading answers fast again on a large database.** Two
  rain lookups walked the whole table on every poll: the year-to-date
  bucket's January value on a station whose counter history begins
  mid-year, and the "does this station have a counter at all" check on
  one that never had one. The first is remembered for six hours, the
  second looks only at the last week, and the daily-counter rollup is
  kept for five minutes instead of one.
- **The morning report, the emailed digest and the rain Live Activity
  quote a yearly-counter station's rain,** and a station with no gauge
  reads as unmeasured rather than 0.00. A station with no rain gauge no
  longer reports an ever-growing dry streak.
- **A replaced or reset rain gauge no longer pins every rain total at
  0.00** until the new counter passes the old one; totals restart from
  the reset. January 1 is no longer dropped from the rain record of a
  station that reports only a lifetime counter.
- **A Govee monitor whose air has not changed is re-posted every two
  minutes,** so it no longer flaps "stopped reporting" against a
  five-minute threshold. A device typed as a two-character suffix is
  refused instead of guessed.
- **A control character in a station's reported model or location can no
  longer reach the device name** and break its alert mail. Capture logs
  redact the Weather Underground protocol's station ID and password, and
  webhook address resolution runs on its own small thread pool.
- **A station order that includes an air monitor is honoured on the
  Dashboard.** Monitors used to be drawn after every station whatever
  Settings said; a monitor you place above a station now shows there, and
  one you never ordered keeps its place after the stations.
- **The health probe reads the database instead of opening it.** A
  corrupt or missing file now answers 503, and the check can no longer
  create an empty database on a bare volume.
- **A stolen refresh token stays detectable.** The record of a rotated
  token survives a burst of logins and a day offline, so a replay still
  revokes the whole session.
- **Turning the MCP server off also removes the connected-apps routes.**
  A bad Host header on the MCP endpoint gets a proper 401 challenge
  instead of a 400, and on Fly the server's canonical origin defaults to
  its own fly.dev hostname when PUBLIC_BASE_URL is unset.
- **The pending consent page's code field no longer shares a name with
  the token field,** so a password manager cannot offer a saved API token
  on the page that says not to type it.
- **The connect code and the webhook signing secret copy the way the
  setup code does:** locally, expiring in a minute, after asking.
- **The poll status dot speaks its state to VoiceOver,** and a failed
  refresh stays in words on Charts and History.
- **A stored report with a poisoned number opens** and shows a dash
  instead of crashing the app.
- **The header keeps its refresh control at the largest text sizes;**
  the wordmark shrinks first. Day chevrons and the Connected apps buttons
  are full-size targets, the connect code countdown stops at expiry, the
  Reports list refetches when you change units, and the share card's
  date follows your locale.
- **A storm summary cools in the reader's units.** The line read
  "cooled 9°F" beside Celsius everywhere else; a temperature drop is a
  difference, so it converts by scale alone and says "cooled 5°C".
- **A past day's rain tile names the day.** Opened from Explore, the rain
  tile said "Total Rain · Last 24h" with "today" under it while showing a
  day last month. It now reads "Rain · Sep 3" with no subline. The same
  day is also bounded by its own midnights rather than 24 hours back from
  the next one, so a daylight-saving day of 23 or 25 hours is drawn whole.
- **A read-only token no longer sees the raw source payload.** The
  latest reading carried the poster's payload verbatim, which for a
  cloud-polled station includes its name and exact coordinates, the very
  fields the device list hides from guests. Both the API and the MCP
  server now drop it for read-only tokens.
- **A widget never answers a new token from the old token's cache.** Changing the
  token in the app clears the widget's last-good reading, and the widget's
  own short-lived cache is keyed by credential as well as host.
- **A restore refuses to swap while a reader blocks the checkpoint.**
  SQLite answers a blocked `wal_checkpoint` with a busy flag instead of an
  error, and the swap went ahead, so the pre-restore copy could be missing
  the last committed rows. The flag is checked now and the swap aborts
  with both files untouched. The app also hashes the upload off the main
  thread, so a large database no longer freezes the screen while it is read.
- **A lifetime rain counter no longer poses as this year's total.** An
  SDR or LilyGO sensor posts one rain number, the total since it was
  powered, and the YEAR bucket showed it as if the year had started at
  zero (18.47 in on a station whose year had seen 1.7). The year bucket is
  now that counter differenced against January 1, the way the day, week
  and month buckets always were, and the raw counter is kept beside it as
  `totalrainin`, the name Ambient uses for the same thing. Read-side only:
  stored rows keep the raw counter, so records and rollups are untouched.
- The Tempest's station pressure is stored as the absolute reading; it
  used to be a copy of the sea-level value, so both columns agreed and
  neither was the barometer's own number.
- The monthly anomaly rows say how many years the station's own monthly
  normal rests on, and the payload names that normal's source. A record
  one year deep has anomalies of exactly zero by construction; that is the
  record, not a finding. The daily anomaly path still uses NOAA normals.
- The degree-day story names the record's first day when a year did not
  start with it: "2026 since May 22", so a station switched on in late
  spring is not read as a place with no heating season.
- A Govee device id typed the way Govee's own app shows it, the last six
  pairs of the eight, now resolves to the account's full id when exactly
  one device matches, and the full id is what gets stored. Doren's first
  Govee attempt.
- The Share to weather networks list has a Weather Underground row that
  opens the existing upload page, so all five networks are on one screen.
- **Climate reports no longer print 0.00 in of rain for a station that
  reports only a yearly counter.** One rain rule now serves the reports,
  the story cards and the barometer ledger; a day the gauge never
  measured is a dash, not a zero.
- **A dead station is no longer published as live.** Sharing to
  PWSWeather, Windy, WeatherCloud and CWOP skips a reading older than
  twice the target's cadence and says so in the status; PWSWeather, Windy
  and CWOP now carry the reading's own time.
- The barometer scorecard compares the slide rule and the model on the
  same days; a peak rain rate above 15 in/hr is kept (the ceiling is
  60 in/hr); a partly failing Ecowitt or Govee account reports the
  failure instead of a clean success; a station name posted with a
  control character is dropped rather than breaking the metrics page and
  that station's alert mail; capture logs redact the Ecowitt PASSKEY.
- `GET /api/server/advice` is owner-only, like apply. `setup-fly.sh` no
  longer puts secrets on `fly`'s command line.
- Server recommendations now load; the card's fetch was attached inside
  the condition that only became true once it had loaded.
- Guided Setup never stores the token you signed in with on the server.
  If Fly does not hand out an app-scoped deploy token, the server ships
  without one and the Update button asks for a token the first time you
  use it. A pasted token is stored only when Fly explicitly refuses to
  mint.
- A notification tap that launches the app cold now opens the report it
  names.
- The Reports filter chips no longer vanish when a filter matches one
  report or none; the empty list says whether a filter, a guest login or
  a fresh server is the reason.
- The database restore button disables while a restore runs.
- Report pages are titled by kind; the History chip row steps aside while
  a report is open; the day sheet from Explore shows one bar instead of
  two; chip rows and the day chevrons have 44 pt tap targets and
  VoiceOver labels; the NOAA table follows Dynamic Type; the pinned day
  in Explore clears when you switch stations; Run a report offers only
  months that have begun.
- Lowering how many reports or storms the server keeps asks first, since
  it deletes the oldest rows at once.
- The Mac's automatic database copies work in the signed app: the
  sandbox entitlement that lets the app keep the folder you picked was
  missing, so the schedule never ran outside a debug build. Copies iCloud
  has evicted to placeholders now count toward "keep N" and are removed
  when their turn comes.
- Tapping a morning-report Live Activity on the Mac opens that report,
  instead of the window opening on Dashboard.
- The morning-report Live Activity can no longer be brought down by an
  out-of-range gust value from the server.
- Watch complications share one fetch per refresh instead of ten, and
  VoiceOver reads each face as its reading and unit rather than a bare
  number.
- Settings search finds the server name, report and storm retention,
  automatic backups and server recommendations, and on the Mac the
  Sending pane.
- The public page's "updated Xm ago" is recomputed every time the page is
  served. The section is cached and served stale for up to a day, and the
  phrase was frozen at build time, so a page built at dawn could say
  "updated 1m ago" at breakfast.
- App Attest challenges are consumed in a single statement, so two
  simultaneous key requests can no longer both pass with the same
  challenge.
- The `X-Ingest-Token` header is redacted from stored request captures.
- **The Reports list is not empty on day one.** Every storm summary
  already in storm history becomes a report row once, in the background
  after upgrade; storms the live path reported keep their rows.
- A cancelled stale refresh can no longer switch the loading spinner off
  under the live one, and a dropped connection during the capability
  probe is retried instead of being remembered as the answer, so a
  read-only share no longer shows owner doors until relaunch.
- Stations that have ever reported lightning keep their lightning tile
  and chart fields through a calm spell; stations without a detector
  never show them.

## [2.0.1] — 2026-09-04

### Fixed
- **The rain-start countdown card now ends.** The Live Activity that
  counts down to a forecast rain onset was started with a single push and
  left to expire on its own dismissal date, which ActivityKit only honours
  on end events. A card for rain that never came stayed on the Lock
  Screen until iOS's eight-hour cap. The server now ends it explicitly an
  hour after the predicted onset, or as soon as a storm episode opens on
  any station and the Storm Watch card takes over. Silent either way, one
  attempt, and a transport failure does not retry every tick. Server-side
  only: no app update needed.

## [2.0.0] — 2026-09-03

### Added
- **Story cards.** `GET /api/devices/{mac}/stories` returns finished,
  shareable weather stories written server-side in the reader's own
  units: heat and cold ledgers, wildest day, dry spell, humid month,
  water year, daylight, tonight's sky, growing season, storms that broke
  the heat, biggest swing, degree days, fire weather, the barometer's
  call, the shape of a year, the humidity tax, and new this build, **the
  forecast versus the backyard**: how far the day-ahead high and low ran
  from what your station measured last month, and how the rain calls
  graded. Producers decline rather than pad, so a young station gets
  fewer cards, not emptier ones. 404 when Insights is off.
- **A daily Zambretti ledger.** Once a day at 09:00 station time the
  barometer's call is written down as it was made, never revised, so a
  future scorecard can grade the 1920 slide rule against what happened.
  Thinning erases the pressure it was read from; the ledger keeps the
  call.
- **Rename any station.** `PUT /api/devices/{mac}/name` stores an
  operator name that wins over whatever the source posts (an Ecowitt
  gateway only knows its model, so it arrived as "Ecowitt (GW3000B)").
  One name everywhere: the device list, alerts, storm summaries, the
  morning report, story cards, the public page and `/metrics`. Blank
  goes back to the station's own name; the config backup carries the
  renames. In the app, the pencil on Settings, Stations.
- Indoor dew point (`dewPointin`) derived at ingest for consoles that
  report indoor temperature and humidity but no indoor dew of their own.
- **Ecowitt cloud poller (Path I).** An Ecowitt gateway can now feed an
  HTTPS-only backend through ecowitt.net instead of a LAN forwarder:
  `ECOWITT_APP_KEY` + `ECOWITT_API_KEY` (or Settings → Integrations →
  Ecowitt Cloud in the app) polls every weather station on the account
  once a minute, backfills the last day on first start, and carries the
  same batteries, sensor channels and tipping-gauge-over-haptic rain
  rule as the local `/ingest/ecowitt` path. Devices are keyed by their
  real MAC; the local path stays the recommended door on a LAN.
- **Govee CO₂ monitor (Path J).** A GoveeLife H5140 (or air-quality
  sibling) feeds the backend through Govee's Platform API: `GOVEE_API_KEY`
  (or Settings → Integrations → Govee in the app) polls every Wi-Fi air
  monitor on the account once a minute. CO₂, temperature and humidity,
  and PM2.5 where the model has it, land in the same columns an
  AirGradient fills; each monitor is its own `5D:5D:08:…` device with the
  air card. A monitor with no particle sensor gets a CO₂ hero and a
  24-hour CO₂ chart instead of "No PM data", in the app and on the
  public page.
- **The Comfortable Months.** A story card that ranks the calendar by how
  much of a waking day (7 am to 10 pm) the feels-like temperature sat
  between 60 and 80 °F, this year beside the record, from a new
  year-keyed comfort ledger (`comfort_rollups`) folded at ingest. An
  existing archive fills it with one background rebuild at first boot.
- **The morning report at a minute you choose.** `digest_minute` beside
  `digest_hour` on `PUT /api/alerts` (0 to 59; the app's Send around is a
  clock picker now), so the report can go at 7:29 instead of on the hour.
- **Server backups carry every alert preference.** Backup format 2:
  storm settings, rain start and heat day, quiet hours, digest hour and
  minute, per-device storm summaries and rule severity all round-trip;
  a format-1 file still restores.
- **`trim-head`.** `python -m app.maintenance trim-head --mac M
  --before-ms T --apply` drops a station's first readings from before it
  was outside (the sensor that spent its first hour on a desk), backs
  them up in full beside the database, and refolds that station's
  rollups.
- **Air monitors on the public page.** An AirGradient (or any air-only
  device) named in `PUBLIC_DASHBOARD_MACS`, or included by `all`, now
  renders its own air card: PM2.5 with its US EPA 2024 band (Good through
  Hazardous), PM10, CO2 with 1000 and 2000 ppm called out, TVOC and NOx
  indexes, temperature and humidity when the monitor reports them, and a
  24-hour PM2.5 chart. No weather hero, wind, rain, pressure or records for
  a monitor, and `PUBLIC_DASHBOARD_FIELDS` keeps applying to weather
  stations only. `/embed` carries the same card. The apps' Public web page
  picker lists monitors with an "Air quality" caption; until now they were
  hidden from it and dropped by the page.

### Fixed
- **History thinning no longer stalls ingest.** The first real pass over
  a multi-year archive held the database's single writer for minutes per
  step, and every station post in that window answered 503. Thinning is
  now a nightly batch job: it runs only inside a quiet-hour window you
  choose (`HISTORY_THIN_WINDOW_START`, default 02:00 station-local, for
  at most `HISTORY_THIN_WINDOW_MINUTES`, default 120), deletes a couple
  of thousand rows per short transaction with a pause between them,
  shrinks the batch on its own when a step runs long, backs off when the
  database is busy, and resumes the next night exactly where it stopped.
  The JSON trim (`HISTORY_JSON_DETAIL_DAYS`) runs in the same window
  with the same bounded steps, sharing the night's minutes. A big
  archive takes several nights the first time; readings keep flowing
  throughout. It never runs at boot. `GET /api/history-retention`
  gains the window knobs (also settable from the app) and a
  `thin_progress` document with `nights_remaining`; the server logs one
  summary line per night.
- **Ingest no longer fails while a large archive rebuilds its chart
  index.** The deferred rebuild held the database's single writer for
  minutes on big archives, and every write in that window (station
  posts, push-relay challenges) answered 500 "database is locked". The
  index is now built under a new name and swapped in afterwards, so
  charts stay covered during the build, and station posts that arrive
  while it runs are held in memory and written in order once it
  finishes (`{"queued": true}` in the response). A lock that still
  wins answers 503 with `Retry-After: 5` instead of 500, so relays and
  boards can back off.
- **A rollup rebuild no longer starves every other writer.** The
  boot-time rebuild committed per batch and re-took the lock at once, so
  for its whole run ingest, push registration and the alert tick
  answered "database is locked". It now folds 1,000 rows at a time and
  yields half a second between batches; a big archive takes minutes
  longer and drops nothing.
- A reading parked behind the chart-index rebuild and answered 200 was
  dropped if its replay failed for any reason other than the lock; it
  is re-parked and retried, three times, before being dropped with the
  reason.
- Anonymous status-page hits past the count cache's expiry each spawned
  their own full COUNT(*); one recount per station now, reaped at
  shutdown with every other app-owned task.
- An expired database snapshot could still be downloaded by a direct
  GET; it now answers 410 and is removed.
- Ecowitt Cloud: a stale outdoor-temperature timestamp no longer freezes
  the whole reading (the newest core group stamps it and a group more
  than 15 minutes behind is left out), and the 24-hour bootstrap window
  is sent in the device's own zone rather than UTC.
- A bearer or ingest token containing non-ASCII bytes answered 500
  instead of 401.
- A migration killed mid-backfill (the lightning columns, the storm
  capture) could leave its columns present and the backfill skipped
  forever; both now record a pending key and resume on the next boot.
- The widget-refresh push no longer lets a failed dead-token prune
  re-send reload pushes every tick for the length of a database hiccup.
- Indoor dew point now has the same plausibility band as the outdoor
  one, whether the console sent it or the server derived it.

### Docs
- The public README's API table and the module layout in AGENTS.md now
  list the stories endpoint and the story and almanac modules.

## [1.9.1] — 2026-08-30

### Fixed
- **The embed's scripts actually run now.** The security policy
  (`script-src 'self'`, correctly strict since it shipped) silently
  blocked the public pages' two inline scripts in every browser: the
  loading spinner never faded once it appeared, and the embed's
  auto-height messages were never posted — iframes never auto-sized, in
  any browser, ever. The exact script bodies are now allowed by sha256
  hash (no `unsafe-inline`), and a test hashes the scripts as actually
  served so a future edit can't silently regress. If you iframe your
  `/embed` with the auto-height snippet, it starts working with this
  release — you can drop any fixed iframe height.

## [1.9.0] — 2026-08-29

### Added
- **Ecowitt gateways post directly** (`POST /ingest/ecowitt`): point any
  GW1000–GW3000 gateway or console's "Customized" upload at your backend —
  no vendor cloud, no extra hardware. Metric consoles are converted on
  ingest, per-sensor battery flags feed the health watcher, and on
  dual-rain stations the tipping gauge wins over haptic rain (which
  phantom-tips when the mast gets bumped). See README Path G.
- **WeeWX bridge** (`weewx-bridge/`): a small extension that POSTs every
  archive record from an existing WeeWX install to `/ingest/custom` —
  any of WeeWX's 70+ station families rides along. See README Path H.
- **AirGradient LAN polling** (`AIRGRADIENT_LOCAL_HOSTS`): LAN-local
  backends can poll AirGradient monitors' local API directly — no cloud
  token needed. The cloud-token integration from 1.8 still works
  everywhere.
- **Morning report**: at your chosen hour, the daily digest becomes a
  full weather report — yesterday's numbers per station, the overnight
  alert log with severity dots, and today's outlook — as a formatted
  HTML email (plain-text alternative included) plus a compact morning
  push. With the iOS app, the same report lands as a lock-screen Live
  Activity card. Set the hour in the app (Settings → Notifications);
  push-only installs get the phone half without any SMTP config.
- **Climate endpoints** (ride the insights rollups, on by default):
  `GET /api/devices/{mac}/climate?year=` — twelve month rows
  (means, extremes with dates, rain, heating/cooling/growing degree
  days) plus annual totals and the running water year
  (`WATER_YEAR_START_MONTH`, default October);
  `GET /api/devices/{mac}/daily-series` — one row per local day for
  year-span charts; `GET /api/devices/{mac}/reports/noaa?year=[&month=]`
  — the classic NOAA-style fixed-width climate report as plain text.
- **Week records**: `/api/devices/{mac}/records` gains a `week` period —
  the trailing 7 local days, matching the charts' "7d" grammar.
- **Storm history**: `GET /api/devices/{mac}/storms` returns the
  structured stats behind recent storm summaries (total, peak rate,
  temps, gust, duration), newest first.
- **Write-access share links**: a second share tier the app can mint —
  station operations only (rename/relocate a device, alert toggles,
  threshold rules, push registration for the holder's own phone).
  Everything administrative stays owner-only, and every write by a
  shared link is attributed in an audit log (`GET /api/write-audit`:
  who, what, when — label + token tail, never the credential).
- **History aging** (all optional, off by default): thin raw rows older
  than `HISTORY_DETAIL_DAYS` to one per `HISTORY_KEEP_INTERVAL_MINUTES`,
  and/or drop the raw JSON payload past `HISTORY_JSON_DETAIL_DAYS`
  while keeping every row's typed columns. Daily rollups keep every
  day's true extremes either way. App-managed at
  `GET/PUT /api/history-retention` (app-stored values win over env);
  `GET /api/storage` breaks down where the database's bytes live.
- **Major alert tier**: threshold-rule urgency is now
  minor / standard / major / urgent. Major ignores quiet hours as a
  normal notification; urgent additionally arrives Time Sensitive
  (breaks through iOS Focus). Unknown future tiers round-trip verbatim
  through older clients instead of being downgraded.
- **Graceful major upgrades**: a release can vouch that it installs
  hands-free from your version (`upgrade.json`, `seamless_from`), which
  unlocks the one-tap update path across a major-version boundary.
  Unvouched majors still require the classic follow-the-release-notes
  upgrade. Automatic updates never cross majors regardless.
- **Disk-space visibility**: `/api/version` carries a disk block
  (total/free/used %), and a `disk_low` alert warns before the volume
  fills.
- 37 new typed columns from a field survey (soil temperature probes,
  leaf wetness, lightning details, and more), so those readings chart
  and record without the raw-JSON payload. Piezo (haptic) rain folds
  into the existing rain columns as a fallback.
- Insights rollups are ON by default (set INSIGHTS=0 to opt out): the
  climate endpoints, fast records on large archives, and history
  thinning all ride them, and a needed backfill now self-schedules in
  the background on boot instead of requiring a manual rebuild call.

### Changed
- Live Activity push-to-start tokens are stored app-wide, fixing
  starts for every activity type (storm/heat/rain/morning) — iOS hands
  every type the same token, and the old per-activity storage let the
  last registration win.
- Historical-import column backfill runs in smaller chunks, bounding
  the write-lock hold on small machines.
- The storm-summary notification's stat line is restructured to fit a
  single lock-screen banner line (`Hi 80°F | Lo 70°F | Gust: 25 mph`),
  and one-sided temperature data (sensor up for only part of the storm)
  renders instead of being dropped.

## [1.8.2] — 2026-08-26

### Fixed
- One-tap and automatic self-updates now authenticate correctly against the
  Fly Machines API. Deploy tokens (`fly tokens create deploy`) are macaroon
  tokens, which Fly accepts under the `FlyV1` scheme; the updater was
  sending them as `Bearer`, so the update step could fail with an auth error
  on servers provisioned by `setup-fly.sh`. Either token form stored in
  `FLY_API_TOKEN` (with or without the `FlyV1 ` prefix) now works.

## [1.8.1] — 2026-08-26

### Fixed
- Upgrading a large archive no longer risks a startup crash-loop: the
  one-time chart-index rebuild that 1.8.0 ran during boot could outlive
  a platform health-check window on million-row databases (the machine
  was killed mid-CREATE and restarted into the same rebuild forever).
  Archives past ~200k rows now boot immediately and rebuild the index
  in the background; charts are slower but correct until it completes.

## [1.8.0] — 2026-08-26

### Added
- Smart weather alerts: rapid temperature drops, wind ramps, sustained
  pipe-freeze cold, and gust-front (outflow) signatures — edge-triggered
  with re-arm deadbands, and co-firing kinds group into a single "front
  passage" notification. First-frost-of-the-season one-shot per station.
- Per-rule urgency on threshold alerts (minor / standard / urgent):
  urgent breaks quiet hours; minor stays quiet overnight and rides the
  daily digest. Severity is stored on the alert history and carried in
  webhook payloads.
- Quiet hours (below-warning pushes hold overnight) and a daily digest
  email summarizing everything that fired since the last one.
- NWS alert relay: severe/extreme government alerts push through your
  own channels, deduplicated globally across co-located stations.
- Lightning proximity alerts (episode-based, closer-strike re-alerts,
  30-minute all-clear) for lightning-capable stations.
- Station health watchdogs: sensor batteries (low + recovered), sensors
  gone quiet, pegged-humidity and seized-anemometer flatline detection.
- Storm Watch and Heat Day Live Activity feeds, including a manual
  storm-watch start endpoint for light-onset storms.
- Community upload fan-out: PWSWeather, Windy, WeatherCloud, and CWOP
  with per-target cadence and last-send health on each row.
- Outbound webhooks: every alert POSTs HMAC-signed JSON to registered
  https endpoints (SSRF-guarded), with pause/resume.
- CSV export: every stored column for a station over a range, streamed.
- Derived metrics endpoint: wet bulb, frost point, Delta-T, Fosberg and
  Chandler fire indices, density altitude, pressure tendency, and the
  Zambretti forecaster.
- Forecast snapshots stored as issued (~6h cadence) for future accuracy
  scoring.
- AirGradient air-quality integration: one account token polls every
  monitor; each location becomes its own device with PM1/PM2.5/PM10,
  CO2, and TVOC/NOx index columns. Air monitors are excluded from
  weather-station machinery (uploads, forecast location, NWS polling,
  public page) by design.
- Read-only MCP server (`mcp/`): ask an AI assistant about your
  stations, current conditions, derived metrics, records, and recent
  alerts over the token-gated API.
- iOS 26 push-updated widgets support and per-activity Live Activity
  token scoping.

### Changed
- The status page's per-device row counts are cached (stale-while-
  refresh), taking the anonymous front page from seconds to ~0.2s warm.
- Uploads, forecast snapshots, and widget refresh nudges run
  independently of email/push configuration, and registered webhooks
  count as an alert delivery channel of their own.
- Delta-based alerts and the pressure tendency skip windows that span a
  station outage instead of computing across the gap.

### Fixed
- CWOP connects survive blackholed IPs in the APRS-IS rotation and run
  on uvloop; humidity is clamped to the encodable range.
- Wet bulb reads as the dry-bulb temperature at saturation instead of
  vanishing in fog and rain.
- One malformed stored coordinate no longer skips NWS polling for every
  station, and forecast snapshots tolerate the same.

## [1.7.1] — 2026-08-25

### Fixed
- The public dashboard and `/embed` no longer make a visitor wait for a
  full page rebuild after a quiet spell. A cold rebuild can take several
  seconds on a large history; the server now returns the previous page
  instantly and rebuilds in the background (pages older than 15 minutes
  still rebuild in the foreground). First reported as an embed that
  "takes 10 seconds to load."

## [1.7.0] — 2026-08-25

### Added
- **Rain-start nowcast** (opt-in, `PUT /api/alerts {"rain_start": true}`):
  polls Open-Meteo's 15-minute precipitation model for your primary
  station's location and sends one alert when rain is expected within the
  hour — your station then confirms the real thing. On iOS 17.2+ the same
  event starts a **Live Activity**: a Lock Screen / Dynamic Island
  countdown to the onset, self-expiring after the event. Push-to-start
  tokens register at `POST /api/push/live-activity-token`.
- **Per-device ingest tokens.** Mint a revocable credential per sending
  device (`/api/ingest-tokens`: create/list/rename/reveal/revoke) — valid
  everywhere `INGEST_TOKEN` is, never as an API token. Revoking one board
  no longer unpairs the fleet, and the shared token keeps working.
- **Token auto-upgrade.** A device posting with the shared token can send
  `X-Token-Upgrade: request` and receives its own token in the ingest
  response — idempotent per device, self-healing after a device wipe,
  capped, and never issued to devices still in probation. The LilyGO
  firmware in this repo does this automatically on fresh flashes.
- **Alert history.** `GET /api/alerts/recent` lists what fired and when
  (device-down, rules, smart, storm, nowcast), backed by a capped
  `alert_log` table.
- **Alert rule editing.** `PATCH /api/alerts/rules/{id}` updates a rule's
  threshold or target station in place, resetting its trigger state.
- **Storm-summary controls.** Per-station mute
  (`PUT /api/devices/{mac}/alert {"storm_summary": false}`) and a
  delivery-channel choice (`storm_channels`: push/email/both). Summaries
  now include the gust front that arrives ahead of the rain window.
- **Read-only capability probe.** `GET /api/session` reports
  `can_write` + `forecast_source` so apps on a share token hide
  owner-only controls; limited reads get town-rounded coordinates
  (1 decimal) so sun times and NWS alerts work for guests.
- Database backup endpoints, rollup-derived rain periods for
  daily-counter stations (with request caching), NCEI climate normals,
  heat/cold distribution insight bands, and an Open-Meteo minutely
  proxy.

### Changed
- **Threshold alerts re-arm only after 15 minutes of continuous
  clearance** — instantaneous wind samples used to re-arm a rule through
  the deadband and fire every few minutes all afternoon.
- Records/summary aggregates ignore non-numeric values stored by upstream
  glitches; the AWN poller sanity-bounds timestamps like `/ingest/custom`.
- The hosted push relay accepts an optional `push_type`/`payload` for
  Live Activity delivery (older relays reject the new fields loudly).

### Fixed
- An `Infinity` alert-rule threshold could persist and permanently break
  `GET /api/alerts/rules`; rule creation now validates finiteness.
- An intermittent 500 on the backup endpoints (a filesystem race on
  SQLite's WAL sidecars), and a backup interrupted by a restart no longer
  wedges the job in "running" forever.
- Deleting a device now clears its storm tracker and probation state — a
  re-registered station no longer inherits an open storm.

## [1.6.2] — 2026-08-21

### Added
- **Light mode for the public pages.** The status page, public dashboard,
  and `/embed` now follow the visitor's system appearance (dark remains
  the default look), and `/embed?theme=light|dark` pins the palette so an
  embedded dashboard can match the page it sits on.
- **App-controllable sharing.** `GET/PUT /api/public-dashboard`
  (owner-token) reads and sets the public page's switch, station
  selection (primary only / `all` / a MAC list), and location label —
  stored server-side, winning over the env values, so the 1.7 apps can
  offer a proper sharing screen. Changes apply immediately (the page
  cache is busted on save).

## [1.6.1] — 2026-08-21

### Added
- **Embeddable dashboard.** `GET /embed` serves the public dashboard alone
  — no status chrome — with framing allowed, so you can put your weather
  inline on your own website with a single iframe:
  `<iframe src="https://YOUR-APP.fly.dev/embed" width="100%" height="1300"
  style="border:0"></iframe>`. Only exists when `PUBLIC_DASHBOARD=1`
  (404s otherwise); every other page keeps its strict anti-framing
  headers. Auto-refreshes every 5 minutes.

## [1.6.0] — 2026-08-20

Data quality, a new station source, records that answer instantly, and a
lot of "the app should not tell you about hardware you do not own".

### Added
- **Lightning.** Tempest strike data is captured (per-interval count, the
  trailing 1h/3h windows, nearest-strike distance), stored in real columns,
  charted, and kept as records ("most strikes in an hour"). Existing
  databases backfill from the raw blobs on first boot, so a storm captured
  before the upgrade still counts. Stations with no detector show nothing —
  never a confident zero.
- **Records from the daily rollups.** Month/year/all-time records are
  answered from pre-folded daily rollups instead of scanning the whole
  archive — a 1M-row archive went from a 110-second timeout to instant.
  Today keeps exact record times; rollups are only trusted when they cover
  the period end-to-end (stale or partial rollups fall back to the raw
  scan). Rain periods (week/month/year) also derive for stations that only
  report a daily counter, like the Tempest.
- **Share read-only access from the app.** Settings mints a per-person
  guest token and hands you a one-tap link; name each link when creating
  it, see every link you've handed out, and revoke one person from the
  app without touching the others (`POST/GET/DELETE /api/guest-tokens`).
  Share recipients get the weather, never the operator view — no SMTP
  identity, no alert recipient emails, no coordinates (the forecast
  endpoint's location echo is stripped for guests too).
- **Integrations in the app.** AmbientWeather, Davis WeatherLink and
  Tempest credentials can be configured from Settings
  (`/api/integrations`); the matching poller starts, restarts or stops
  immediately, no redeploy. Values live on your volume and win over env,
  like the WU key always has.
- **Automatic updates (opt-in).** With `AUTO_UPDATE=1` and an app-scoped
  deploy token, a Fly instance applies an official release about two days
  after it ships — same-major only, never a downgrade, and only after
  verifying the release image actually exists. The setup script offers it
  as a yes/no.
- **The public dashboard carries the app's summary boards** — the 24h
  high/low/gust strip and rain by period — so sharing your station's page
  replaces a screenshot.
- **WeatherFlow Tempest support.** A cloud poller (`TEMPEST_TOKEN` +
  `TEMPEST_STATION_ID`, both free from the Tempest web app under Data
  Authorizations) that reads the station's own coordinates and name, so a
  Tempest gets a working forecast and sunrise without any further setup.
  Note that the Tempest REST response is **metric** regardless of what the
  `station_units` block advertises.
- **Storm summary alerts.** One notification a set time after the last
  reported rain, summarising the whole event — duration, total, peak rate,
  temperature range and top gust — instead of alerting during it.
  `STORM_SUMMARY`, `STORM_SUMMARY_QUIET_MINUTES`,
  `STORM_SUMMARY_MIN_TOTAL_IN`, and configurable from the app.
- **Read-only guest tokens** (`GUEST_API_TOKENS`, comma-separated) for
  sharing your station with family. Accepted on reads and refused on every
  write, and each one is revocable on its own.
- **Setup codes.** `setup-fly.sh` now prints a single code carrying the
  backend URL and token, so nobody has to retype a 64-character hex string
  into a phone. It prints a separate read-only share code too.
- **The written forecast** from The Weather Company is passed through
  (`daypart.narrative`), for the app to show above the six-day strip. It was
  already in the payload being fetched and was simply discarded.
- Alert rules and smart alerts now report their firing state on
  `GET /api/alerts` and `/api/alerts/rules`, so a client without a push
  channel of its own can raise them locally.

### Fixed
- **The setup script's auto-update token was broken on arrival.** It
  stripped all whitespace from the Fly deploy token, but the interior
  space in `FlyV1 fm2_…` is part of the credential — every scripted
  opt-in stored a token the platform rejects. Now preserved (and passed
  via stdin, never argv).
- **The public page's 24h board understated every extreme.** The window
  is served as 1-minute averaged buckets, and the board took the max of
  the averages — a 21 mph gust could render as 12. It now reads the
  per-bucket true extremes.
- **Repaired data heals the Records screen.** Data repairs mark the
  rollup ledgers dirty; records fall back to raw scans (correct, slower)
  until a background rebuild — kicked off automatically at boot —
  re-folds history. A cleaned wind spike no longer lives on as a
  displayed record.
- **Saving wrong cloud-source keys is no longer a silent success.** The
  server tries the credentials once on save and the app shows the
  failure next to the field instead of an "On" that never produces data.
- **Cleared tokens stay cleared on the Mac.** The pre-1.6 login-keychain
  copy resurrected a deleted API or ingest token at relaunch — the
  poller could quietly resume posting with a credential you removed.
- **Sustained wind can no longer exceed its own gust.** The plausibility
  bands are a per-field check, so wind garbage landing inside every band
  walked straight through. An internal-consistency check now condemns the
  whole speed set when a reading contradicts itself, and
  `clean_implausible` finally applies the anemometer-sibling rule the live
  ingest path already had — the asymmetry that left in-band 51-55 mph
  "sustained" winds behind after a 255 mph gust was swept.
- `maintenance.clean_wind_inconsistent` retro-applies the same rule to
  stored history.
- A station with **no solar sensor** no longer reads as permanent night.
  `solarradiation` defaulting to zero meant a moon and the word "Night" at
  noon, forever, for most Davis and many Ecowitt units.
- **A colliding neighbor sensor can no longer rebaseline your rain
  counter.** The level-shift confirmation now requires the new level to
  hold for five minutes of posts (the guard evaluates every relay post,
  not just stored rows), and a level that falls back to the old baseline
  is remembered and refused for a day — a real level shift never reverts.
- **Storm summaries no longer fabricate back-dated storms** after the
  checker was off: a counter baseline older than six hours rebaselines
  silently instead of counting weeks of accumulated rain as one event.
- **Device probation forgets cold trails.** Corrupt-packet sightings
  spread further apart than the TTL no longer accumulate to admission, so
  a recurring bit-flip can never slowly mint a phantom station.
- Daily-rain derivation refuses lifetime cumulative counters and handles
  DST week/month boundaries exactly; a Tempest reading whose only content
  is lightning is stored, not discarded.

### Changed
- Storm and alert preferences resolve app-managed values over environment
  defaults, matching how the SMTP transport already worked.

## [1.5.1] — 2026-08-15

Data-quality fix for imported history. Weather Underground serves 255
(`0xFF`, the single-byte "no reading" sentinel) as a literal wind speed
when a station's anemometer drops out. Those values were being stored as
real readings and taking over all-time wind records.

### Fixed
- **Wind plausibility ceiling lowered from 260 mph to 254 mph.** The band
  exists to reject decode garbage without ever clipping a real reading,
  so it was set above the 253 mph world-record gust — but that left 255
  inside the band, and the sentinel sailed through. 254 still clears the
  world record and rejects `0xFF` every time.
- **The Weather Underground importer now applies the plausibility bands.**
  It was the only write path into `observations` with no quality checks
  at all, so whatever an archive held was stored as fact.
- **A rejected wind value now also clears the other wind speed channels
  on that reading.** They come from one anemometer, so if it reported an
  impossible value it was faulting, and its remaining speed readings are
  not evidence either. Clearing only the out-of-band field left behind
  in-range garbage (89.7–213.3 mph "sustained" winds on rows whose gust
  had just been rejected) that the bands could never catch on a later
  pass. Wind direction is unaffected — separate sensor channel.

### Added
- `maintenance.clean_implausible()` retro-applies the plausibility bands
  to already-stored history for operators who imported before this
  release. Dry-run by default, streams a JSONL backup before writing, and
  clears values field-by-field — rows and days are never deleted, so a
  reading with one bad field keeps its good ones. Run
  `POST /api/insights/rebuild` afterwards, since the daily rollups hold
  their own per-field maxima and do not notice an observations edit.

## [1.5.0] — 2026-08-13

The data-quality release: plausibility guards keep sensor glitches out
of your records, sensor drift becomes visible, and WU forwarding keeps
a Weather Underground station alive after vendor forwarding shutdowns.

### Added
- **Weather Underground live forwarding** (`PUT /api/devices/{mac}/wu-station`
  with `upload_enabled` + write-only `upload_key`): posts a station's
  readings straight to wunderground.com, throttled to 60 s per station,
  health surfaced in `GET /api/sources`.
- **Ingest plausibility bands** (`INGEST_PLAUSIBILITY_BANDS`, default on):
  per-field physical bounds beyond world-record extremes — decode garbage
  (bit-flip temperatures, negative rain, 3000 mph gusts) is nulled
  field-by-field before it reaches records, rollups or alerts.
- **Daily-rain + temperature spike guards**: the yearly-rain guard's
  rate×elapsed allowance and level-shift rebaseline now also cover
  `dailyrainin` jumps and impossible temperature steps
  (`INGEST_MAX_TEMP_JUMP_F`, default 40 °F + 60 °F/h accrued allowance).
  A persistent new level (sensor swap) is accepted on the second sighting.
- **Per-day temperature series** (`GET /api/insights/daily`, INSIGHTS-
  gated): rollup-backed lo/hi/mean per day — powers the app's sensor-
  drift card.
- **Elevation-based sea-level pressure correction**
  (`STATION_ELEVATION_FT` + `PRESSURE_ABSOLUTE_MACS`): absolute-pressure
  sensors (e.g. a WH32B over SDR) are corrected to sea level from the
  operator's real elevation; the true absolute reading is kept in
  `baromabsin`.
- Insights: rain-gap fields (last rain day/amount, current + per-year
  longest dry streak).

### Fixed
- WU import: single automatic retry on a transient transport error
  (same-day, budget-respecting), and millisecond-epoch timestamps from
  pre-2019 WU archives are normalized instead of rejected.
- Pressure correction is applied BEFORE the plausibility bands, so
  high-elevation stations aren't nulled by the sea-level band.
- First insert from the Mac app's WLL poller without an explicit name is
  labeled "Davis WeatherLink Live" (was "Davis Wll Local"); an explicit
  `device.name` is still the only thing that renames an existing station.

## [1.4.0] — 2026-08-12

The history release: import your Weather Underground archive, explore it,
and get server-side statistics — plus a TWC forecast option and a deep
security/robustness pass (99 review findings fixed).

### Added
- **Weather Underground history import** (`POST /api/import/wu` + status/
  cancel): day-by-day backfill of a station's WU archive into your own
  database. Idempotent, quota-aware (~1,400 calls/day with resume), dry-run
  mode, per-device station mapping (`PUT /api/devices/{mac}/wu-station`).
- **Insights** (opt-in `INSIGHTS=1`): daily/hourly rollups maintained at
  ingest + `GET /api/insights` — heat and cold ledgers (incl. frost-free
  season), rain year-over-year, monthly anomalies, temperature and
  feels-like month×hour grids, degree days. `POST /api/insights/rebuild`
  backfills rollups for existing data.
- **TWC forecast source** (`GET /api/forecast?source=twc`): 5-day forecast
  via a free WU PWS-owner key; automatic marked fallback to Open-Meteo on
  any failure. App-managed key storage (`PUT /api/config/wu-key`,
  write-only like the SMTP password) or `WU_API_KEY` env.
- **Email alert scope**: `email_scope=device_down` limits email to
  device-down alerts while push keeps everything.
- Ranged history (`end_ms`) for month browsing; battery status from relay
  sources now mapped end-to-end.

### Fixed
- 99 findings from a deep code review, including: API keys no longer
  leak into server logs via HTTP client logging; overflow/junk metric
  values can no longer permanently break `/records`/`/summary`; restore
  validates input before touching existing data; imports resume after
  transient network failures instead of re-burning quota; `database is
  locked` errors under concurrent writes (busy_timeout + batched
  rebuilds); many hardening and correctness fixes across ingest, alerts,
  relay, and the public dashboard.

### Changed
- `/history` accepts up to 745 hours (DST-long months).
- Setup scripts hide credential prompts; docs cover all new settings.

## [1.3.2] — 2026-08-11

Fast-follow to 1.3.1. If you configured the yearly-rain offset calibration
introduced in 1.3.1, upgrade now — it corrupted rain history in production
within an hour of release and has been removed.

### Fixed — data integrity
- **Yearly-rain offsets removed** (`INGEST_YEARLY_RAIN_OFFSETS` is now inert
  and ignored): applied to a station whose yearly counter already is true
  year-to-date, the offset clamped the real total to 0.0, and rows stored
  before an offset was configured used the unshifted scale, so
  year-over-history deltas went negative and yearly-rain records vanished.
  Raw counter values now pass through untouched.
- **A persistent rain-counter level shift no longer disables rain forever.**
  The ingest glitch guard rejects impossible jumps, but a genuine level
  shift (counter swap, station recalibration) previously kept every
  subsequent reading nulled. One corroborating reading at the new level now
  rebaselines the guard — and corroboration must arrive at least 90 s after
  the rejection, so rtl_433's duplicate decodes of a single radio
  transmission (or a neighboring sensor on a colliding radio ID) can't
  confirm themselves.
- **Yearly-rain history repair tool** (`app/maintenance.py`): repairs
  history corrupted by the removed offsets, streams its pre-repair backup in
  constant memory (the previous whole-table read could OOM small instances),
  and handles rows from before the first counter era boundary.

### Fixed
- Writes with a **valid read-only token** now return **403 with an explicit
  "this access token is read-only" message** instead of 401 "invalid token",
  which misread as broken credentials. Unknown tokens still get 401.

## [1.3.1] — 2026-08-11

Numbered 1.3.1 rather than 1.3.0 deliberately: a handful of early instances
were deployed from pre-release 1.3.0 code that predates the fixes below, so
the 1.3.0 string already exists in the wild attached to different code. If
`/api/version` says 1.3.0, upgrade — you have the early build.

Ships alongside Zasder Weather 1.3.0 for iOS, watchOS and **macOS** — from
this release the apps and the backend share one version number. This release
also absorbs three full code-review rounds (≈350 findings worked); the
data-integrity and security items below are the ones self-hosters will feel.

### Fixed — data integrity
- **Davis wind and solar were silently discarded at ingest** when fed by the
  bundled SDR relays: the relays sent the backend's *column* names
  (`windspeedmph`, `winddir`, `solarradiation`) where the ingest contract
  reads `speed_mph` / `direction` / `solar_wm2`. If you run `davis-relay` or
  the rtl_433 Davis path, update the relay too — wind and solar start
  appearing again.
- **A calm reading no longer suppresses the whole post**: relays treated
  0.0 mph (and 0 °F) as "no data" and skipped posting, stalling temperature
  and humidity until the wind picked up.
- **Cold-weather "feels like" was wrong end to end**: relays computed heat
  index regardless of temperature, and the backend prefers a source-provided
  feels_like. Heat index now applies only ≥ 80 °F, wind chill ≤ 50 °F.
- Non-finite readings can no longer poison a station: an overflow string like
  `"1e999"` used to ingest as `inf` and break `/current` and history JSON for
  that row's lifetime. Scrubbed at ingest AND at the storage choke point.
- Out-of-order posts no longer regress a device's `last_seen`/name/location
  (no more false stale alerts after a delayed packet).
- Timestamps get sanity bounds: far-future clamps to server time, ancient
  posts are rejected instead of stored.
- Deleting a device now also removes its location and alert state, so a
  re-registered MAC no longer inherits either.

### Fixed — alerts & push
- **A device-down alert whose first delivery failed was dropped forever**
  (state advanced before delivery). Delivery failures now retry on the next
  tick until one succeeds.
- Threshold alerts gained a re-arm deadband, ending flapping notifications
  when a reading hovers at the threshold.
- A missing or misspelled `APNS_ENV` no longer silently prunes every
  registered push token (`BadDeviceToken` on guessed environments is treated
  as config error, not a dead device). Same fix applied to the relay path and
  FCM (prunes only on `UNREGISTERED`).

### Security
- The WeatherLink API key no longer appears in logs on failed polls (it
  travels as a query parameter; error messages now carry the path only).
- The read-only reviewer/demo token can no longer read operator PII: station
  coordinates are stripped from `/api/devices`, and `/api/config/backup` is
  write-gated.
- The unauthenticated relay challenge endpoint is rate-limited per client IP
  (keyed on the edge-provided address, not spoofable `X-Forwarded-For`) with
  a hard cap on stored challenges.
- App Attest verification now checks certificate validity windows and
  requires the AT flag.

### Added
- **`GET /api/sources`** — health of each ingest source: configured or not,
  last success, last error (with credentials redacted). A poller that
  quietly stops is now distinguishable from dead hardware.
- **`GET /api/config/backup` / `POST /api/config/restore`** — server-side
  configuration backup (alert rules, prefs, device locations). Tokens and
  SMTP passwords are never included; restores validate before deleting.
- Ingest hardening: malformed JSON types return 400 instead of 500.

### Upgrading
`./bin/upgrade.sh` as usual. If a release edits `fly.toml`, the script now
carries your app/region pin across the pull and restores it even when the
pull fails. Update any bundled relays/pollers at the same time to get the
Davis field fix.


## [1.2.2] — 2026-08-09

Fixes found by a second review pass (CodeRabbit) after 1.2.1 shipped, plus a
round of setup fixes prompted by a self-hoster who got stuck. All fixes — no
configuration changes needed.

### Added
- **`wll-poller/bin/setup-macos.sh` — one-command WeatherLink Live setup on a
  Mac.** You no longer need a Raspberry Pi or Docker to run the WLL poller: any
  always-on Mac works. The script asks three questions, verifies each answer
  (it reaches your WLL, reaches your backend, and posts one real reading so a
  wrong token fails immediately instead of silently), then installs a launchd
  agent that starts at login and restarts itself. `--uninstall` reverses it.

### Fixed
- **`setup-fly.sh` accepted anything as an app name.** Pasting the next command
  from the README into the "App name:" prompt — an easy mistake, since the
  prompt looks like an ordinary Terminal line — sent that whole string to Fly,
  which rejected it with an unrelated-sounding *"Name blocked by abuse filter"*.
  App names are now validated against Fly's rules, and a pasted command gets
  told it's a command, not a name.
- **Setup docs assumed you knew how to edit a file from the Terminal.** A bare
  `# edit: WLL_HOST, BACKEND_URL, INGEST_TOKEN` comment was the only instruction
  for a required step. The READMEs now say which editor to use (`open -e` on
  macOS, `nano` on Linux), state plainly that `#` lines are comments, and say
  where `zasder-install-summary.txt` is written — with a `find` command for when
  it's lost.
- The `wll-poller` README and its unit test both claimed THSW was the preferred
  "feels like" source; the code has deliberately used heat index since it landed
  (THSW runs 5–10°F hotter than every other source in the app). The test was
  asserting behaviour the code doesn't have.
- **Smart alerts could cry wolf.** The 3-hour pressure-tendency lookup fell back
  to the earliest reading on file when nothing older than the window existed, so
  on a young device a "3h delta" could actually span minutes and fire a bogus
  storm alert. It now reports "not computable" instead. Rain rollups keep the
  earliest-row fallback they legitimately want.
- **`/metrics` could break an entire Prometheus scrape.** A non-finite reading
  rendered as `inf`, which isn't a valid sample value. (The public dashboard's
  copy of this guard was fixed in 1.2.1; the exporter had its own.)
- **Indoor temperature/humidity were missing from bucketed history**, so any
  client charting a window longer than 6 hours saw no indoor data — the iOS
  dashboard's indoor sparkline was blank. Both fields are now selected and
  covered by the chart index.
- **Temperatures on the public dashboard rendered without a unit** — "115" next
  to a "30.04 inHg" that had one.
- **A legitimate "wettest day" could be suppressed** if every reading in the
  period sat above the cumulative-counter threshold (a station that came online
  mid-downpour). The counter is now judged once over all history.
- The records cache could evict a lock that was still held, letting a duplicate
  computation run for the same device.

### Changed
- The public status page caches its rendered dashboard for ~100s and coalesces
  concurrent cache misses, so the one unauthenticated compute path stays flat
  under load instead of running a full 24h aggregation per request.
- Test suite no longer touches the network for push either (APNs/FCM/relay env
  is blanked alongside the cloud-poller keys).

## [1.2.1] — 2026-07-28

A full code-review pass over the backend. All fixes — no config changes needed.

### Security
- **AmbientWeather API keys no longer reach the logs.** AWN takes the keys as
  query params and httpx's error message embeds the full URL, which the pollers
  logged via `log.exception` — so any AWN 401/429/5xx wrote **both credentials in
  plaintext** to your logs. The client now raises a scrubbed error (status +
  path only). If you run the AWN poller, consider rotating your keys.
- **`/metrics` no longer publishes full MAC addresses.** It's open when enabled,
  so it now masks them to the last two bytes, matching the status page.

### Fixed
- **Smart alerts never fired.** The pressure-tendency lookup hit a rain-only
  assertion, raising on every check and taking frost + heat down with it.
  `SMART_ALERTS=1` now works as documented.
- **Wind roses could point the wrong way.** Wind direction is modular, so
  averaging 355° and 5° gave 180° — due *south* for a north wind. Bucketed
  history (>6h windows) now uses a circular mean.
- **Real wind gusts were being discarded.** The glitch guard compared a gust
  against `4 × sustained`, so when sustained wind read 0 — a squall front
  hitting a calm station — every gust above the floor was dropped. The
  maintenance cleaner had the same flaw and was deleting them permanently.
- **`/api/devices/{mac}/records` could return an empty body.** A request landing
  while a background computation was in flight got a 200 with `{}` (blank
  Records screen). Unknown MACs now 404 instead of populating an unbounded cache.
- **Charts could end early.** A short, busy window hit the row limit and dropped
  the *newest* rows.
- **The public status page could 500** on a non-finite wind direction.
- **MQTT no longer blocks startup.** `connect()` ran on the event loop, so an
  unreachable broker stalled all serving/ingest, and a failure left MQTT dead
  until redeploy. It now connects off-loop and retries with backoff.
- Rain rollups no longer surface a "wettest day" derived from a non-resetting
  cumulative counter, and `bin/maintenance` can purge existing artifacts.

### Internal
- Test suite no longer reaches the network (it was falling back to `.env` and
  polling the live AWN API): **131s → 4.5s**, 193 tests.

## [1.2.0] — 2026-07-17

### Added
- **Records & extremes.** New `GET /api/devices/{mac}/records` returns per-metric
  highs & lows — with the local time each was set — over today / this month /
  this year / all-time (temp, feels-like, dew point, humidity, pressure, wind,
  gust, UV, solar, rain). The public dashboard gains an all-time **Records**
  strip (hottest, coldest, peak gust, wettest day, high/low pressure).
- **Smart alerts** (opt-in, `SMART_ALERTS=1`). Weather-intelligent alerts that
  need no threshold config, delivered over the same email/push channels:
  **frost/freeze risk** (`SMART_ALERT_FROST_F`, default 35°F), **dangerous heat**
  (`SMART_ALERT_HEAT_F`, default 105°F feels-like), and a **rapid pressure drop**
  (`SMART_ALERT_PRESSURE_DROP_INHG`, default 0.06 inHg over 3h → storm approaching).
  Edge-triggered like threshold rules.
- **Prometheus `/metrics`** (opt-in, `PROMETHEUS_METRICS=1`). Every device's
  latest reading as Prometheus gauges — point Prometheus/Grafana at it for
  dashboards and alerting.
- **MQTT publishing with Home Assistant auto-discovery** (set `MQTT_HOST`). Each
  reading is published to `<prefix>/<node>/state` and retained HA discovery
  configs make every sensor appear in Home Assistant automatically, with the
  right units/device-classes. Config: `MQTT_PORT`, `MQTT_USERNAME`,
  `MQTT_PASSWORD`, `MQTT_TOPIC_PREFIX`, `MQTT_DISCOVERY_PREFIX`.

## [1.1.1] — 2026-07-16

### Security
- **LilyGO firmware: no anonymous re-provisioning after a token wipe.**
  Previously, when the backend rejected 5 consecutive posts with 401 the board
  wiped its token **and** cleared the `provisioned` flag, dropping back to the
  unauthenticated bootstrap state — a window where anything on your LAN could
  `POST /provision` and silently repoint the board at a hostile backend. The
  board now stays **locked** after a wipe. Re-pairing requires a per-device
  **setup key**: a random 8-char secret minted on first boot, stored in NVS
  separately from the token (so it survives wipes), shown on the OLED (only
  while a re-pair is pending) and the serial boot log, and never exposed over
  HTTP. `/provision` accepts either the current ingest token or the setup key.
  **Self-hosters running a LilyGO relay should reflash** (`pio run -e
  t3_v161_433 -t upload` / `_915`); existing Wi-Fi + backend creds are
  preserved across the flash.

## [1.1.0] — 2026-07-15

### Added
- **Public dashboard** (opt-in, `PUBLIC_DASHBOARD=1`). The status page at `/`
  can show a live, read-only view of your station — current conditions plus
  inline 24-hour charts and a link to the iOS app — in place of the app
  screenshots. Fully server-rendered (no client JS, no public data API; `/api/*`
  stays token-gated). Configure which station(s) with `PUBLIC_DASHBOARD_MACS`
  (unset = primary only, `all`, or a MAC allowlist) and which metrics with
  `PUBLIC_DASHBOARD_FIELDS` (default: temp, humidity, wind, pressure, rain).
  The temperature chart overlays the feels-like line, and a **wind rose**
  (16-sector, stacked by speed) rides alongside the wind chart. Page
  auto-refreshes every 2 minutes.

### Fixed
- **Rain rollups fall back to the monthly counter when the yearly counter is
  broken.** After a WeatherLink Jan-1 year reset, a stale yearly-rain baseline
  could clamp the derived weekly total to 0 even while the month showed rain.
  The rollup now detects a broken yearly counter and derives weekly/daily from
  the monthly counter instead.
- **Rain charts now catch sub-hundredth increments** from SDR sources by
  deriving `hourlyrainin` from the cumulative `yearlyrainin` deltas.

## [1.0.0] — 2026-07-13

First formally versioned release. Everything the backend has shipped to date,
now with a version + update mechanism.

### Added
- **Versioning + update check.** `GET /api/version` and the status page report
  the running version; a daily check against GitHub Releases surfaces an
  "update available" banner (opt-out `UPDATE_CHECK=0`).
- **`bin/upgrade.sh`** — one command to pull the latest and redeploy (Fly.io or
  Docker); the SQLite schema auto-migrates on boot.
- **Published Docker image** at `ghcr.io/volneydouglas/zasder-weather-backend`
  so Docker upgrades are `docker compose pull && up -d` (no local rebuild).
- Push notifications to **Android via FCM** (alongside iOS APNs), split by
  platform in the alert monitor.
- **LilyGO discovery mode** (`forward_all`) — post any decoded weather station
  (~180 rtl_433 protocols), not just Atlas/Fine Offset.
- Global request-body size limit (anonymous DoS guard) and constant-time token
  checks across all auth gates.

### Fixed
- **Rain chart missed light rain** from SDR sources: `/history` now derives the
  rain series from the cumulative `yearlyrainin` counter (those stations never
  post `hourlyrainin`), so even 0.01" shows up. Retroactive.
- Starlette bumped to fix the `/static` Range-header DoS (GHSA-7f5h-v6xp-fcq8).
- Public status page no longer discloses device location labels / full MACs;
  the read-only reviewer token can't read captures / discoveries / meters.

[1.0.0]: https://github.com/volneydouglas/zasder-weather-backend/releases/tag/v1.0.0
