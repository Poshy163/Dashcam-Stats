"""Periodic background tasks.

Every interval is re-read from settings on each cycle rather than captured at start-up,
so changing the scan interval in the UI takes effect on the next tick without a restart.
One failing task never stops the loop — a share that is briefly unavailable must not
disable log pruning or job reclamation.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.api import map_cache
from app.api.heat_cells import refresh_heat_cells
from app.core import roles, shared_state
from app.core.backup_priority import backup_priority_active
from app.core.logging import get_logger, prune_logs
from app.core.metrics import timed_operation
from app.core.settings_service import get_settings_service
from app.db.session import session_scope, writer_context
from app.journeys.builder import JourneyBuilder
from app.journeys.revalidation import revalidate_motion
from app.pipeline.plate_repair import PlateSweep, sweep_plate_repairs
from app.pipeline.repair import repair_durations
from app.pipeline.telemetry_repair import REVIEW_BATCH_SIZE, review_telemetry
from app.retention import execute as run_retention
from app.retention import plan as plan_retention
from app.retention import plan_idle, plan_parked
from app.scanner.discovery import Scanner, ScanSummary, queue_unprocessed
from app.workers import queue

log = get_logger(__name__)

#: Completed jobs arrive from several workers. They notify this one scheduler instead of
#: running retention themselves, so deletion remains serial with the normal scheduled
#: pass. The short debounce coalesces siblings that finish together; the cooldown bounds
#: expensive share safety walks during a long reprocessing backlog while still shrinking
#: the old six-hour delay to at most a few minutes.
_POST_PROCESS_IDLE_DEBOUNCE_S = 30.0
_POST_PROCESS_IDLE_MIN_INTERVAL_S = 5 * 60.0
_POST_PROCESS_IDLE_BATCH_SIZE = 64
_POST_PROCESS_IDLE_QUEUE_LIMIT = 512

# A newly copied file can need a second stable observation after the normal scan.
# Bound the extra full share walks even when a camera continues changing one file.
_SETTLING_SCAN_LIMIT = 3
_SETTLING_SCAN_MIN_DELAY_S = 30.0
_INGEST_SCAN_DEBOUNCE_S = 2.0
# Larger batches use the normal full walk. Keep the web-to-worker command
# and accumulated path set bounded even if many visits coalesce.
_MAX_INGEST_PATHS = 1024

# Keep the original due time and coalesce further requests while the sender
# owns the share. A long, continuously refreshed beacon still yields one pass.
_MAX_BACKUP_DEFERRAL_S = 30 * 60.0
_BACKGROUND_WRITERS = frozenset(
    {
        "scan",
        "db-maintenance",
        "prune-logs",
        "plate-revalidation",
        "journey-motion-revalidation",
        "telemetry-ocr-review",
    }
)

# Two observations of the same committed map revision filter out bursts of writes.
# Bound speculative work when a long processing queue keeps publishing new clips.
_MAP_WARM_POLL_S = 5.0
_MAP_WARM_MIN_INTERVAL_S = 30.0
_MAP_WARM_BUDGET_S = 20.0


@dataclass(slots=True)
class TaskState:
    name: str
    interval_s: Callable[[], Awaitable[float]]
    run: Callable[[], Awaitable[None]]
    enabled: Callable[[], Awaitable[bool]]
    next_run: float = 0.0
    last_error: str | None = None
    runs: int = 0
    failures: int = 0
    minimum_interval_s: float = 30.0

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "runs": self.runs,
            "failures": self.failures,
            "last_error": self.last_error,
            "seconds_until_next": max(0.0, round(self.next_run - time.monotonic(), 1)),
        }


class Scheduler:
    """Drives the scan, retention, job reclamation and log pruning."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._tasks: list[TaskState] = []
        self._scanner = Scanner()
        self._pending_idle_recordings: set[int] = set()
        self._pending_plate_recordings: set[int] = set()
        self._plate_sweep: PlateSweep | None = None
        self._plate_sweep_delay = 30.0
        self._post_process_idle_due_at: float | None = None
        self._last_idle_cleanup_at = 0.0
        self._idle_cleanup_overflow_reported = False
        self._settling_scan_due_at: float | None = None
        self._settling_scan_remaining = 0
        self._settling_scan_generation = 0
        self._settling_paths: frozenset[str] | None = None
        self._ingest_scan_due_at: float | None = None
        self._ingest_scan_generation = 0
        self._ingest_paths: frozenset[str] | None = frozenset()
        self._telemetry_review_delay = 30.0
        self._telemetry_review_count = 0
        self._observed_map_revision: bytes | None = None
        self._finished_map_revision: bytes | None = None
        self._next_map_warm_at = 0.0
        self._backup_deferred: dict[str, float] = {}

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        settings = get_settings_service()

        self._tasks = [
            TaskState(
                name="scan",
                interval_s=settings.scan_interval_s,
                enabled=settings.scan_enabled,
                run=self._run_scan,
            ),
            TaskState(
                name="retention",
                interval_s=settings.cleanup_interval_s,
                enabled=lambda: _flag("storage.cleanup_enabled"),
                run=self._run_retention,
            ),
            TaskState(
                name="reclaim",
                interval_s=lambda: _fixed(60.0),
                enabled=lambda: _fixed(True),
                run=self._run_reclaim,
            ),
            TaskState(
                name="prune-logs",
                interval_s=lambda: _fixed(6 * 3600.0),
                enabled=lambda: _fixed(True),
                run=self._run_prune,
            ),
            TaskState(
                name="db-maintenance",
                interval_s=lambda: _fixed(6 * 3600.0),
                enabled=lambda: _fixed(True),
                run=self._run_db_maintenance,
            ),
            TaskState(
                name="plate-revalidation",
                interval_s=lambda: _fixed(self._plate_sweep_delay),
                minimum_interval_s=2.0,
                enabled=lambda: _flag("plates.auto_revalidate"),
                run=self._run_plate_revalidation,
            ),
            TaskState(
                name="journey-motion-revalidation",
                interval_s=lambda: _fixed(30.0),
                enabled=lambda: _flag("journeys.enabled"),
                run=self._run_journey_motion_revalidation,
            ),
            TaskState(
                name="telemetry-ocr-review",
                interval_s=lambda: _fixed(self._telemetry_review_delay),
                enabled=lambda: _flag("telemetry.enabled"),
                run=self._run_telemetry_review,
                minimum_interval_s=2.0,
            ),
            TaskState(
                name="map-heat-cells",
                interval_s=lambda: _fixed(30.0),
                enabled=lambda: _fixed(True),
                run=self._run_heat_cells,
            ),
            TaskState(
                name="map-snapshots",
                interval_s=lambda: _fixed(_MAP_WARM_POLL_S),
                minimum_interval_s=_MAP_WARM_POLL_S,
                enabled=lambda: _fixed(True),
                run=self._run_map_warmup,
            ),
        ]

        # Split by role (app.core.roles). The map warm-up fills the web process's in-memory
        # cache, so it runs there; everything else reads or writes footage and analysis
        # state and runs in the worker.
        self._tasks = [task for task in self._tasks if _runs_here(task.name)]

        now = time.monotonic()
        for index, task in enumerate(self._tasks):
            # Stagger the first run. Firing every task at once on boot would have the
            # scan, retention and pruning all hitting the database simultaneously. Retention
            # can release space immediately and the first heat grid can warm before a visit
            # to Map. These two startup passes run serially.
            if task.name in ("retention", "map-heat-cells", "map-snapshots"):
                task.next_run = now
            else:
                task.next_run = now + 10.0 + index * 5.0 + random.uniform(0, 5)

        if self._pending_idle_recordings:
            self._post_process_idle_due_at = now + _POST_PROCESS_IDLE_DEBOUNCE_S

        self._task = asyncio.create_task(self._loop(), name="scheduler")
        log.info("scheduler started", tasks=[t.name for t in self._tasks])

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        log.info("scheduler stopped")

    def _defer_for_backup(self, name: str, now: float) -> bool:
        """Leave due work queued. No polling of the database or busy retry tasks."""
        if backup_priority_active():
            start = self._backup_deferred.setdefault(name, now)
            if now - start < _MAX_BACKUP_DEFERRAL_S:
                return True
        self._backup_deferred.pop(name, None)
        return False

    async def _loop(self) -> None:
        while self._running:
            now = time.monotonic()
            for task in self._tasks:
                if now < task.next_run:
                    continue
                try:
                    # Check before the interval is advanced, so a due task runs on
                    # the first tick after a backup. Never postpone retention or
                    # stale-job reclamation. Manual commands bypass this loop.
                    if task.name in _BACKGROUND_WRITERS and self._defer_for_backup(
                        task.name, time.monotonic()
                    ):
                        continue
                    if await task.enabled():
                        with writer_context(task.name):
                            await task.run()
                        task.runs += 1
                        task.last_error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    task.failures += 1
                    task.last_error = f"{type(exc).__name__}: {exc}"
                    log.warning("scheduled task failed", task=task.name, error=str(exc))
                finally:
                    if task.name not in self._backup_deferred:
                        await self._reschedule(task)

            # This independent deadline survives the TaskState.finally assignment above,
            # including manual scans requested while another scheduled task was running.
            try:
                await self._run_due_ingest_scan()
                await self._run_due_settling_scan()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("settling follow-up scan failed", error=str(exc))

            # Worker completions are coalesced here, after periodic work. There is only
            # one scheduler loop, so this cannot race the scheduled retention pass or
            # turn N workers into N simultaneous deletion runs.
            try:
                await self._run_due_post_process_idle_cleanup()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("post-processing static cleanup failed", error=str(exc))

            await asyncio.sleep(1.0)

    async def _reschedule(self, task: TaskState) -> None:
        try:
            interval = max(task.minimum_interval_s, await task.interval_s())
        except Exception:
            interval = 300.0
        task.next_run = time.monotonic() + interval

    # -- tasks -------------------------------------------------------------------------

    async def _run_heat_cells(self) -> None:
        # Dirty cells survive restarts. One pass per interval coalesces multiple clip
        # publications. A concurrent source change is picked up on the following pass.
        if backup_priority_active():
            return
        async with session_scope() as session:
            await refresh_heat_cells(session)

    async def _run_map_warmup(self) -> None:
        from app.api.routes.heatmap import warm_default_layers

        if backup_priority_active():
            return
        async with session_scope() as session:
            revision = await map_cache.source_revision(session)
        if revision is None or revision == self._finished_map_revision:
            return
        if revision != self._observed_map_revision:
            self._observed_map_revision = revision
            return
        now = time.monotonic()
        if now < self._next_map_warm_at:
            return
        self._next_map_warm_at = now + _MAP_WARM_MIN_INTERVAL_S
        try:
            async with asyncio.timeout(_MAP_WARM_BUDGET_S):
                if await warm_default_layers(revision):
                    self._finished_map_revision = revision
        except TimeoutError:
            # A genuinely large library can complete on demand. Leave the partial
            # per-journey cache and avoid repeating this attempt for the same revision.
            self._finished_map_revision = revision

    def request_plate_check(self, recording_id: int) -> None:
        # Coalesce newly completed analyses into the next tick. A lost hint
        # (overflow or restart) is covered by the rotating library sweep.
        if self._running and recording_id > 0 and len(self._pending_plate_recordings) < 512:
            self._pending_plate_recordings.add(recording_id)

    async def _run_plate_revalidation(self) -> None:
        self._plate_sweep_delay = 30.0
        if not await _flag("plates.enabled") or not await _flag("plates.auto_revalidate"):
            return
        if self._plate_sweep is None:
            self._plate_sweep = await asyncio.to_thread(PlateSweep.load)
        recent = tuple(sorted(self._pending_plate_recordings)[:64])
        self._pending_plate_recordings.difference_update(recent)
        try:
            async with session_scope() as session:
                progress, queued = await sweep_plate_repairs(session, self._plate_sweep, recent)
        except BaseException:
            for rid in recent:
                self.request_plate_check(rid)
            raise
        # Never advance the cursor past a rollback. If the checkpoint fails or is
        # lost, replaying the same slice is safe thanks to the repair stamp.
        self._plate_sweep = progress
        if not queued and (progress.catch_up or self._pending_plate_recordings):
            self._plate_sweep_delay = 2.0
        await asyncio.to_thread(progress.save)

    async def _run_telemetry_review(self) -> None:
        self._telemetry_review_delay = 30.0
        async with session_scope() as session:
            inspected = await review_telemetry(session)
        self._telemetry_review_count += inspected
        if inspected == REVIEW_BATCH_SIZE:
            self._telemetry_review_delay = 2.0

    async def _run_journey_motion_revalidation(self) -> None:
        await revalidate_motion()

    async def _run_scan(self) -> None:
        await self._scan_with_followup(trigger="scheduled")

    def request_ingest_scan(self, paths: list[str] | None = None) -> bool:
        """Coalesce completed footage batches on the existing serial scan loop."""
        if not self._running:
            return False
        if self._ingest_paths is not None:
            self._ingest_paths = _merge_paths(self._ingest_paths, paths)
        self._ingest_scan_generation += 1
        due = time.monotonic() + _INGEST_SCAN_DEBOUNCE_S
        if self._ingest_scan_due_at is None:
            self._ingest_scan_due_at = due
        else:
            self._ingest_scan_due_at = min(self._ingest_scan_due_at, due)
        return True

    async def _run_due_ingest_scan(self, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        if self._ingest_scan_due_at is None or moment < self._ingest_scan_due_at:
            return False
        if self._defer_for_backup("ingest-scan", moment):
            return False
        # Consume before awaiting settings/the scan so a failure cannot retry every tick.
        self._ingest_scan_due_at = None
        paths, self._ingest_paths = self._ingest_paths, frozenset()
        if not await get_settings_service().scan_enabled():
            return False
        if paths and self._settling_scan_due_at is not None:
            # This scan starts a new follow-up chain. Include outstanding settling
            # paths, or perform a full walk if that was the outstanding request.
            paths = _merge_paths(paths, self._settling_paths)
        await self._scan_with_followup(trigger="ingest", arrivals=paths)
        return True

    async def _scan_with_followup(
        self,
        *,
        trigger: str,
        generation: int | None = None,
        arrivals: frozenset[str] | None = None,
    ) -> ScanSummary:
        ingest_generation = self._ingest_scan_generation
        with timed_operation("scan_full" if arrivals is None else "scan_targeted"):
            if arrivals is None:
                summary = await self._scanner.scan(trigger=trigger)
            else:
                summary = await self._scanner.scan(trigger=trigger, arrivals=arrivals)
        # A manual walk or a due ingestion pass can cover a deferred scheduled
        # scan. Never clear newer arrivals published during this walk.
        if arrivals is None and self._backup_deferred.pop("scan", None) is not None:
            for task in self._tasks:
                if task.name == "scan":
                    await self._reschedule(task)
        self._backup_deferred.pop("settling-scan", None)
        if arrivals is None and ingest_generation == self._ingest_scan_generation:
            # A scheduled/manual scan can already cover a pending batch. A notification
            # arriving during the walk gets a newer generation and keeps its own deadline.
            self._ingest_scan_due_at = None
            self._ingest_paths = frozenset()
            self._backup_deferred.pop("ingest-scan", None)
        earlier_due = None
        if generation is None:
            # A real scheduled/manual scan starts a new bounded chain. Register before
            # any further awaits so an older follow-up cannot overwrite its deadline.
            # A regular walk already supplied the next observation. Start its wait
            # again, so a short configured interval does not gain extra scans forever.
            earlier_due = self._settling_scan_due_at if trigger in ("manual", "ingest") else None
            self._settling_paths = arrivals
            self._settling_scan_generation += 1
            generation = self._settling_scan_generation
            self._settling_scan_remaining = _SETTLING_SCAN_LIMIT
            self._settling_scan_due_at = None
        settings = get_settings_service()
        auto_process = await settings.auto_process()
        await self._schedule_settling_scan(summary, generation, earlier_due, auto_process)
        # Unconditional, because every attempt to predict when there is nothing to queue
        # has been wrong. Gating on `new` alone stranded files the camera rewrote; gating
        # on `new or changed` still strands a file that left the settle window on a scan
        # where its stat did not move, and a recording whose job was cancelled or lost.
        # `queue_unprocessed` is one indexed query that normally matches nothing, so the
        # gate was buying nothing and costing correctness.
        if auto_process:
            async with session_scope() as session:
                summary.queued = await queue_unprocessed(session)

        # Ingest just needs new footage queued promptly. Keep library-wide healing
        # on scheduled and manual walks, whose deadlines partial scans never advance.
        if arrivals is None:
            with (
                writer_context("post-scan-maintenance", summary.scan_run_id),
                timed_operation("scan_maintenance"),
            ):
                await self._post_scan_maintenance(summary)
        return summary

    async def _schedule_settling_scan(
        self,
        summary: ScanSummary,
        generation: int,
        earlier_due: float | None,
        auto_process: bool,
    ) -> None:
        enabled = await get_settings_service().scan_enabled()
        delay = max(_SETTLING_SCAN_MIN_DELAY_S, await get_settings_service().settle_seconds())
        if generation != self._settling_scan_generation:
            return
        if (
            not enabled
            or not auto_process
            or not summary.unsettled
            or summary.errors
            or summary.error_message
            or self._settling_scan_remaining <= 0
        ):
            self._settling_scan_due_at = None
            self._settling_scan_remaining = 0
            return
        due = time.monotonic() + delay
        self._settling_scan_due_at = min(earlier_due, due) if earlier_due is not None else due

    async def _run_due_settling_scan(self, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        due = self._settling_scan_due_at
        if due is None or moment < due:
            return False
        if self._defer_for_backup("settling-scan", moment):
            return False
        generation = self._settling_scan_generation
        settings = get_settings_service()
        # Consume before any awaited setting read, too. A failed settings lookup must
        # not leave an overdue request retried on every one-second scheduler tick.
        self._settling_scan_due_at = None
        try:
            enabled = await settings.scan_enabled()
            auto_process = await settings.auto_process()
        except BaseException:
            if generation == self._settling_scan_generation:
                self._settling_scan_remaining = 0
            raise
        if generation != self._settling_scan_generation:
            return False
        # Consume before awaiting the walk: failures never create a rapid retry loop.
        if not enabled or not auto_process or self._settling_scan_remaining <= 0:
            self._settling_scan_remaining = 0
            return False
        self._settling_scan_remaining -= 1
        try:
            await self._scan_with_followup(
                trigger="ingest" if self._settling_paths else "scheduled",
                generation=generation,
                arrivals=self._settling_paths,
            )
        except BaseException:
            if generation == self._settling_scan_generation:
                self._settling_scan_due_at = None
                self._settling_scan_remaining = 0
            raise
        return True

    async def _post_scan_maintenance(self, summary) -> None:
        """Everything that has to happen after a walk, whoever asked for the walk.

        Factored out because the manual path did not do it. "Scan now" ran an
        *unconditional* full journey rebuild and none of the four self-healing passes, so
        pressing the button did more work than the scheduler and less good: the rebuild
        `needs_recluster` exists to avoid, without the start-position correction, the stale
        rollup repair or the duration repair that make the next one unnecessary. Two paths
        answering the same question differently is the shape of defect this codebase has
        been bitten by most often.
        """
        # Hiding, deleting or restoring a damaged file changes which recordings exist at
        # all, anywhere in the library, and is rare; that one still regroups everything.
        # New or changed footage does not need to: it either lands unattached or moves a
        # boundary, and the staleness check below finds exactly where and rebuilds from
        # there. Rebuilding the whole library for every new file cost 6-8 minutes a time
        # on the live server and ran back to back for as long as the queue was busy.
        if summary.damaged_hidden or summary.damaged_deleted or summary.damaged_restored:
            async with session_scope() as session:
                await JourneyBuilder().rebuild(session)

        # Correct the derived start positions *before* asking whether anything needs
        # reclustering, because clustering reads them and the staleness check clusters to
        # decide. Left until the rebuild, they are only ever corrected by a rebuild that a
        # correct-looking grouping means never happens -- a library grouped consistently
        # with wrong coordinates is stable, wrong, and has nothing left to disturb it.
        async with session_scope() as session:
            await JourneyBuilder().repair_start_positions(session)

        # Recluster when the journey boundaries have drifted. Recordings finishing out of
        # chronological order each create their own journey, and on a library that has
        # finished importing the scanner never reports a new file, so nothing above would
        # ever put them back together.
        # Only from the first journey that has to move: everything before it is settled.
        async with session_scope() as session:
            builder = JourneyBuilder()
            since = await builder.stale_since(session)
            if since is not None:
                log.info("journey boundaries look stale; reclustering", since=since.isoformat())
                await builder.rebuild(session, since=since)

        # Self-heal journeys whose rollups were invalidated and never recomputed -- by a
        # migration, a decoder fix, or telemetry that arrived after the journey did. Cheap
        # when there is nothing to do, which is the normal case.
        async with session_scope() as session:
            await JourneyBuilder().repair_stale(session)

        # The same self-healing, one level down: a recording whose stored duration is
        # impossible for its file size was measured by a probe that has since been fixed.
        # Two files were still claiming 26 hours each long after the clamp that catches
        # them started working, because a probe only ever runs once per recording.
        async with session_scope() as session:
            corrected = await repair_durations(session)
        if corrected:
            # Journey rollups are built on these durations, so they are now stale too.
            async with session_scope() as session:
                await JourneyBuilder().repair_stale(session)

        # Say so when the camera's GPS stamp stopped tracking the drives the engine logged.
        # Its own session and its own failure: a warning must never stop the upkeep above it.
        try:
            from app.obd.camera_gps import recent_frozen_drives

            async with session_scope() as session:
                await recent_frozen_drives(session)
        except Exception as exc:
            log.warning("could not check recent drives' camera GPS", error=type(exc).__name__)

    async def _run_retention(self) -> None:
        async with session_scope() as session:
            # dry_run mirrors the user's own setting: with deletion disabled (the default,
            # and the only option on a read-only mount) both passes just refresh the report.
            enabled = await get_settings_service().deletion_enabled()
            plan = await plan_retention(session)
            await run_retention(session, plan, dry_run=not enabled, trigger="scheduled")
            # Static, empty clips are removed independently of the size limit and of the
            # master 'actually delete' switch: the plan authorises its own deletion (it only
            # touches footage proven worthless), so this runs for real -- dry_run=False --
            # while the mount-writable and fraction guards inside still apply. The size-based
            # plan has just evaluated safety, so hand it over rather than walk the tree twice.
            # Snapshot notifications already present: this full-library query subsumes
            # them. Notifications arriving while it runs are left pending because they
            # may have committed after the query took its view of the database.
            covered_notifications = set(self._pending_idle_recordings)
            idle = await plan_idle(session, plan.safety)
            await run_retention(session, idle, dry_run=False, trigger="idle-cleanup")
            # Footage of a car that never moved, which the static rule above cannot touch
            # because a parked car sees traffic. Same self-authorising shape, same safety
            # report, and it runs here rather than on its own timer so that "on every
            # restart" comes free: this task's first run is scheduled for immediately.
            parked = await plan_parked(session, plan.safety)
            await run_retention(session, parked, dry_run=False, trigger="parked-cleanup")
            self._pending_idle_recordings.difference_update(covered_notifications)
        self._idle_cleanup_finished()

    async def _run_post_process_idle_cleanup(self, recording_ids: tuple[int, ...]) -> None:
        """Delete only the bounded group of recordings whose analysis just settled."""
        async with session_scope() as session:
            idle = await plan_idle(session, recording_ids=recording_ids)
            await run_retention(
                session,
                idle,
                dry_run=False,
                trigger="post-process-idle-cleanup",
            )

    async def _run_due_post_process_idle_cleanup(self, now: float | None = None) -> bool:
        """Run one due batch. Returns whether a cleanup attempt was made."""
        moment = time.monotonic() if now is None else now
        due = self._post_process_idle_due_at
        if due is None or moment < due or not self._pending_idle_recordings:
            return False
        if self._defer_for_backup("post-process-idle", moment):
            return False

        recording_ids = tuple(sorted(self._pending_idle_recordings))[:_POST_PROCESS_IDLE_BATCH_SIZE]
        self._pending_idle_recordings.difference_update(recording_ids)
        self._post_process_idle_due_at = None
        try:
            await self._run_post_process_idle_cleanup(recording_ids)
        except asyncio.CancelledError:
            # A normal service stop can interrupt the safety walk before it has acted.
            # Keep the notification batch for an in-process scheduler restart. A process
            # restart still has the periodic full pass, and a partially completed retry is
            # safe because the database and filesystem guards are re-evaluated.
            self._restore_pending_idle(recording_ids)
            raise
        except Exception:
            # A failed mount or database attempt must not turn into a tight retry loop.
            # Put the bounded batch back; the cooldown below delays it, and the periodic
            # full-library pass remains a second route to the same recordings.
            self._restore_pending_idle(recording_ids)
            raise
        finally:
            self._idle_cleanup_finished()
        return True

    def request_idle_cleanup(self, recording_id: int) -> bool:
        """Coalesce one successful analysis into a scheduler-owned cleanup batch."""
        if (
            not self._running
            or recording_id <= 0
            or not bool(get_settings_service().get_nowait("storage.delete_idle"))
        ):
            return False
        if recording_id in self._pending_idle_recordings:
            return True
        if len(self._pending_idle_recordings) >= _POST_PROCESS_IDLE_QUEUE_LIMIT:
            if not self._idle_cleanup_overflow_reported:
                log.warning(
                    "post-processing static cleanup queue reached its safety limit",
                    limit=_POST_PROCESS_IDLE_QUEUE_LIMIT,
                )
                self._idle_cleanup_overflow_reported = True
            return False

        self._pending_idle_recordings.add(recording_id)
        now = time.monotonic()
        due = max(
            now + _POST_PROCESS_IDLE_DEBOUNCE_S,
            self._last_idle_cleanup_at + _POST_PROCESS_IDLE_MIN_INTERVAL_S,
        )
        # Keep the first deadline. Constant arrivals must coalesce, not postpone cleanup
        # forever by moving the debounce window on every worker completion.
        if self._post_process_idle_due_at is None:
            self._post_process_idle_due_at = due
        else:
            self._post_process_idle_due_at = min(self._post_process_idle_due_at, due)
        return True

    def _restore_pending_idle(self, recording_ids: tuple[int, ...]) -> None:
        room = max(0, _POST_PROCESS_IDLE_QUEUE_LIMIT - len(self._pending_idle_recordings))
        self._pending_idle_recordings.update(recording_ids[:room])

    def _idle_cleanup_finished(self) -> None:
        self._backup_deferred.pop("post-process-idle", None)
        self._last_idle_cleanup_at = time.monotonic()
        if not self._pending_idle_recordings:
            self._post_process_idle_due_at = None
            self._idle_cleanup_overflow_reported = False
            return
        self._post_process_idle_due_at = max(
            self._last_idle_cleanup_at + _POST_PROCESS_IDLE_MIN_INTERVAL_S,
            time.monotonic() + _POST_PROCESS_IDLE_DEBOUNCE_S,
        )

    async def _run_reclaim(self) -> None:
        async with session_scope() as session:
            await queue.reclaim_stale(session)
            # Both halves of the pairing, not just the job.
            #
            # `reclaim_stale` only looks at RUNNING job rows, so it cannot see a recording
            # whose job ended in a state that is not RUNNING -- and cancelling a job is
            # exactly that. `run_stages` commits `state = PROCESSING` before the first
            # stage, the cancelled run returns without writing an outcome, and nothing
            # else demotes the recording: `queue_unprocessed` looks for DISCOVERED and
            # METADATA_EXTRACTED, "reprocess failed" wants FAILED, and this was the only
            # periodic task in the process. Every cancelled analysis therefore orphaned one
            # recording until the next container restart.
            #
            # Safe to run on a timer: the predicate excludes anything holding a queued or
            # running job, so a healthy run in flight is never touched.
            await queue.release_stranded_recordings(session)

    async def _run_prune(self) -> None:
        days = int(get_settings_service().get_nowait("advanced.log_retention_days"))
        async with session_scope() as session:
            await prune_logs(session, days)

    async def _run_db_maintenance(self) -> None:
        from app.db.maintenance import run_maintenance

        days = int(get_settings_service().get_nowait("advanced.job_history_days"))
        async with session_scope() as session:
            await run_maintenance(session, job_history_days=days)

    # -- manual triggers ---------------------------------------------------------------

    async def scan_now(self) -> object:
        return await self._scan_with_followup(trigger="manual")

    async def process_new(self) -> int:
        async with session_scope() as session:
            return await queue_unprocessed(session)

    @property
    def healthy(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def describe(self) -> list[dict[str, object]]:
        descriptions = [task.as_dict() for task in self._tasks]
        for item in descriptions:
            name = str(item["name"])
            if name in self._backup_deferred or (
                name == "scan" and {"ingest-scan", "settling-scan"} & self._backup_deferred.keys()
            ):
                item["deferred_for_backup"] = True
            if item["name"] == "telemetry-ocr-review":
                item["recordings_checked_since_start"] = self._telemetry_review_count
            if item["name"] == "plate-revalidation" and self._plate_sweep:
                item["last_sweep_seconds"] = self._plate_sweep.last_sweep_s
                item["pending_recent"] = len(self._pending_plate_recordings)
            deadlines = [
                value
                for value in (self._settling_scan_due_at, self._ingest_scan_due_at)
                if value is not None
            ]
            if item["name"] == "scan" and deadlines:
                item["seconds_until_next"] = min(
                    item["seconds_until_next"],
                    max(0.0, round(min(deadlines) - time.monotonic(), 1)),
                )
        return descriptions


async def _flag(key: str) -> bool:
    return bool(get_settings_service().get_nowait(key))


async def _fixed(value):
    return value


_scheduler: Scheduler | None = None


#: The one task that belongs to the web process when analysis runs in a worker of its own.
WEB_TASKS = frozenset({"map-snapshots"})


def _runs_here(name: str) -> bool:
    if roles.role() == roles.WEB:
        return name in WEB_TASKS
    if roles.role() == roles.WORKER:
        return name not in WEB_TASKS
    return True


def _merge_paths(
    existing: frozenset[str], arrivals: list[str] | frozenset[str] | None
) -> frozenset[str] | None:
    """Unknown, oversized or legacy notifications request an ordinary full scan."""
    if not arrivals or len(arrivals) > _MAX_INGEST_PATHS:
        return None
    if any(not isinstance(name, str) or len(name) > 128 for name in arrivals):
        return None
    merged = existing.union(arrivals)
    return merged if len(merged) <= _MAX_INGEST_PATHS else None


def request_ingest_scan(paths: list[str] | None = None) -> bool:
    """Notify an already-running scheduler; startup's normal scan covers offline arrivals.

    The ingest runs in the web process. When the scheduler that scans is in the worker,
    the request is filed for it there.
    """
    if roles.role() == roles.WEB:
        paths_to_send = _merge_paths(frozenset(), paths)
        shared_state.notify(
            "request_ingest_scan", {"paths": sorted(paths_to_send)} if paths_to_send else {}
        )
        return True
    return _scheduler.request_ingest_scan(paths) if _scheduler is not None else False


def get_scheduler() -> Scheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = Scheduler()
    return _scheduler
