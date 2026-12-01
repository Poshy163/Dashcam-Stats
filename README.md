# Dashcam Analyser

Self-hosted dashcam footage analysis. Point it at a folder of recordings and it will index
them, recover the GPS/speed telemetry, detect vehicles and read licence plates on your
iGPU, group the recordings into journeys, and give you a searchable web UI with maps.

Runs as a single container. Everything is configured in the browser — there are no
dozen-environment-variable deployments here.

---

## Quick start

1. Mount your dashcam share on the Docker host (e.g. `/mnt/Vault/dashcam`).
2. Save this as `docker-compose.yml`:

```yaml
services:
  dashcam:
    image: ghcr.io/poshy163/dashcam-analyser:latest
    restart: unless-stopped
    ports:
      - 8098:8080
    devices:
      - /dev/dri:/dev/dri
    volumes:
      - dashcam-data:/data
      - /mnt/Vault/dashcam:/dashcam:ro
volumes:
  dashcam-data:
```

3. Start it:

```bash
docker compose up -d
```

4. Open `http://SERVER-IP:8098`.

That is the whole setup. The first scan starts automatically; everything else — scan
interval, detection thresholds, retention limits, map tiles — is on the Settings page.

---

## What the mounts mean

| Path | Purpose |
| --- | --- |
| `/dashcam` | Your raw footage. Mounted `:ro` above, which is the recommended default. Drop the `:ro` only to enable [Backup](#backup-pulling-footage-off-the-dashcam) or automatic deletion. |
| `/data` | Database, settings, thumbnails, plate crops and models. **Never** touched by retention. Back this up. |
| `/dev/dri` | The iGPU, used for hardware video decode and AI inference. Optional — without it everything still works on CPU, just slower. |

Core deployment variables are `DASHCAM_DATA_DIR`, `DASHCAM_FOOTAGE_DIR`, `DASHCAM_PORT`,
`DASHCAM_LOG_LEVEL` and `TZ`. The image runs the analysis in a supervised process of its
own inside the same container, so heavy or crashing analysis cannot stall or take down the
web UI; `DASHCAM_ROLE=all` puts everything back in one process. Sign-in remains a UI
setting. The optional dashcam OBD
pipeline needs no external service: verified bundles and their full-resolution sample
history are retained in `/data`. See [OBD server import](docs/obd-server-import.md).

**Set `TZ` before the first scan.** The dashcam writes local wall-clock time into its
filenames and burns it into the picture, with no zone attached, so `TZ` is what decides
*when* each recording happened. It seeds **Settings → General → Timezone** on first boot
and is then done with — change the zone in the UI afterwards, so editing this line later
cannot silently reinterpret a library that has already been analysed. Getting it wrong to
begin with shifts every timestamp by your real offset, which splits journeys in the wrong
places and makes date filters miss.

---

## Hardware acceleration

The container detects what is available at start-up rather than assuming anything, and
degrades gracefully at every level. There is no CUDA dependency anywhere.

* **Decode** — FFmpeg VAAPI on the render node, falling back to software decode.
* **Inference** — OpenVINO on the iGPU, falling back to OpenVINO CPU, then ONNX Runtime.

The default image includes a pinned Intel OpenCL stack for modern GPUs, including
Raptor Lake. Older Intel generations can retain Debian's driver using the documented
`INTEL_COMPUTE_RUNTIME=debian` build option; see the
[Intel runtime build notes](docs/dependency-and-release-process.md#intel-gpu-runtime).

The **Settings → Advanced** page shows exactly what was detected: GPU name and driver,
which decoder is in use, which inference device is active, and the realtime factor the
current job is achieving.

Access to `/dev/dri` needs the container account to be in the group that owns the render
node, and that group ID differs between hosts. The entrypoint reads it at start-up and
joins the right group automatically, so the plain `devices:` mapping above is enough. If
you override `user:` in compose, you take that on yourself and will need `group_add`.

Verify it is working:

```bash
docker compose exec dashcam vainfo
```

---

## What it extracts

**Telemetry.** Many dashcams — including the one this was built against — write no GPS
metadata at all. Instead the date, coordinates and speed are *burned into the video image*
as an overlay. This app reads that overlay with OCR, which is why GPS works at all on such
footage. Coordinates are recovered at the overlay's own 1 Hz update rate.

With automatic processing and telemetry enabled, the server checks stored GPS readings
for signs that damaged digits drew a false route. It rereads suspect recordings and
checks positions copied to the other camera. New footage keeps its place ahead of these
repairs. The check resumes after a restart and includes recordings as they finish the
queue. The logs list each repair by recording ID and outcome.

Because the source is an overlay rather than a sensor feed, be aware of what that means:
coordinates carry the precision the camera prints (typically ~11 m), and **heading and
distance are derived** from consecutive fixes rather than measured. If your camera does not
report G-force or event markers, the app does not invent them.

If your dashcam *does* embed proper GPS metadata, that path is not implemented yet — see
[ARCHITECTURE.md](ARCHITECTURE.md) for where it would slot in.

**Detections.** Cars, trucks, buses, motorcycles, bicycles and pedestrians, tracked across
frames so that twenty seconds of following the same car is stored as *one* encounter rather
than hundreds of unrelated rows.

**Licence plates.** Detected on tracked vehicles, read with OCR, and voted across several
frames of the same vehicle. Australian plate formats are normalised, and the **raw OCR
output is always kept alongside the normalised value**. Confidence is shown everywhere a
plate appears — the UI never presents an uncertain read as fact:

```
ABC123
OCR confidence: 94%
```

---

## The UI

| Page | What it is for |
| --- | --- |
| **Dashboard** | Totals, disk usage, processing throughput and recent activity |
| **Recordings** | Filterable grid with thumbnails, camera, GPS availability and detection counts |
| **Viewer** | Video player with telemetry, a detection timeline, and click-to-seek |
| **Journeys** | Grouped drives with route, distance, speeds and detection counts |
| **Heatmap** | Every road ever driven, on OpenStreetMap: heat for how often, traced lines for which |
| **Plates** | Searchable plate database — full or partial (`ABC` matches `ABC123`) |
| **Vehicles** | Vehicle sightings independent of plates |
| **Queue** | What is processing now, what is queued, what failed, with retry. **Settings → Scanner → Reprocess all footage** starts again from scratch: the queue is emptied, anything in flight is stopped, every missing thumbnail is generated first, and the full analysis then runs oldest footage to newest |
| **Backup** | Copying recordings off the dashcam itself — progress, backlog and history |
| **Logs** | Application and per-job logs |
| **Settings** | Everything above, editable without a restart |

---

## Backup: pulling footage off the dashcam

Optional, and off until you turn it on in **Settings → Backup / Ingest**.

Dashcam head units are usually Android boxes with no battery, which means they are only
powered — and only on WiFi — while the engine is running. That is a window of a minute or
two on the driveway, and it has to be enough to move a day's recordings. The app watches
for the unit and pulls; nothing is installed on the unit and nothing is scheduled there,
so there is no state in the car to get lost when the engine stops.

Getting the data out fast enough is the whole problem, and it is a transport problem.
Measured against a live unit (Unisoc UIS7861, Android 15, not rooted):

| Path | Rate |
| --- | --- |
| WiFi link (Wi-Fi 5, 80 MHz, −54 dBm) | ~50 MB/s capable |
| TF card sequential read, both lenses recording | 60 MB/s |
| `adb pull`, four parallel streams | 4 MB/s |
| `adb exec-out`, single / `-P8` | 8.3 / 10.0 MB/s |
| **`tar` over a plain TCP socket** | **34.3 MB/s** |

Everything routed through `adbd` funnels into one daemon and caps around 10 MB/s no matter
how many streams it is given. So ADB is used only as a control channel — connect, list the
card, start a listener — and the recordings travel over their own socket. At 34 MB/s a
two-minute window moves about 4 GB, against 1.2 GB through `adbd`.

What that means in practice:

- **Nothing is installed on the head unit.** It already has toybox `tar`, `nc`, `setsid`
  and `timeout`; the tar stream is unpacked in Python on this side.
- **Interrupted transfers are normal.** Files land in `<footage>/.ingest_staging` and only
  a byte-complete file is moved into the footage directory, so the scanner never sees a
  partial. Whatever did not arrive is fetched next time.
- **The delta is size-based.** A file cut short when the car pulled away has the wrong
  size and is simply re-fetched — nothing has to remember that it was partial.
- **The recording being written right now is skipped**, because copying an open segment
  produces a truncated file that looks complete.
- **Nothing is deleted from the card** unless you explicitly enable it, and then only
  after a verified copy has been committed.
- **Older duplicates receive a full content check before cleanup.** Matching filename
  and size only identifies a candidate. A bounded pass verifies complete SHA-256 hashes
  and retains an independent durable server copy through deletion; uncertain or changed
  files stay protected. See [verified duplicate cleanup](docs/verified-duplicate-cleanup.md)
  for limits and recovery evidence. This server update needs no companion APK change.
- **The unit's other radios can get out of the way.** Turn on **Turn off Bluetooth and
  the hotspot while copying** and they are switched off while recordings are moving —
  they share the unit's single-stream WiFi chip, and the transfer already runs at that
  radio's measured ceiling. It waits until the unit has been on the network for ten
  seconds, so a car that is only turning around on the driveway keeps its phone
  connection, and it puts back what it turned off when the run ends. If the engine stops
  mid-transfer — the ordinary way a window ends — a watchdog left running on the unit
  restores Bluetooth on its deadline, and anything still unverified is reconciled the
  moment the car is next seen. Off by default.
  - **An originally-on hotspot is stopped only with a protected recovery path.** The app
    uses Android's unrooted tethering binder and verifies that the serving AP actually
    disappears. Generic units require the exact configuration to be recoverable first.
    On the approved production Zlink build, the separate **Let Bluetooth re-arm the Zlink
    hotspot after copying** option can use the observed Bluetooth-to-AP return behavior
    instead: Bluetooth comes back first, and recovery remains pending until the same AP
    interface stays continuously visible through the final stability window. This experimental
    credential-free path is off by default and gated by the exact system path, version
    code and APK SHA-256.
  - **Let the app restart the dashcam's ADB as root** closes that gap on a unit that
    allows it. `adb root` is run once per transfer, before any copying starts, and only
    works on a debuggable build (`ro.debuggable=1`) — most units are production builds,
    and those are asked once, answered no, and never asked again. Check yours with
    `adb -s <unit> shell getprop ro.debuggable`: `1` means this will work. Two things to
    know before switching it on: the unit's ADB stays root until the engine stops (it
    reverts by itself at the next start), and the restart briefly drops the control
    channel — if it does not come back, that one window is lost and the next engine start
    fixes it. Off by default, and it does nothing unless the radio quieting above is on.
- **The unit goes to sleep once the backup is done.** Its sleep countdown is fixed when
  the ignition goes off (20 minutes here), so after a five-minute backup it used to stay
  awake, and hot, for the rest. **Put the unit to sleep once the backup is done** sends it
  to sleep through the unit's own countdown-end path as soon as this visit's backups have
  copied everything, the ignition reads off on both the vendor flag and the hardware line,
  and Bluetooth and the hotspot are back on. It never acts sooner than two and a half
  minutes after the ignition goes off, so the drive's last minute is collected first. Both radios must be on first because the unit
  restores whatever they were at that moment on the next start. If it does not go to sleep,
  the flag is put back and its own countdown carries on. On by default.
  - **Repair the unit's sleep settings** checks two vendor settings whenever the unit is
    home. A restart with the ignition off switched both off on one unit, and every key-off
    then showed a 3-second shutdown countdown instead of the 20-minute sleep one. Either one
    found off is switched back on, and nothing else is changed. On by default.
  - **A drained card ends the visit once the key is off.** With the ignition off the
    recorder writes nothing new. So once a backup that began after the key went off has
    left nothing on the card, there is no second pass and no 30-second re-check of the
    empty card. The sleep step can then act a minute sooner, including after the unit is
    woken with the key off. A segment still being closed, files left behind, or the key
    turning back on all keep the visit open as before.
- **Journeys are regrouped from the first one that changed.** New footage, and clips that
  finish processing out of order, used to regroup the whole library (6–8 minutes on
  25,000 recordings, back to back while the queue was busy). Each scan now regroups only
  from the earliest journey whose grouping is wrong, plus one journey before it. Hiding or
  restoring damaged files still regroups everything.
- **A frozen camera GPS stamp is flagged.** Every journey's map, distance and speeds come
  from the GPS line the camera burns into each frame. If that line freezes (it read
  "0 km/h" for two days in November 2026), drives measure 0 km and the Journeys list hides
  them as parked. Each OBD drive is now checked against the engine's own speed. A drive the
  engine logged as moving whose stamp almost never showed a speed is marked frozen: on its
  OBD drive page, in a banner on Journeys, and as a warning in the log.
- **The transfer can insist on the fast band.** The unit's single-stream WiFi moves
  ~32 MB/s on 5 GHz and ~5 MB/s on 2.4 GHz, and once it has joined 2.4 it stays there —
  Android does not roam off a link that still works. **WiFi band for transfers** set to
  *Require 5 GHz* holds the transfer while the unit is on 2.4 GHz and re-checks every
  half minute for as long as the car is on the driveway; *Prefer 5 GHz* just says so in
  the log and copies anyway. The Backup page shows when a transfer is being held and
  why. Reading the band is one `cmd wifi status` on the control channel — unlike
  stopping the hotspot, Android answers that one without root.
  - **Nothing here moves the unit between bands, on purpose.** The only way to do that
    without root is to switch the unit's WiFi off and on so Android re-picks — but
    `set-wifi-enabled disabled` persists `WIFI_ON=0` immediately and cuts the very link
    its own command is travelling over, and this unit has no battery. An engine stopping
    in that window leaves it powered down with WiFi disabled, booting deaf at every
    subsequent start, recoverable only by hand in the car. It was built, measured against
    that risk, and removed.
  - **The fix is on the router: give it a 5 GHz-only SSID and point the head unit at
    it.** There is then no 2.4 GHz band to lock onto, the gate never fires, and it costs
    nothing. When holding, the Backup page also tells you whether 5 GHz is even in range
    from where you park — which is the difference between "move the access point" and
    "split the SSID".
- **The car can show its own progress.** Turn on **Show the backup page on the dashcam
  screen** and the head unit opens this app's Backup page when a transfer starts. There is
  no address to configure: whatever you open the dashboard on is what the car is sent to,
  which is by definition an address that works on this network — a bridged container cannot
  discover its own published address any other way. It is kept across restarts, because the
  car arrives on the driveway far more often than anybody opens the dashboard. Nothing is
  installed on the unit for this either; Android's own `am start` does it. Off by default,
  and worth knowing that a transfer can begin while you are still manoeuvring, so it can
  take the screen over mid-park.
  - **Test car screen** on the Backup page fires it by hand, while the engine is running,
    and tells you what happened — no address learned, no unit on the network, no browser on
    the unit. Worth having because the real thing only fires when there is something to
    copy, so otherwise confirming it works means catching a sixty-second window by luck.
  - If you have **Require sign-in** on, set an **API key** in Settings → Access as well.
    The car has nobody to fill in a login form, so the key rides along in the address it is
    opened on and is swapped for a cookie the moment it arrives — it does not stay in the
    head unit's browser history. Without a key the car just gets the login page. The key is
    the password's equal, so anyone holding it can read your footage; blank it to revoke.
- **Copy order is a setting.** Oldest first by default, which keeps the library
  contiguous. If the backlog is permanently larger than one window, switch to newest
  first — otherwise every window goes on the oldest recordings and today's drive is never
  reached.

Transferred files land in the same directory the scanner already watches, so they are
analysed like anything else with no further configuration.

The backup subsystem can send generic lifecycle webhooks and publish status to an MQTT
broker. Both are optional settings under **Backup / Ingest**. MQTT uses ordinary
state topics; it does not publish platform-specific discovery configuration.

### OBD-II drive bundles

The optional Android companion can publish an atomic OBD bundle beside its redacted
`status.json`. The arrival backup validates and stores five-second driving-critical samples
(RPM, speed and load), with the remaining engine values rotated at a lower cadence, in the
analytics database before deleting the dashcam copy. The Backup page shows logger
ownership/state, pending copies, validation failures and retained history. Setup,
recovery and API controls are
in [docs/obd-server-import.md](docs/obd-server-import.md); the companion and ownership
cutover are in [docs/obd-dashcam-logger.md](docs/obd-dashcam-logger.md).

**First run:** the head unit authorises an ADB *key*, so the first connection puts an
"Allow USB debugging?" prompt on the dashcam's own screen. Accept it with "always allow"
while the car is running. The key is kept on the `/data` volume, so rebuilding the image
does not ask again. Until it is accepted the Backup page says "Not authorised".

To check the connection from the host without moving anything:

```bash
docker exec dashcam-analyser python /app/backend/scripts/ingest_smoke.py \
    --address 192.168.1.122:5555
```

---

## Storage retention

The footage directory grows forever, so retention keeps it under a configurable limit
(**default 150 GB**, set in the UI — never in `docker-compose.yml`).

**By default nothing is deleted.** With the share mounted `:ro` as recommended, retention
runs in report-only mode: it calculates what it *would* remove and shows you the plan.
Turning on actual deletion requires both an explicit setting and a writable mount.

Retention is evaluated immediately when the service starts and then at the configured
interval, so restarting after enabling deletion clears eligible old footage without a
six-hour wait. Static, fully analysed clips where the car never moved and no object or
plate was detected are discarded automatically when that dedicated setting is enabled;
their files are deleted and their tombstones are hidden from recordings, maps, journeys
and statistics. Incomplete analysis, protected/event footage, moving clips and clips with
any detection are never handled by this rule.

Deletion refuses to run unless every safety check passes:

* the footage directory exists and is a real mount point, not an empty stand-in;
* it contains at least a minimum number of recognised files;
* what is on disk is consistent with what the database has indexed;
* every candidate path still resolves inside the footage root after symlink resolution;
* the plan does not exceed the maximum fraction of the library allowed in one run.

**An unmounted, empty, or unexpected `/dashcam` is treated as a fault, never as permission
to delete.** `/data` is never a deletion target. This behaviour has dedicated tests.

---

## API

A REST API backs the whole UI, documented at `/api/docs` (OpenAPI at `/api/openapi.json`),
so other tools can query it.

```
GET  /health                      liveness + component health, used by the Docker healthcheck
GET  /api/status                  totals, processing state, hardware
GET  /api/recordings              filter by date, camera, journey, state, GPS, detections
GET  /api/recordings/{id}         details, telemetry and detections
GET  /api/journeys                journeys with route geometry
GET  /api/map/heatmap             grid-aggregated GPS fixes, weighted by time spent
GET  /api/map/coverage            per-journey bounds and distance
GET  /api/map/routes              every drive as polylines, split at signal gaps
GET  /api/recordings/{id}/osd-debug     what the overlay reader saw at one frame
GET  /api/recordings/{id}/osd-debug.png frame + cropped strip + thresholded mask
GET  /api/plates?q=ABC            full or partial plate search
GET  /api/plates/{id}/observations every sighting, with location and confidence
GET  /api/vehicles                vehicle sightings
GET  /api/jobs                    queue state; pause, resume, retry, cancel
GET  /api/ingest/status           live backup progress
POST /api/ingest/run              pull from the head unit now
POST /api/ingest/cancel           stop the running transfer
GET  /api/ingest/history          past transfers
GET  /api/obd/status              logger and verified-copy health
GET  /api/obd/bundles             durable OBD bundle rows (optional state filter)
POST /api/obd/bundles/{id}/validate revalidate the retained copy; quarantine on failure
GET  /api/settings                the settings catalogue and current values
POST /api/scan                    scan now
POST /api/retention/plan          evaluate retention (report-only unless enabled)
GET  /api/auth/state              whether sign-in is on, and whether you have done it
POST /api/auth/login              exchange a username and password for a session
```

Settings > Advanced can download a consistent SQLite backup while analysis is running.
Restore uploads stream to disk and are checked for integrity and compatibility with a
supported database migration before staging. The default upload limit is 16 GiB; set
`DASHCAM_RESTORE_MAX_BYTES` in bytes to change it. Leave enough space in `/data` for the
uploaded database and a backup of the current database, plus at least 64 MiB headroom.
Older supported backups migrate when restored; backups from an unknown/newer schema are
rejected. Restart the container to apply a validated restore. The current database remains
in place until replacement and is retained in `/data/backups` as a pre-restore copy.
If multiple valid uploads finish, the last one published becomes the pending restore.
That file now carries the sign-in account's password hash, so treat it accordingly.

---

## Sign-in

Off by default, because the deployment this was built for is a trusted LAN and asking for
a password there earns nothing. Turn it on when the app can be reached from anywhere else.

**Settings → Access** → set a username and password → tick **Require sign-in** → Save.
Nothing restarts and no file is edited. From then on the app shows a login page, with a
**Stay signed in** option that lasts thirty days by default; without it a session ends
after twelve hours or when the browser closes, whichever comes first.

A few things that are deliberate rather than incidental:

* **The switch cannot be turned on without an account.** A deployment that demands a
  password nobody holds is one nobody can open, so that combination is refused where the
  setting is written rather than merely discouraged in the UI. Deleting the account
  switches sign-in off in the same operation, for the same reason.
* **The first account can only be claimed from your own network.** Between a public
  hostname going live and a password existing, the app is open — including to whoever
  would like to set the password themselves. Changing an existing account works from
  anywhere, with the current password.
* **API clients keep working.** Scripts and `curl` cannot hold a
  cookie, so the same username and password are accepted as HTTP Basic on `/api/*`.
* **`/health` stays open.** The Docker healthcheck calls it with no credentials, and a 401
  there would restart the container forever. While sign-in is on it returns a bare status
  with the version, worker counts and diagnostics stripped out.
* **Everything else is closed**, including `/media` (thumbnails and plate crops),
  `/stream` (the footage) and the API documentation.

Passwords are hashed with scrypt from the standard library — memory-hard, no new
dependency — and only the SHA-256 of a session token is stored, so neither the database nor
a backup of it hands over anything reusable.

### Forgotten it

```bash
docker compose exec dashcam entrypoint.sh recover-login status
docker compose exec dashcam entrypoint.sh recover-login set-password
docker compose exec dashcam entrypoint.sh recover-login disable
```

`set-password` works against the running container immediately. `disable` deletes the
account and switches sign-in off together, and reopens a running container within about
thirty seconds — no restart, no editing the database by hand.

### Putting it on the internet

Turn sign-in on **before** the hostname is live, not after.
[examples/cloudflare-tunnel/](examples/cloudflare-tunnel/) has the full setup —
no ports forwarded, plus the two Cloudflare rules that matter: bypass the cache for the
hostname, and rate-limit `POST /api/auth/login`. The cache one is not optional. A CDN keys
on the URL and not on your cookie, and thumbnails live at sequential paths, so a cached
response is a footage still that anyone can enumerate without the request ever reaching
the container.

---

## Development

```bash
# Backend
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python -m app.main

# Frontend (proxies the API to the backend)
cd frontend
npm install
npm run dev
```

Tests generate their own synthetic fixture clips — the format is reproduced faithfully, but
no real footage is committed, since that would publish someone's location history and other
people's plates:

```bash
python backend/scripts/make_fixtures.py --out tests/fixtures   # needs ffmpeg
PYTHONPATH=backend pytest tests -v
```

If your dashcam's overlay uses a different font, relearn the glyph templates from your own
footage:

```bash
python backend/scripts/learn_osd_templates.py --footage /dashcam
```

[ARCHITECTURE.md](ARCHITECTURE.md) documents what the real footage turned out to contain
and why the system is built the way it is. Read it before making structural changes.

---

## Licence

MIT.
