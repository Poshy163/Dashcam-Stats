# Database and runtime migration plan (30 November 2026)

The question: should the app and its database move to something more flexible, faster and
more scalable, for example a Rust rewrite?

The short answer is to move the database and split the process, and to leave the language
alone. The measurements below show where the time goes. Python is not the bottleneck for
analysis, and most of the API is already fast. The two real limits are SQLite's single writer
and one Python process doing everything. Both can be fixed without throwing away 70k lines of
working code and the 68k lines of regression tests that pin down the bugs this project has
already found. Rust still has a place in the plan, in the one spot where an off-the-shelf Rust
component does better than anything we would write ourselves: serving the map.

---

## 1. Recommendation

1. **Don't rewrite the backend in Rust.** Over 96 % of processing time is spent in ffmpeg and
   OpenVINO, which are native code already. A rewrite would cost months and gain at most a
   few percent on analysis.
2. **Fix the few slow queries first,** on the current stack. `/api/vehicles` takes 11.6 s
   cold. That comes from how the query is written, not from SQLite, and no other engine
   would make it fast as written.
3. **Split the single process into three roles** (web API, analysis workers, head-unit
   ingest), all from the same image. Then a page load no longer queues behind plate reading
   for the Python GIL, and an iGPU abort can no longer take the UI down with it.
4. **Move from SQLite to PostgreSQL with PostGIS.** This removes the single-writer lock that
   21 call sites work around, gives the map real spatial indexes in place of ~1,400 lines of
   hand-built caching, and leaves room for growth, backups and outside tools such as Grafana
   or a Home Assistant SQL sensor.
5. **Serve the map as vector tiles from Martin,** a Rust tile server, with MapLibre in the
   browser. This is the Rust part of the plan. Tile payload then depends on the area on
   screen, not on how many drives have ever been recorded.
6. **Add more Rust only where measurements call for it,** as a PyO3 extension or a small
   axum read service. Today nothing qualifies.

---

## 2. What the live system looks like

Measured on 30 November 2026 with read-only GETs against `http://192.168.1.16:8199`
(revision `6841fba`), signed in, with the queue idle.

### 2.1 Size

| | Live |
| --- | --- |
| `recordings` rows | 29,390 (24,655 visible; 24,728 files on the share) |
| `telemetry_points` | 1,797,451 |
| `tracked_objects` | 1,209,368 |
| `plates` | 6,723 |
| `journeys` | 737 rows (485 visible) |
| `log_entries` | 88,272 |
| `dashcam.db` | **3.24 GB**, migration 0035 |
| Footage | 1.47 TB, 434 hours |

Growth: `telemetry_points` held 766,554 rows on 28 September
([telemetry-health-repair-2026-09-28.md](telemetry-health-repair-2026-09-28.md)) and 1.80 M
on 30 November. That is about 16k rows a day, or roughly 6 M a year at the current amount of
driving. A few million rows is small for any database engine, so the size alone does not
force a move.

### 2.2 API latency

Each endpoint was fetched three times in a row. The first figure is cold.

| Endpoint | Bytes | Runs (ms) |
| --- | ---: | --- |
| `/api/vehicles` | 20,680 | **11,580** / 1,081 / 972 |
| `/api/map/heatmap` | 79,733 | **4,168** / 9 / 5 |
| `/api/system/database` | 247 | 631 / 40 / 44 |
| `/api/unit-logs/temperature` | 86,950 | 235 / 174 / 49 |
| `/api/plates` | 25,315 | 216 / 168 / 125 |
| `/api/plates/quality` | 714 | 184 / 149 / 154 |
| `/api/obd/drives` | 130,065 | 114 / 79 / 58 |
| `/api/telemetry/quality` | 71,079 | 103 / 87 / 108 |
| `/api/status` | 2,686 | 95 / 100 / 111 |
| `/api/jobs?page_size=50` | 24,851 | 49 / 50 / 69 |
| `/api/journeys/6765` | 35,463 | 52 / 44 / 29 |
| `/api/search?q=S9` | 7,526 | 46 / 38 / 53 |
| `/api/journeys` | 33,342 | 43 / 26 / 22 |
| `/api/recordings` | 65,913 | 23 / 25 / 17 |
| `/api/map/coverage` | 77,086 | 30 / 23 / 17 |
| `/api/map/routes` | 338,233 | 9 / 7 / 10 |
| `/api/settings`, `/api/logs`, `/api/unit-logs`, `/api/ingest/*`, `/api/system/gpu` | | under 20 |

Almost everything answers in 5–110 ms once warm. The outliers:

* **`/api/vehicles`** runs an exact `COUNT(*)` over 1.2 M tracked objects joined to
  `recordings`, then `ORDER BY first_seen_at DESC NULLS LAST` with offset paging, on every
  page ([content.py:1459](../backend/app/api/routes/content.py)). PostgreSQL's `COUNT(*)` is
  no cheaper. This is a query-design fix.
* **`/api/map/heatmap`** took 4 s on the first request above, but that was the "dwell"
  view (`min_speed_kmh=0`), which nothing pre-warms. The Map page asks for
  `precision=3&min_speed_kmh=5`, which the `map-snapshots` job keeps warm; it answered in
  7–13 ms on live. Not a problem.
* **`/api/plates`** and **`/api/plates/quality`** sit at 125–200 ms. §2.3 suggests most of
  that is Python building ORM objects and response models.

### 2.3 Concurrency

Twenty requests were fired at once from the browser. The browser itself caps this at 6
connections per host.

| Endpoint | One request | 20 in parallel (wall) | 20 run one after another |
| --- | ---: | ---: | ---: |
| `/api/status` | 114 ms | 593 ms | ~2,280 ms |
| `/api/journeys` | 15 ms | 271 ms | ~300 ms |
| `/api/plates` | 136 ms | **2,142 ms** | ~2,140 ms |

`/api/status` spends most of its time inside SQLite, which releases the GIL, so parallel
calls overlap about four-fold. `/api/plates` and `/api/journeys` **run strictly one at a
time**, which points to their time going into Python (ORM objects and Pydantic responses)
under the GIL in one process. That same process also runs four analysis workers, the ingest
and radio heartbeats, and ten scheduler jobs (four of them every 30 s, and the map-snapshot
job every few seconds). Commits `fabe1ca` and `cd92720` each removed a stall of
this kind. The single shared process means that kind of stall will keep coming back.

The same test run in-process inside the production image (SQLite 3.40.1, Python 3.12) on a
copy of the live database, with no workers running, makes this sharper. Even SQL-heavy
requests do not overlap:

* Six concurrent `/api/plates` take about as long as six run one after another (370–590 ms
  against 445 ms), whether or not the file is memory-mapped.
* The **first** burst after a quiet spell is three times worse (1.4 s), because every
  pooled connection opened for it starts with its own empty 64 MiB page cache.
* Twenty concurrent requests overflow the 8-connection pool, and the overflow connections
  are closed after use, so they are cold every time: 20 `/api/plates` took 6.6 s against
  1.6 s serial.

So one process can only serve one request's worth of work at a time, whatever the
request does. That is Phase 2's job, not an index's.

### 2.4 Where analysis time goes

Per-stage timings for the last 144 recordings processed (from `processing stage complete`
log entries):

| Stage | Total | Share | Where the time is spent |
| --- | ---: | ---: | --- |
| Detection | 13,070 s | 77 % | OpenVINO on the iGPU, with software decode |
| Plates | 2,606 s | 15 % | OpenVINO/ONNX on the CPU |
| Telemetry | 765 s | 4.5 % | ffmpeg 1 fps decode plus glyph matching |
| Metadata | 420 s | 2.5 % | ffprobe and thumbnail |
| Summarise | 73 s | 0.4 % | Python and SQL |

Each worker runs at a median 0.8× realtime (p10 0.24×, p90 1.28×), with four workers.
Decoding runs in software because the iGPU is busy with detection
(`policy.decode_reason` in `/api/status`).

Python's own code accounts for at most the ~5 % in telemetry and summarise, and ffmpeg takes
most of the telemetry share. If analysis speed matters, the levers are the detector (model
size, sampled frame rate, batching) and how decode and inference share the iGPU. The
language makes no difference to either.

---

## 3. Where the real limits are

1. **One process, one GIL, for everything** (§2.3). API latency depends on what the workers,
   ingest and scheduler happen to be doing at that moment, and one native crash (the iGPU
   `CL_OUT_OF_RESOURCES` abort) takes the UI down with it.
2. **SQLite's single writer.** Four workers, the ingest and the periodic scheduler jobs all
   write to one file. [ARCHITECTURE.md §5.1](../ARCHITECTURE.md) records four separate ways this
   produced `database is locked`. Today 21 call sites wrap writes in
   `write_with_retry` / `commit_with_retry`, and the lock comes up 27 times across code and
   docs. It works because of that discipline, and every new writer has to learn it again.
3. **Spatial work built by hand.** The heat map relies on an expression index on
   `round(lat, 3)`, an `INDEXED BY` hint, a dirty-cell table with incremental totals, route
   geometry and journey snapshots on disk, and a scheduler job that rewarms them every few
   seconds. That is four migrations (0028, 0029, 0031, 0033) and about 1,400 lines in
   `app/api`, all because SQLite has no spatial index and no maintained aggregates.
4. **Growth versus whole-file backups.** The database is 3.24 GB after about four months.
   Backup copies the whole file, and restore is capped at 16 GiB (`restore_max_bytes`). At
   the current rate, with the wide covering indexes on `telemetry_points`, the cap arrives
   in one to two years.
5. **Query design.** `/api/vehicles` (§2.2) would be just as slow on any engine.

What is **not** a limit: the raw speed of most endpoints, how efficiently analysis uses the
CPU, and data volume.

---

## 4. Options considered

### Runtime

| Option | What it gains | What it costs | Verdict |
| --- | --- | --- | --- |
| **Full Rust rewrite** (axum + sqlx + tokio; `ort` / `openvino` crates; ffmpeg as a subprocess) | No GIL, low memory, one static binary | Re-implement ~70k lines and port ~68k lines of tests. Re-implement the pre- and post-processing the upstream model packages supply (letterboxing, NMS, CTC decoding), which ARCHITECTURE.md §5 records as a source of silent bugs. Freeze the ingest, CarPlay and OBD work (27.5k lines, changing weekly) for months. Analysis gains at most ~5 %. | **No** |
| **Rust read service for hot GETs** (strangler pattern) | Hot reads served in parallel; Rust adopted one piece at a time | Two implementations of the same queries and visibility rules (`visible_revision`, quality filters) that must agree; another service to run | Only if Phases 1–4 leave a CPU-bound endpoint |
| **Rust extension modules** (PyO3/maturin) | Targeted speed for hot Python loops | A Rust toolchain in the image build. Only pays off where a Python loop dominates, and none does today | Hold until profiled |
| **Martin** (Rust vector tile server) | Map cost set by the viewport, not by history; no custom server code | Needs PostGIS; the map page moves to MapLibre | **Yes** (Phase 4) |
| **Split Python into roles** plus multi-worker uvicorn | Ends GIL queueing for the API; isolates crashes | Move in-memory status that API routes read (ingest, OBD transfer, movement, worker pool, scheduler) into the database or behind notifications | **Yes** (Phase 2) |

### Database

| Option | What it gains | What it costs | Verdict |
| --- | --- | --- | --- |
| **Keep SQLite, fix queries** | Cheapest | Single writer, hand-built map machinery and file-copy backups all stay | Do the query fixes anyway (Phase 1) |
| **PostgreSQL 17 + PostGIS** | MVCC concurrent writers; `FOR UPDATE SKIP LOCKED` queue; GiST spatial indexes; `ST_AsMVT`; JSONB with GIN indexes for the 24 JSON columns; `pg_dump` and WAL backups; Grafana and other tools can query it directly; `LISTEN/NOTIFY` in place of polling | A second container. Porting ~100 SQLite-specific sites. Test infrastructure. Major-version upgrades. | **Yes** (Phase 3) |
| + TimescaleDB | Hypertable compression for telemetry; continuous aggregates in place of the hand-built heat cells | One more extension; some features are under the Timescale License | Optional; not needed at 6 M rows a year |
| DuckDB | Very fast columnar analytics | One read-write process at a time; not a transactional app database; a second store to keep in sync | No (perhaps later, for offline analysis exports) |
| Turso / libSQL (SQLite-compatible; the Rust rewrite adds concurrent writes) | Keeps the single-file model | Young; concurrent writes not yet proven on a live system | Revisit in 2027 |
| SurrealDB or other Rust multi-model databases | Written in Rust | Weaker geospatial aggregation than PostGIS, thinner ops tooling, little SQLAlchemy support | No |

---

## 5. Target architecture

```
                 browser (React, MapLibre GL for the map)
                      │                         │
           /api, SPA, media, stream      /tiles/{layer}/{z}/{x}/{y}
                      │                         │
        ┌─────────────▼─────────────┐   ┌───────▼────────┐
        │ web                       │   │ martin (Rust)  │
        │ FastAPI, uvicorn × N      │   │ MVT tiles,     │
        │ footage :ro               │   │ read-only role │
        └─────────────┬─────────────┘   └───────┬────────┘
                      │                         │
        ┌─────────────▼─────────────────────────▼────────┐
        │ postgres 17 + postgis      (volume: pgdata)    │
        └─────────────▲─────────────────────────▲────────┘
                      │   LISTEN / NOTIFY       │
        ┌─────────────┴─────────────┐   ┌───────┴────────────────┐
        │ worker                    │   │ ingest                 │
        │ pipeline + scheduler      │   │ adb, radios, OBD,      │
        │ /dev/dri, footage :ro     │   │ head unit; footage :rw │
        └───────────────────────────┘   └────────────────────────┘

        web, worker and ingest: one image, three commands
```

* **One image, three commands** (`serve`, `work`, `ingest`), so the release pipeline, GHCR
  tags and the Dockge Update flow stay the same. A fourth role, `all`, keeps today's
  single-process behaviour for development and tests.
* Only `worker` gets `/dev/dri`. Only `ingest` gets write access to the footage share, and
  only because the head-unit backup writes there.
* Cross-process signals go through Postgres `LISTEN/NOTIFY`: job progress and map revision
  changes from worker to web, and reprocess, reset, start-backup and GPU-retry commands from
  web to worker or ingest. That replaces today's in-memory calls.

---

## 6. Phased plan

Each phase ships on its own and can be rolled back on its own. The sizes are focused working
time. Elapsed time depends on how much runs alongside the CarPlay and OBD work. Because Codex
edits this checkout too, run each phase on its own branch or worktree.

### Phase 0: instrument and baseline (1–2 days) — done 30 Nov, results in §10

* Add a latency histogram per route and a `Server-Timing` header (database time against
  total), an event-loop lag gauge, and a counter of lock retries. Expose them at
  `/api/system/metrics`.
* Commit the measurement used in §2 as `tools/api_bench.py`: cold, warm and 20-parallel runs
  over the GET list in §2.2, writing a table. Run it before and after every phase.
* **Exit:** a baseline table appended to this document, including one run taken while the
  queue is busy (the §2 numbers were taken idle).

### Phase 1: fix query design on today's stack (about 1 week) — done 30 Nov, results in §10

Measuring first shrank this phase. `/api/vehicles` was the only endpoint over the target;
the plates, journeys and OBD lists were already well inside it, and the default heat map
was already warm. The bullets below are the original plan; §10 says what was done.

* `/api/vehicles`: keyset pagination on `(first_seen_at, id)`; a partial index on
  `(class_label, first_seen_at DESC, id DESC) WHERE crop_path IS NOT NULL`; take the total
  from a count maintained in the summarise stage instead of `COUNT(*)` over the join.
* `/api/plates`, `/api/plates/quality`, `/api/journeys`, `/api/obd/drives`: select only the
  columns each response uses rather than whole ORM entities, and use `ORJSONResponse`.
* Warm the default heat map at startup, so nobody pays the 4 s first request.
* These fixes carry straight over to Postgres. Doing them first also means the engine move
  is neither blamed nor credited for query fixes.
* **Exit:** no GET in §2.2 over 300 ms warm or 1 s cold.

### Phase 2: split the process (1–2 weeks) — 2a done 1 Dec, results in §11

Done in two steps. **2a** moves analysis (pool, scheduler, models, iGPU) into a worker
process the web process supervises, inside the same container; ingest stays in the web
process. **2b** moves ingest out as well, which is what then allows several uvicorn
workers. Several web processes each running the head-unit poller would drive the unit
from two places at once, so 2b has to come first.

The original bullets follow. §11 records where 2a departed from them, chiefly files in
`/data/run` instead of tables.

* Add `DASHCAM_ROLE=all|web|worker|ingest`, defaulting to `all`.
* Move the state that API routes currently read from memory into tables, written by the
  process that owns it. The affected route modules are `ingest.py`,
  `ingest_carplay_trace.py`, `ingest_maintenance.py`, `ingest_movement.py`, `obd_import.py`
  and `system.py`, which read ingest status, OBD transfer status, movement status, the
  worker pool and the scheduler.
* Commands from the UI to workers or ingest (reprocess, `reset_and_rebuild`, start or stop a
  backup, GPU retry) go through a `commands` table. On SQLite the owner polls it. On
  Postgres it is woken by `NOTIFY`.
* Settings changes have to reach every process. Stamp a settings revision and have each
  process reload when it moves, instead of relying on the in-process `settings_service`
  cache.
* Run `web` with several uvicorn workers.
* This works on SQLite, because WAL coordinates readers and the writer across processes.
  The set of writers is the same as today; only the process boundaries move.
* **Exit:** 20 parallel `/api/plates` finish in roughly today's 2.1 s divided by the number
  of web workers. Killing `worker` mid-job leaves the UI responsive, and the job is
  reclaimed.

### Phase 3: PostgreSQL + PostGIS (2–4 weeks) — support built 1 Dec, not cut over; see §12

1. **Compose:** add a `postgres` service (`postgis/postgis:17-3.5`, with the major version
   pinned) on a named volume, with a health check and `DASHCAM_DATABASE_URL`. The driver is
   `asyncpg` through SQLAlchemy.
2. **Port the SQLite-specific code** (inventory in Appendix B). Most of it becomes
   dialect-neutral SQLAlchemy (`insert().on_conflict_do_update`, `postgresql_where`,
   `extract('epoch', …)`, `->>`). The per-connection PRAGMAs and the `UtcDateTime` shim give
   way to `timestamptz`.
3. **Schema:** a new Alembic chain for Postgres whose baseline is generated from the models
   at 0035. The SQLite chain freezes at 0035. Add a generated
   `geom geography(Point, 4326)` column with a GiST index to `telemetry_points`, BRIN on
   `captured_at`, and JSONB for the JSON columns.
4. **Queue:** claim jobs with `FOR UPDATE SKIP LOCKED`. Enforce "one recording, one worker"
   with a partial unique index on `processing_jobs (recording_id) WHERE state = 'running'`.
   Under MVCC, concurrent writers are real, and SQLite's lock was what made some races
   impossible before. Every guarantee that rested on that lock needs a constraint.
5. **Copy tool:** `python -m app.db.copy_sqlite_to_pg <snapshot.db>` copies table by table
   in foreign-key order using `COPY`, resets sequences, then compares row counts and a
   per-table checksum over the ids and key columns on both sides. Always read from a backup
   snapshot (Settings → Advanced download, or `sqlite3 .backup`), never from the live file.
6. **Tests:** run the suite against Postgres, either in a CI service container or with
   testcontainers. 52 test files reference SQLite directly, and the ones that exercise
   SQLite locking get rewritten around the new constraints.
7. **Rehearsal:** restore the copy into a scratch stack on another port (for example 8198)
   with the footage mounted read-only and the workers paused. Diff the JSON of every GET in
   §2.2 against live.
8. **Cutover:** pause the queue, take a final SQLite backup, copy it (3.2 GB takes minutes),
   start the new stack, check the counts and run the bench. To roll back, start the old
   container on the untouched `dashcam.db`. Keep that file for 30 days.
9. **Backups:** a nightly `pg_dump -Fc` into `/data/backups` with retention. The UI download
   serves the dump, and the restore path gets tested.
10. **Retire** the lock-contention retries (keep a retry for serialisation failures), the
    `busy_timeout` plumbing and the per-connection pragmas.

* **Exit:** a clean parity diff, bench results at least as good as Phase 2, and a week of
  live analysis with no lock retries.

### Phase 4: the map from vector tiles, served by Martin (1–2 weeks)

* PostGIS functions:
  * `routes_mvt(z, x, y, …)`: journey lines split at `breaks_segment` and simplified per
    zoom with `ST_AsMVTGeom`.
  * `heat_mvt(z, x, y, …)`: moving fixes aggregated to a grid sized for the zoom, read from
    a cell table the worker updates with `INSERT … ON CONFLICT DO UPDATE` as each recording
    completes. This is today's idea done in SQL, without the dirty-cell bookkeeping.
* Run a `martin` container serving those functions under a read-only database role, on the
  same origin under `/tiles`.
* In the frontend, move from Leaflet and `leaflet.heat` to MapLibre GL JS. WebGL draws the
  heat and route layers natively. Today's payload (338 KB of routes plus 80 KB of heat)
  grows with every drive. Tiles do not.
* **Retire** `heat_cells.py`, `map_cache.py`, `map_snapshot.py`, `journey_snapshot.py`,
  `route_geometry_cache.py`, the `map-heat-cells` and `map-snapshots` scheduler jobs and the
  `map_heat_*` tables.
* **Exit:** first map paint under 500 ms cold at any zoom, and a visual diff of a sample of
  journeys showing the same routes as before.

### Phase 5: Rust only where measured (as needed)

Something qualifies only if, after Phases 1–4, it is **(a)** over 200 ms p95 warm or a
visible stall, **(b)** CPU-bound in Python according to `py-spy`, and **(c)** not fixable by
reshaping the query.

* Pure functions such as the glyph classifier, the journey builder or Douglas–Peucker go
  into a PyO3 module. That is the smallest surface and the existing tests still apply.
* A family of GET endpoints goes to an axum + sqlx service reading the same Postgres views,
  with the existing pytest API tests pointed at it over HTTP as the contract.

Nothing qualifies today. The telemetry stage takes about 5 s per clip, most of it in ffmpeg,
and summarise takes 0.5 s.

---

## 7. Decisions for you

1. **The single-container promise.** README line 7 says "Runs as a single container", and
   the image is public. The options:
   * **(a) Postgres only**, with a published compose file containing `postgres` and the app,
     plus the copy tool for existing SQLite users. Other self-hosted apps already ask for
     this; Immich, for example, requires its own Postgres container. **Recommended.**
   * (b) Keep SQLite as the all-in-one default and Postgres as an option. That means two
     migration chains and two test runs, and the hand-built map machinery has to stay for
     SQLite users, so Phase 4 can't delete it.
   * (c) Bundle Postgres inside the image under a supervisor. Not recommended: the upgrade
     and backup story gets worse, not better.
2. **Plain PostGIS, or PostGIS plus TimescaleDB.** Start with plain PostGIS. Six million
   rows a year doesn't need hypertables, and you can add the extension later without
   reshaping the tables.
3. **Moving the map page to MapLibre.** The map's look changes: smoother heat, vector
   labels, a different base map style.
4. **Order.** Phase 2 before Phase 3 is recommended, because it is useful on its own and
   simplifies the cutover. Both are reversible.

---

## 8. Risks

| Risk | Mitigation |
| --- | --- |
| Concurrent writers expose races that SQLite's lock was hiding | Turn each implicit guarantee into a constraint (phase 3, step 4); run the existing concurrency tests against Postgres before cutover |
| Data drift in the copy: timestamps, JSON, booleans stored as integers, float precision | Per-table checksums plus the JSON diff of every GET in rehearsal |
| Postgres memory on the host | `shared_buffers` 512 MB–1 GB is plenty at this size |
| Postgres major-version upgrades | Pin the major version in compose; upgrade with `pg_upgrade` or dump and restore, rehearsed the same way as the cutover |
| More containers to run in Dockge | Still one stack and one Update click; health checks on every service |
| Tests coupled to SQLite (52 files) | Port them in Phase 3; delete the ones that only test SQLite workarounds once those are retired |

---

## 9. Effort at a glance

| Phase | Size | Ships alone | Rollback |
| --- | --- | --- | --- |
| 0 Instrument | 1–2 days | yes | n/a |
| 1 Query fixes | ~1 week | yes | revert |
| 2 Process split | 1–2 weeks | yes | `DASHCAM_ROLE=all` |
| 3 PostgreSQL + PostGIS | 2–4 weeks | yes | old container on the untouched `dashcam.db` |
| 4 Map tiles (Martin) | 1–2 weeks | after 3 | keep the old endpoints until removed |
| 5 Targeted Rust | per item | on evidence | n/a |
| *Full Rust rewrite, for comparison* | *6–12 months* | *no; nothing ships until parity* | n/a |

---

## 10. Phase 0–1 results (30 November 2026)

Commit `c4259c3`, pushed to `main` and deployed on 30 November. The live check is below
under "Live check".

### What changed

* **Phase 0.** `app/core/metrics.py` times every request and attributes SQL time to it.
  It adds a `Server-Timing: app;dur=…, db;dur=…;desc="N queries"` header to every
  response, so the browser's network panel splits Python from SQLite. It samples
  event-loop lag every 0.5 s and counts lock retries and failures inside
  `retry_on_locked`. `GET /api/system/metrics` reports all of it since start.
  `tools/api_bench.py` (standard library only) produces the tables below from any
  machine: `python tools/api_bench.py http://192.168.1.16:8199 --api-key …`.
* **Phase 1.** Migration 0036 adds `ix_tracks_vehicle_list` on `tracked_objects
  (recording_id, class_label, first_seen_at) WHERE crop_path IS NOT NULL`.
  `list_vehicles` checks visible recordings with an `IN (SELECT …)` semi-join instead of
  a join, and `has_plate=true` with an `IN` from the plate side instead of an existence
  probe per sighting. The migration took 1.7 s on the full library.

### How it was checked

Against a copy of the live database (backup taken 30 Nov 23:06, migration 0035), inside
the production image, so with production's SQLite 3.40.1 and Python 3.12.

`/api/vehicles`, with the page cache dropped before each first request:

| Request | Cold before → after | Warm before → after |
| --- | ---: | ---: |
| `/api/vehicles` | 10.3 s → 1.2 s | 571 → 177 ms |
| page 40 | 8.9 s → 0.9 s | 610 → 179 ms |
| `class_label=truck` | 7.3 s → 69 ms | 175 → 66 ms |
| `has_plate=true` | 8.9 s → 2.8 s | 774 → 131 ms |
| `has_plate=false` | 9.4 s → 1.2 s | 778 → 385 ms |
| `date_from=2026-11-01` | 8.9 s → 140 ms | 562 → 135 ms |

The old and new code returned **byte-for-byte identical JSON** for 13 requests covering
pages, page sizes, every filter and their combinations. Over HTTP, the full
`api_bench.py` list was otherwise unchanged within noise: every other GET was under
110 ms warm before and after. Tests: 4,317 passed, 186 skipped. The new guard test in
`tests/test_vehicle_list_queries.py` fails on the old query.

### Live check (1 December)

On the live server at revision `c4259c3`, migration 0036, 10.7 h after the restart. All
four workers were running detection throughout. The "before" figures (§2.2) were taken
with the queue idle, so these comparisons favour the old code. "First" here means the
first request of this check, not the first after a restart.

| Request | Before (idle) first / warm | After (4 workers busy) first / warm |
| --- | ---: | ---: |
| `/api/vehicles` | 11,580 / ~1,000 ms (25,315 ms while a backup ran) | **433 / 333 ms** |
| page 40 | not measured | 330 / 334 ms |
| `class_label=truck` | not measured | 172 / 111 ms |
| `has_plate=true` | not measured | 2,237 / 216 ms |
| `has_plate=false` | not measured | 825 / 694 ms |
| `date_from=2026-11-01` | not measured | 206 / 247 ms |

Everything else in §2.2 was under 260 ms warm while the workers were busy. The slowest
were `/api/plates` (258 ms; 125–216 ms idle), `/api/plates/quality` (251 ms) and
`/api/telemetry/quality` (186 ms). Every response now carries `Server-Timing`, including
refused and `/health` requests.

`/api/system/metrics` at 10.7 h:

* **Database lock retries: 0, failures: 0.** The write-lock workarounds of §3 were not
  needed once in that time.
* **Event loop: 76 stalls over 100 ms since start, the worst 2.6 s.** `/health` (1,273
  checks) had a p99 of 15 ms but a worst case of 1.5 s. Those stalls are what every
  request and ingest heartbeat waits behind (§3, point 1). Some of the recent ones were
  caused by this check's own 20-request bursts, so only the since-start totals are quoted.
* **Bursts with the workers busy:** 20 parallel `/api/plates` took 2.8 s (2.1 s idle
  before), `/api/status` 0.8 s and `/api/journeys` 0.6 s.

The first version of `/api/system/metrics` reported the event-loop percentiles over the last
ten minutes but the maximum and stall count since start, in one unlabelled block. The
follow-up commit splits them into `recent` and `since_start`.

### What is left

* **Deep pages are still slow.** Page 2,000 of 23,675 takes about 450 ms and the last page
  3.7 s, because offset paging has to rank everything before it. Keyset paging
  (`?after=<first_seen_at,id>`) would fix it but changes the API and the Vehicles page, so
  it is not part of this change.
* **`has_plate=true` is still 2.8 s cold.** It reads the 16k plated sightings by primary
  key, scattered across the table. It is 131 ms warm.
* **Concurrency (§2.3) is unchanged,** and this phase was never going to change it. The
  live stall counts above are the first measured case for Phase 2. With zero lock retries
  over 10.7 h, the single-writer limit (§3, point 2) has not bitten since the deploy; Phase 3
  should cite fresh lock-retry numbers taken during a busy ingest before it goes ahead.
* **Exit criterion.** Phase 1 asked for no GET over 300 ms warm or 1 s cold.
  `/api/vehicles` meets the warm half (177 ms) and misses the cold half by a little
  (1.2 s, down from 10 s). Everything else in §2.2 already met it.

---

## 11. Phase 2a results (1 December 2026)

Merged to `main` on 1 December with `DASHCAM_ROLE=web` as the image's default (Dockerfile).
`DASHCAM_ROLE=all`, still the application's own default for tests and development, is the
previous single process, unchanged; all 4,318 existing tests pass in it.

### What runs where

| Process | Runs |
| --- | --- |
| web (uvicorn) | API, SPA, auth, head-unit ingest and radios, OBD import, the `map-snapshots` warm-up (its cache is this process's memory), the worker supervisor |
| worker (`python -m app.workers.process`) | worker pool, every other scheduler task (scan, retention, reclaim, revalidations, heat cells…), model warm-up, hardware probe, iGPU state |

### What crossed the boundary, and how

Files in `/data/run`, not tables as §6 planned. The heartbeat is rewritten every two
seconds, and as a SQLite row that would be one more writer queueing on the lock this phase
is meant to relieve. The queue's pause and reset markers and the iGPU marker already lived
beside the database for the same reason. Every write is a temporary file followed by
`os.replace`.

| Was shared in memory | Now |
| --- | --- |
| Pool and scheduler state, media policy, hardware, runtime (status, info, health, hardware pages) | the worker's heartbeat, every 2 s; treated as absent after 15 s, or when it predates the current worker |
| `scan_now`, `process_new`, `reset_and_rebuild`, `request_ingest_scan`, restart | commands with replies (`app.core.shared_state`), with errors keeping their type, so a running scan still gives a 409 |
| Queue pause and reset epoch | the existing marker files, read back by both processes |
| Footage-backup priority (ingest → queue and scheduler) | a beacon the ingest refreshes every 5 s while copying; stale after 20 s |
| Settings changes | each process announces its own changes and reloads on the other's (`app.core.settings_sync`), so subscribers still fire |
| The ffmpeg launch slot (two Intel media initialisations at once abort) | the in-process lock plus a file lock both processes share |
| Whether inference holds the iGPU | the web process always decodes in software. It only remuxes playback and grabs debug frames, and guessing wrong is the abort that policy exists to prevent |

### How it was checked

In the production image, on a copy of the live database (migration applied on start), with
no network, ingest and scanning off, and the queue paused:

* The web process answered `/health` 35 s after start, including the 0036 migration and its
  3.2 GB pre-migration backup. The worker reported its first heartbeat about 4 s after the
  web process started it.
* **Worker killed with SIGKILL**, as the iGPU abort does: UI requests kept answering in
  8–14 ms, `/health` showed the worker unhealthy during the gap, and the supervisor had a new
  worker reporting about 5 s later (1 s back-off plus 3–4 s start-up). It was counted as a
  crash, exit −9.
* **GPU retry** now restarts only the worker (exit 0, not counted as a crash) and reports
  `restart_required: false`; before, it asked for a container restart.
* A settings change made through the web (`processing.max_workers` 4 → 2 → 4) resized the
  pool in the worker. Pause, resume and `POST /api/process` (103 ms) crossed over too.
* `docker stop` completed in 1 s in the right order: web stops ingest, the worker stops its
  scheduler and pool and exits, then the web finishes.
* Tests: 22 new in `tests/test_process_split.py`, including one that runs a real worker
  process, sends it commands and restarts it. Full suite 4,340 passed.

### What is left

* **The live numbers.** The 76 web-loop stalls over 100 ms (§10) were measured under
  analysis load, which this container run could not reproduce without footage.
  `/api/system/metrics` now reports the web and worker loops separately, so a day of live
  driving with `DASHCAM_ROLE=web` will show whether the web's stalls went to the worker.
* **Phase 2b: move ingest out,** then run several uvicorn workers. Until then, parallel
  requests in the web process queue the same as before (20 × `/api/plates` took 1.5 s in
  the container).
* **Memory.** Two Python processes instead of one; the web process no longer loads models.
  Check the container's memory on the live host after a day.

### Live result (1 December)

After a drive and its backup, with the worker analysing the new footage: over 7.5 h of
uptime, the **web process had 1 event-loop stall over 100 ms** (worst 668 ms) and the worker
25 (worst 5.8 s). The single process had 76 in 10.7 h under the same kind of load. The
stalls moved to the worker, where they no longer hold up the UI. There were no database
lock retries in either process.

---

## 12. Phase 3 progress (1 December 2026)

Branch `perf/phase-3-postgres`. **SQLite remains the default and the deployed database.**
`DASHCAM_DATABASE_URL=postgresql+asyncpg://…` runs the same code on PostgreSQL. Nothing is
cut over.

### What exists

* **Schema.** A new PostgreSQL database is created from the models and stamped at head
  (`app.db.postgres`), under an advisory lock, instead of replaying 36 SQLite-flavoured
  migrations. New migrations must work on both dialects.
* **Portability fixes** (`app.db.dialect`, each a real difference, not a test detail):
  * every integer is 64-bit (retention's byte counters hold terabytes; ids go up to
    2⁶³−1);
  * SQLite's two-argument `max`;
  * the heat map's per-second key, where SQLite text and integers never collide;
  * the lenient `CAST` that read `" soc=72 | …"` as 72 in the run temperature accounting;
  * dialect-specific upserts;
  * JSON reads through SQLAlchemy's accessors instead of `json_extract`;
  * per-row executemany counts, since asyncpg reports −1 and a same-key upsert in one
    statement is an error;
  * `GROUP BY` on labelled JSON expressions;
  * the radio "one active owner" index keeping its partial predicate;
  * `round(double, int)`, `likely()` and `unlikely()` on PostgreSQL.
* **Map revision on PostgreSQL.** Statement-level triggers on the tables and columns
  SQLite's triggers watch, so `app.api.map_cache` works unchanged. They are coarser than
  SQLite's: there are no row conditions, and no per-journey route revisions or incremental
  heat cells.
* **Tests on both databases.** `DASHCAM_TEST_POSTGRES_URL` gives every test a database
  cloned from a template the app's own schema creation builds. Tests of SQLite itself are
  marked `sqlite_only`: file backups, the migration chain, map triggers, write-lock
  contention and query plans. **SQLite: 4,345 passed. PostgreSQL: 4,216 passed, 0 failed.**
  CI gains an advisory PostgreSQL lane.
* **Copy tool.** `python -m app.db.copy_to_postgres --source <snapshot> --target <url>`
  streams every table through `COPY`, resets the sequences and verifies each table (count,
  sum and maximum of ids, and 400 whole rows through the models' types).
* **Drivers** (`asyncpg`, `psycopg`) are in the locks; the image can run either database.

### Rehearsal on the live library

The copy of 30 Nov (migration 0035) moved **10,761,712 rows in 29 tables in 8 m 54 s and
verified**. The `detections` table (7.4 M rows) took 6 of those minutes.

**Same answers.** 23 of the 27 dashboard GETs returned identical JSON from SQLite and
PostgreSQL. Two are clock-dependent; two differ only in the 16th significant digit of float
sums; the precision-4 heat map moves a few boundary points to a neighbouring cell. SQLite
rounds the binary double, PostgreSQL its 15-digit decimal, and neither is wrong. The plate
list's representative photo differed, because ties among equally confident reads were left
to the engine; ties now go to the earliest sighting on both.

**Not faster.** Warm, in-process, PostgreSQL in Docker on Windows:

| Endpoint | SQLite | PostgreSQL |
| --- | ---: | ---: |
| `/api/journeys` | 9 ms | 31 ms |
| `/api/recordings` | 8 ms | 56 ms |
| `/api/plates` | 100 ms | 201 ms |
| `/api/vehicles` (page 40) | 238 ms | 787 ms → 2 ms with a PostgreSQL-only index |
| `/api/map/routes` | 11 ms | 6.8 s → 16 ms with the map revision |
| `/api/map/heatmap` (default) | 4 ms | 1.6 s → 10 ms with the map revision |
| `/api/status` | 65 ms | 120–190 ms |

Two caveats, and neither changes the conclusion. The PostgreSQL here ran in Docker on
Windows, which adds a network hop the Linux host would not. And the planner had no
statistics until an explicit `ANALYZE`; the copy tool now runs it. The code has
months of SQLite-specific tuning and none for PostgreSQL. Each slow page found so far fell
to one index or one cache, but that work is per page.

### What this changes in the plan

The evidence no longer supports cutting over for speed or for write contention: SQLite is
faster here today, and there were no lock retries in 18 hours of live operation, the last 7.5
of them with the web and worker as separate processes.
What PostgreSQL still offers is in §1 and §4: PostGIS for Phase 4's tiles, real concurrent
writers if a second writer process arrives (Phase 2b, several web workers), online backups,
and querying the data from other tools. So:

1. **Keep SQLite in production.** Keep PostgreSQL supported and tested (the CI lane) so the
   move stays cheap.
2. **Cut over when Phase 4 needs PostGIS,** or when growth or a second writer makes SQLite
   the bottleneck. The data, not a plan, should be the trigger.
3. **Before any cutover:**
   * Tune the remaining slower pages on the real host. `/api/recordings` and
     `/api/plates` are next; they were not profiled.
   * Port the maintenance that snapshots the SQLite file first: UI backup and restore,
     plate auto-repair and the telemetry gap repair. They refuse to run on PostgreSQL
     today, so plate auto-repair would never run there. A `pg_dump`-based backup unblocks
     all three.
   * Add the PostgreSQL service to the compose file.

## 13. Processing speed: the CPU assist worker (1 December 2026)

Branch `perf/cpu-assist-worker`. Off by default.

### Where analysis time goes

Detection dominates a clip's analysis, and it runs on the iGPU through **one serialized
inference lane** (`app.ai.openvino_session`). An Iris Xe that runs two RF-DETR requests at
once has aborted the process with `CL_OUT_OF_RESOURCES`. On the live server a clip needs
about 37 s of iGPU time, about 6.4 inferred frames a second. The four workers queue on the
lane, so each one's clip takes about 149 s. More workers on the iGPU add waiting, not
throughput.

Inside one process the CPU cannot pick up the slack either. `_exclusive_native_lane` makes
iGPU inference wait for any CPU inference in the process to finish, and holds new CPU calls
while iGPU work is queued. With the lane always busy, a CPU session in the same process
barely runs. The i9-13900H's CPU cores sit mostly idle while the iGPU works.

### What was built

A second worker process, the **CPU assist worker**, takes jobs from the same queue and runs
the same models on the CPU. It has its own OpenVINO runtime, so it never waits on the iGPU
lane. Setting `processing.cpu_assist_workers` (0–4, default 0) starts it; the web process
supervises it like the main worker and stops it when the setting returns to 0.

* **It never touches the iGPU.** Inference is pinned to `CPU`, decoding is software, and it
  never runs the hardware probe.
* **Jobs know their pool.** Worker ids are prefixed `main:` or `cpu:`. A worker that
  restarts reclaims only its own pool's interrupted jobs, so a CPU worker crash cannot
  re-queue the main worker's live jobs. Ids without a prefix, from before the change,
  belong to the main pool.
* **It does only its own work.** No scanner, scheduler, retention or reset. It answers only
  `restart` and `abort_active`, on a command channel of its own (`commands-worker-cpu`).
  A reset and rebuild aborts both pools' runs.
* **Status counts both pools.** `/api/system/info` adds its workers and active jobs, tagged
  `"worker": "cpu"`, and shows its supervisor under `worker_process.cpu_assist`. `/health`
  still answers for the main worker only, because the assist worker is optional.
* **Model downloads are shared safely.** Two processes downloading a model at once wrote
  one `.part` file and kept a corrupt model; detection then stayed pending. Downloads now
  take turns across processes under a file lock, each writes its own partial file, and a
  download shorter than its `Content-Length` is discarded.

### How it was checked

* `tests/test_cpu_assist.py`:
  * reclaim scoped by pool;
  * device and decoder pinning;
  * command routing;
  * status aggregation;
  * the setting starting and stopping the child;
  * a real CPU worker process reporting under its own name;
  * downloads taking turns, and short downloads being discarded.
* The production image, with this branch's backend, on fresh volumes:
  * Both pools ran 2 workers each over 24 clips: 12 clips went to each pool.
  * No clip was claimed by both pools. All 24 jobs completed exactly once, with detection
    and plates done.
  * The CPU worker was killed with SIGKILL mid-run. The main pool's running jobs were not
    touched, and the supervisor started the CPU worker again.
  * Each model was downloaded once.

### What is not known yet

The gain on the server itself. The CPU and iGPU share one package power budget, so CPU
inference may slow the iGPU down. Measure on the live library before leaving it on:

1. Note the clip throughput from the Processing page with the setting at 0.
2. Set `processing.cpu_assist_workers` to 2.
3. Compare clips per hour and the main worker's per-clip time over the same mix of clips.
   If iGPU time per clip rises by more than the CPU worker adds, set it back to 0.

The settings-only levers still apply, with or without this: a smaller detection model
(`rfdetr-small` or `nano` instead of `medium`), a lower sample rate, or skipping the rear
camera.

---

## Appendix A: how the numbers were taken

* Latency: `fetch` from the signed-in browser on the LAN, `cache: 'no-store'`, three
  sequential runs per endpoint, then bursts of 20 using `Promise.all`. Only GETs; nothing
  was changed.
* Stage timings: the `processing stage complete` and `processed recording` entries from
  `/api/logs`, covering 144 recordings on 30 November 2026.
* Size: `/api/system/database` and `/api/status`.
* Code counts: `grep` over `backend/app`, `backend/migrations` and `tests` at local commit
  `5522a69`.

## Appendix B: SQLite-specific code to port

| Construct | Occurrences | Postgres equivalent |
| --- | ---: | --- |
| `PRAGMA` | 44 | Removed; server configuration |
| `sqlite3` module use | 31 | Mostly backup, restore and maintenance; replaced by `pg_dump` / `psql` |
| Raw `text()` SQL | 23 in 10 files | Rewritten case by case |
| `strftime(` | 8 | `extract(epoch from …)`, `date_trunc` |
| `json_extract(` | 7 | `->>` on JSONB |
| `sqlite_where` partial indexes | 6 | `postgresql_where` |
| `INSERT OR …` | 5 | `ON CONFLICT DO NOTHING / UPDATE` |
| `sqlite_insert` / `ON CONFLICT` | 4 | `postgresql.insert().on_conflict_do_*` |
| `rowid` | 4 | Primary key |
| `INDEXED BY` | 1 | Removed (the planner, plus a GiST index) |

The remaining ~360 `session.execute` / `scalars` calls and ~280 `select(…)` statements go
through SQLAlchemy and port as they are.
