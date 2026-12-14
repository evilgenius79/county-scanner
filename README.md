# County Scanner

Turn a police scanner into a local website: people listen live, read what was said, see the day's incidents
on a map, get alerts on their phone, and search everything that was ever recorded.

It runs on one Windows PC next to the radio. Nothing is hosted elsewhere unless you choose to put the site on
the internet.

![The Live page, running in simulator mode](examples/live-page.png)

**See it running:** [rushcounty.online](https://rushcounty.online) is a live site built with this, covering
Rush County, Indiana.

## What visitors get

| Page | What it does |
|---|---|
| **Live** | "Listen live" button that keeps playing with the phone locked, what is on the air now, and a feed of the latest calls with players and transcripts that fill in a few seconds after each call ends. A banner shows incidents happening now. |
| **Summaries** | A written summary of each day, week and month, with the incidents behind it. |
| **Map** | The day's incidents placed on a map from the locations said on the air. |
| **Archive** | Full-text search of every transcript, with filters by channel, date and length. Every call has its own page and audio. |
| **Ask** | Questions in plain English ("any crashes on State Road 3 this week?") answered from the archive. |
| **Alerts** | Phone and browser notifications for the kinds of incident a visitor picks, with no app and no account. |

Every call and incident has a Share button and a proper link preview, and a "Report a problem" link that
reaches you on the admin page.

## What you get as the owner

* An **admin page** (visitor counts, bots, alert sign-ups, problem reports, site notes, transcript review).
* **Edit or hide** any incident or call from its own page when someone asks for a correction or removal.
* Optional **automatic Facebook posts**: significant incidents as they happen and a summary each morning.
* Health checks that put a notice on the site when the radio audio goes silent or the data cable drops, and
  send a notification to your own phone (turn alerts on there, then press "Send problem alerts to this device"
  on the admin page).

## What you need

* A **Windows 10/11 PC** that stays on. (The code is plain Python and should run on Linux, but that has not
  been tried; the setup scripts are for Windows.)
* **Python 3.10 or newer** and **ffmpeg** (`winget install Gyan.FFmpeg`).
* A **radio with an audio output**: any scanner's record or headphone jack into the PC's line-in or a USB
  sound card.
* Optional: a **Uniden scanner with a serial/USB data cable** (developed with a BCD996XT). With it, every
  call is labelled with its channel, frequency or talkgroup, and calls are cut exactly where the squelch
  opens and closes. Without it, calls are cut by sound level and have no channel names.
* Optional but strongly recommended: an **NVIDIA graphics card** (6 GB or more) for speech-to-text. It works
  on the processor alone, far more slowly.
* Optional: an **Anthropic API key** for the AI features (see [AI features](#ai-features)).

## Quick start

```powershell
git clone https://github.com/evilgenius79/county-scanner.git
cd county-scanner
powershell -ExecutionPolicy Bypass -File .\install.ps1
.\start.ps1 -Simulate
```

`install.ps1` creates a private Python environment, installs everything, and writes `config.yaml` with a
random admin password in it. `start.ps1 -Simulate` runs the site with a pretend radio and spoken test clips,
so you can open <http://localhost:8080> and look around before connecting anything. Simulated calls go to
their own database and never mix with real ones.

The first real start downloads the speech-to-text model (about 1.6 GB).

## Setting it up for real

1. **Connect the audio.** Run a cable from the scanner's record jack (or headphone jack) to the PC's line-in.
   Then find the input's name and put part of it in `config.yaml` under `audio.device`:

   ```powershell
   .\.venv\Scripts\python tools\list_audio_devices.py
   ```

2. **Connect the data cable (Uniden scanners, optional).** Set the scanner's serial port speed to 115200,
   close any other scanner software, and check that it answers:

   ```powershell
   .\.venv\Scripts\python tools\find_scanner.py
   ```

   `scanner.port: "auto"` finds it by itself. With no data cable, set `scanner.port: ""`.

3. **Describe your area.** Open `config.yaml` and fill in `server.site_name` and the `area:` section (county,
   state, main town, map centre). Every item is explained in the file.

4. **Download the map data** (optional, makes the incident map work). Set `area.bbox` to a box around your
   county, then:

   ```powershell
   .\.venv\Scripts\python tools\fetch_osm_geo.py
   ```

5. **Start it.**

   ```powershell
   .\start.ps1                                                             # in a window, to watch it work
   powershell -ExecutionPolicy Bypass -File tools\install_autostart.ps1    # or: start by itself at sign-in
   ```

6. **Open the admin page** at `/admin` and paste the `server.admin_token` value from `config.yaml`.

Aim for the level meter on the Live page to peak around -12 to -6 dB during speech. Adjust the Windows
recording level, not the scanner's volume, if you use the fixed-level record jack.

## Putting it on the internet

The site is read-only for visitors; everything that changes anything needs the admin password. Two common
ways to make it public:

* **Cloudflare Tunnel** (free, no router changes, HTTPS included): install `cloudflared`, create a tunnel
  and point a hostname at `http://localhost:8080`. If the tunnel runs on another machine, add that machine's
  address to `server.trusted_proxies` and make sure it is inside `server.allowed_networks`.
* **Reverse proxy and port forward**: for example Caddy with `reverse_proxy localhost:8080`.

Then set `server.public_url` to the address visitors use. Link previews, alerts and Facebook posts are built
from it. Phone alerts need HTTPS.

Live audio is an MP3 stream (`/live.mp3`, 48 kbit/s per listener), so it keeps playing with a phone's screen
locked and over Bluetooth, and the address also works in any player that takes a stream. If the stream cannot
start, the page plays the audio itself instead (about 256 kbit/s). `server.max_live_listeners` caps how many
can listen at once. Recorded calls are small (48 kbit/s MP3, roughly 21 MB per hour of talk).

## AI features

Off by default. With `ai.enabled: true` and an API key in `config.yaml`, Claude:

* corrects each transcript's mis-heard street names, unit numbers and codes, and labels the call's type,
  location and seriousness;
* groups related calls into **incidents** with a title and summary;
* writes the daily, weekly and monthly **summaries**;
* answers questions on the **Ask** page.

Incidents are what the map, the alerts, the "happening now" banner and the Facebook posts are built from, so
those need the AI features on. Live audio, recording, transcripts and the searchable archive work without.

This costs money per use. `ai.daily_budget_usd` (default $5) stops AI work for the day when the estimate
reaches it, and visitor questions have their own cap (`ai.ask_public_daily_usd`, default $2). A quiet rural
county runs well under the default.

Radio transcripts are sent to Anthropic's API for this. Nothing is sent when `ai.enabled` is false.

## Alerts

Visitors turn alerts on at `/alerts` and choose the kinds of incident, how serious, and (if you listed
`area.towns`) which towns. It uses the browser's own push notifications: no app, no account, no phone number,
and the site stores nothing about the person except the anonymous address their browser issued. iPhones need
the site added to the Home Screen first; the page explains how.

## Facebook posts

1. Create a Facebook Page for the site.
2. At developers.facebook.com create an app, and under **Use cases > Customize** add the permissions
   `pages_manage_posts`, `pages_read_engagement` and `pages_show_list`.
3. In the **Graph API Explorer**, choose your app, choose **User Token** (not "Get Page Access Token"), tick
   those three permissions, generate the token, and tick your Page when asked.
4. On the site's admin page open the **Facebook** tab, paste the app ID, app secret and that token, and
   press Connect. The server exchanges them for the Page's own long-lived token and keeps only that.
5. **Publish** the app (Meta's word for taking it live), using your site's `/privacy` page as the privacy
   policy address. Until then only you can see its posts.
6. Choose what gets posted, press **Save**, and use "Send a test post" to check.

Posting to your own Page this way needs no app review.

## Channel names

Scanners shorten names to 16 characters, and trunked systems report talkgroups as numbers.
`data/aliases.json` (created on first run) maps them to full names; `examples/aliases.example.json` shows the
format. Restart the server after editing it.

## Privacy and responsibility

You are publishing radio traffic about real people in your community. Before going public:

* Check that receiving and republishing public-safety radio is lawful where you live.
* The AI is told never to publish dates of birth, phone numbers, licence numbers or social security numbers
  in what it writes. Names and addresses said on the air do appear, as they do in the recordings.
* Transcripts and AI summaries contain mistakes. Every page says so; keep those notices.
* Use the edit and hide tools when someone asks, and read the problem reports.

## Keeping it running

* **Logs** are in `data/logs/` and roll over by themselves.
* **Backups**: the database (`data/scanner.db`) holds every transcript and cannot be rebuilt.

  ```powershell
  .\.venv\Scripts\python tools\backup.py                                  # snapshot into backups\db\
  .\.venv\Scripts\python tools\backup.py --mirror \\OTHERPC\share\scanner  # and copy it to another machine
  ```

  The backup includes a copy of `config.yaml`, password and all, so keep it private.
* **Updating**: `git pull`, then restart. The database upgrades itself.

## Other tools

| Tool | What it does |
|---|---|
| `tools\list_audio_devices.py`, `tools\find_scanner.py` | find the sound input and the scanner's serial port |
| `tools\fetch_osm_geo.py` | download the road and place data the map uses |
| `tools\make_share_image.py` | make the link-preview picture with your site's name on it (needs `pip install pillow`) |
| `tools\dump_memory.py` | read everything programmed in a Uniden scanner into a file (stop the server first; it owns the port) |
| `tools\ai_rebuild_day.py` | redo one day's incidents and summary |
| `tools\backup.py` | back up the database |
| `run_dmr_ingest.py` | experimental: accept calls uploaded by SDRTrunk (RdioScanner format) into the same archive |

## How it works

```
radio audio ──► sound input ──┐
                              ├─► run.py ──► website (live audio, pages, API)
scanner data cable (optional)─┘        ├─► recordings/YYYY/MM/DD/*.mp3
                                       ├─► data/scanner.db (SQLite, full-text search)
                                       ├─► speech-to-text (faster-whisper, on the graphics card)
                                       └─► Claude API (optional): clean-up, incidents, summaries, questions
```

The server is FastAPI. The pages are plain HTML and JavaScript with no build step, in
`scanner_server/static/`. `scanner_server/main.py` is the reference for the API.

## Known limits

* Developed and run on one Windows PC with one Uniden BCD996XT. Other scanners work through audio alone.
* The map's address lookup was built for counties that number rural roads as a grid ("300 North",
  "900 West 200 South"). Elsewhere it still places named streets, towns and landmarks, and can ask
  OpenStreetMap's search for the rest (`ai.map_online_lookup`).
* One radio per site.

## Credits and licence

MIT licence; see [LICENSE](LICENSE).

* Map tiles and map data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors (ODbL).
* [Leaflet](https://leafletjs.com) (BSD 2-Clause) is included in `scanner_server/static/vendor/`.
* The world map on the admin page is "Equirectangular projection SW" by Daniel R. Strebe, CC BY-SA 3.0, via
  Wikimedia Commons.
* Speech-to-text by [faster-whisper](https://github.com/SYSTRAN/faster-whisper).
