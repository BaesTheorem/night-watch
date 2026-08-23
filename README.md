# Night Watch

A two-layer neighborhood safety feed for Kansas City, built because no clean,
legal, real-time, geocoded "what's happening near me" feed exists off the shelf
(Citizen is a closed ToS-violating scrape; PulsePoint locked its API behind a
login in June 2026; KC's open crime data is geocoded but published weeks late).

So Night Watch combines the two halves that *are* available legitimately:

| Layer | Source | Nature |
|---|---|---|
| **Context** | KC Open Data (KCPD), Socrata API | Official, geocoded, but **multi-week lag**. Weekly digest of crime near home. |
| **Real-time** | Broadcastify live scanner feed + local transcription | Live dispatch audio, transcribed on-device with mlx-whisper, matched for near-home streets and priority incidents. |

The context layer keeps it honest and grounded; the scanner layer is the actual
"alert me now" capability. Neither depends on a service that can revoke access
or a ToS we're violating.

![Map showing crime context, live scanner incidents, and a layer filter](docs/map.png)

*The map: crime pins by type, optional live CAD, and live scanner incidents
geocoded from alerts, all toggleable from the Layers panel. (Screenshots use a
generic downtown location and demo data.)*

## How it works

```
crime_pull.py     KC Socrata  ──►  "Neighborhood Watch.md"  (weekly)
nws_pull.py       api.weather.gov ──► weather chip + map polygons + alerts  (every 5 min)
scanner_capture.py   Broadcastify ──► spool/*.wav  (rolling 30s segments)
scanner_transcribe.py  spool/ ──► mlx-whisper ──► match ──► mist-notify + "Scanner Alerts.md"
```

- Capture holds one ffmpeg connection to the feed and writes 16 kHz mono WAV
  segments. It auto-reconnects on drops, kills and relaunches a stalled ffmpeg
  that stops producing segments, and sweeps spool audio a dead transcriber
  never consumed so the disk can't fill.
- Transcribe gates out dead air (peak RMS over 250 ms windows, so a short
  transmission in a mostly-silent segment still gets through) and transcribes
  real traffic locally. Matching is whole-word ("armed" no longer matches
  "alarmed", street "main" no longer matches "maintain"), and Whisper
  repetition loops are collapsed before logging. Segments older than
  `scanner.max_segment_age_minutes` (default 60) are dropped instead of
  transcribed, so a backlog after sleep or downtime never fires hours-late
  alerts.
- Matches are spoken via MIST (`mist-notify`) and appended to a vault note.
  Rate-limited to one alert per reason per 10 minutes; silent during quiet hours.

## Setup

You need two things, both kept out of git:

1. **`config.json`**: copy `config.example.json` to `config.json` and fill in:
   - `home.lat` / `home.lng`: your home coordinates (look up your address on
     any map, right-click → coordinates). Drives the radius filter. **Never
     committed.**
   - `radius_miles`: how close counts as "near home" (0.75 is a good start).
   - `alerts.near_streets`: lowercased street names in/around your radius. These
     are what get matched against spoken dispatch audio. The more complete, the
     better the geo-filtering.
   - `scanner.username` / `scanner.password`: a **free** Broadcastify account.
     Needed because free live feeds are account-gated. *Or* paste a per-feed
     `stream_url` grabbed from the logged-in web player's Network tab (an HLS
     `playlist.m3u8` since Broadcastify's mid-2026 migration; Icecast URLs on
     feeds that still have them). ffmpeg plays either.

2. **Python venv** (transcriber + GUI):
   ```sh
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
   The Whisper model downloads on first run and caches.

3. **Optional:** `brew install terminal-notifier` so alert notifications are
   clickable and open the app (otherwise a native notification is used).

### Run it

```sh
# context layer: try it immediately, no account needed
python3 crime_pull.py

# scanner layer (after config.json has Broadcastify creds):
python3 scanner_capture.py        # terminal 1
.venv/bin/python scanner_transcribe.py   # terminal 2
```

### Desktop GUI

A full-featured control panel (`app.py`, Flask + pywebview, http://127.0.0.1:5018):

- **Dashboard**: service health pills (click to start/stop; a pill tells you if
  the LaunchAgent isn't installed yet), live transcript stream (feed-tagged,
  filterable, and hover to pause updates while you read), scanner alerts,
  counters including a "last heard" staleness readout that goes red if capture
  is on but nothing has been transcribed recently, and a **Listen** control to
  tune into any configured feed's live audio in-app. The status bar shows a
  quiet-hours chip and the worst active weather alert.

![Dashboard with live transcript and scanner alerts](docs/dashboard.png)

- **Map**: Leaflet map with your home marker and radius ring. A **Layers**
  panel (top-right) toggles each layer on/off: crime pins by type (violent /
  property / other), the optional **Live CAD** layer, active **Weather**
  warning polygons (NWS), and the **Live Scanner** layer: incidents geocoded
  (approximately) from scanner alerts that drop onto the map as they're heard
  and refresh every ~10s. All layers refresh in place without resetting your
  zoom or toggles. Crime pins note their publish lag; scanner pins are marked
  approximate. Every pin's popup links to its source: crime and CAD pins open
  the **official record** (fetched live from the open-data portal, with a
  link to the dataset itself), and scanner pins open **transcript context**,
  the surrounding minutes of transcribed radio with the originating lines
  highlighted, so you can read what led up to a call and the aftermath.
  Alert cards on the dashboard have the same context link.
- **Settings**: geocode your address, set radius, add/remove feeds from the live
  KC directory, edit near-streets / priority keywords / quiet hours, toggle voice
  alerts, manage the Broadcastify login. Save and optionally restart capture in
  one click.

![Settings](docs/settings.png)

Launch from `~/Desktop/Apps/Night Watch.app`, or `.venv/bin/python app.py`.

### Run it as services (launchd)

```sh
./install.sh
```

This fills the `launchd/*.plist.template` files in for your checkout, writes real
plists to `~/Library/LaunchAgents`, and loads them. `com.nightwatch.crime` runs
weekly, `com.nightwatch.nws` every 5 minutes, `com.nightwatch.cad` every 15;
`com.nightwatch.capture` and `com.nightwatch.transcribe` are KeepAlive and run
continuously (with a 30s throttle so a crash loop can't hammer Broadcastify).
(The templates use placeholders rather than hardcoded paths, so nothing
personal is committed.)

## Privacy

Your home coordinates, street list, Broadcastify credentials, captured audio, and
transcripts all live in gitignored paths (`config.json`, `spool/`, `data/`,
`logs/`, `notify-*.sh`). Only `config.example.json` (generic placeholder coords)
is committed. The launchd plists are placeholder templates filled in at install
time, so no machine-specific paths are committed either.

The GUI's API binds to loopback only, and is hardened against cross-origin
abuse from other pages you have open: mutating endpoints require a custom
header (which forces a CORS preflight that never passes), and every request
must carry a loopback `Host` (blocks DNS rebinding). This matters because
`config.json` includes `notify_command`, a path the transcriber executes.

## Tests

Pure-logic tests (matching, quiet hours, repetition collapse, formats) run
with no network, audio, or config:

```sh
python3 -m unittest discover tests
```

## Use in another city

Nothing here is hardcoded to Kansas City beyond the example config:

- **Crime layer**: works with any city's Socrata open-data portal. In
  `config.json` set `crime.domain` and `crime.incidents_dataset` to that city's
  crime dataset, and map `crime.fields` to its column names (the date, offense,
  address, and location-point columns). Most large US cities publish a Socrata
  crime dataset; some use ArcGIS instead (a small fetch tweak).
- **Scanner layer**: Broadcastify covers most of the US (and beyond). Set
  `scanner.directory_url` to your metro/county listing page and pick feeds from
  it in the GUI. Capture and transcription are location-agnostic.
- **Alerts**: `home`, `radius_miles`, and `near_streets` are all config.

### Real-time CAD layer

Where a city publishes a genuinely live calls-for-service feed, Night Watch can
pull it as a near-real-time layer (separate from the lagging crime data). Enable
it under `cad` in `config.json`: set `enabled`, point `domain` /
`incidents_dataset` at the live dataset, and map `fields` to its columns
(`config.example.json` ships a working **Seattle** example). It polls every 15
minutes (`com.nightwatch.cad`), shows as the **Live CAD** map layer, and with
`cad.alert: true` notifies on genuinely new calls near home (deduped by id). KC's
own CAD lags, so it's off by default here.

### Severe weather layer (NWS)

`nws_pull.py` polls `api.weather.gov/alerts/active` for the home point every 5
minutes: free, no auth, nationwide, genuinely real-time. Active warnings show
as a status-bar chip (click for the map) and as polygon overlays on the map's
**Weather** layer. New alerts at or above `nws.min_severity` (default
`Severe`) notify like scanner alerts; anything at or above
`nws.override_quiet_severity` (default `Extreme`, the tornado-warning tier)
ignores quiet hours, because that's the one alert worth being woken for. On by
default since it needs only your coordinates; set `nws.enabled: false` to turn
it off.

### Other data sources worth adding

The same "near home, real-time, on-device" pattern extends to other free, official
feeds (good contributions):

- **USGS earthquakes**: free real-time GeoJSON feeds.
- **NASA FIRMS / Watch Duty**: wildfire detection (Watch Duty is West-US).
- **State 511 / Open511**: traffic incidents and road closures.

## Responsible use

This is built for **personal, local** situational awareness. It captures a free
public Broadcastify stream to your own machine and transcribes it on-device. Use
it within Broadcastify's Terms of Service: don't rebroadcast or redistribute the
audio, and don't republish transcripts. It reads only **public** open-data and
public-safety radio. The transcription is imperfect; never treat an alert as a
verified fact or act on it as if it were dispatched to you.

## Cost

$0 as configured. Free Broadcastify account, on-device transcription. Broadcastify
Premium ($30/yr) would only add ad-free streaming and 365-day archive backfill
for overnight gaps. Optional; add it only if the feed proves its worth.

## Honest limitations

- **Context layer lags weeks.** KC publishes crime data late. It's for patterns,
  not "right now." The note self-labels how far behind it is.
- **Scanner geo-filtering is good, not perfect.** Dispatchers speak addresses;
  matching spoken street names from noisy, jargon-heavy audio will miss some and
  false-positive on others. Tune `near_streets` and `SILENCE_RMS` over time.
- **Capture needs the Mac awake.** Overnight sleep = gaps (Premium archive could
  backfill, not wired up).
