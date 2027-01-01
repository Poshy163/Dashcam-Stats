"""The worker pool.

Concurrency follows ``processing.max_workers`` and resizes **live** — changing it in the
UI must take effect without a restart, which is an explicit product requirement. Each
worker owns its own database session; SQLite in WAL mode handles one writer and many
readers, and jobs are short enough that write contention stays negligible.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import event, update

from app.core import roles
from app.core.logging import get_logger, log_context
from app.core.settings_service import get_settings_service
from app.damaged_policy import apply_damaged_policy
from app.db.models import (
    JobKind,
    JobState,
    ProcessingJob,
    Recording,
    RecordingState,
    StageState,
    utcnow,
)
from app.db.retry import is_locked_error
from app.db.session import session_scope
from app.hardware.detect import detect_hardware_async
from app.pipeline.devices import device_summary
from app.pipeline.orchestrator import PublicationAborted, RunReport, pending_stages, run_stages
from app.pipeline.stages import StageError, StageResult, ensure_thumbnail
from app.workers import queue

log = get_logger(__name__)


def _request_idle_cleanup(recording_id: int) -> None:
    """Notify the scheduler after the successful outcome transaction has committed.

    Imported lazily to keep the existing workers -> queue -> scheduler module graph from
    becoming a startup cycle. The scheduler is the sole cleanup owner; a worker never
    plans or deletes footage itself.
    """
    from app.workers.scheduler import get_scheduler

    if roles.is_cpu_assist():
        from app.core import shared_state

        shared_state.notify("request_plate_check", {"recording_id": recording_id})
        return
    scheduler = get_scheduler()
    scheduler.request_idle_cleanup(recording_id)
    scheduler.request_plate_check(recording_id)


#: How often a running job reports progress. Frequent enough for a live UI, rare enough
#: that the writes are invisible next to the decoding work.
_HEARTBEAT_INTERVAL_S = 3.0

#: Idle poll interval. The queue is not latency-critical — new work arrives from a scan.
_IDLE_SLEEP_S = 2.0

#: Attempts at recording a finished job's outcome, and the pause between them.
#:
#: Losing this write throws away the entire run: the row stays RUNNING with no worker, is
#: reclaimed five minutes later, and the recording is decoded again from the first frame.
#: Retrying is cheap and the work it protects is not.
_FINISH_ATTEMPTS = 4
_FINISH_RETRY_S = 3.0

#: Consecutive heartbeat failures before saying so at a level anyone will see. One is a
#: blip; a run of them means the job is on its way to being reclaimed.
_HEARTBEAT_WARN_AFTER = 3

#: How long an abort waits for the runs it interrupted to actually stop.
#:
#: Cancelling an asyncio task only takes effect at its next await, and a stage inside a
#: model or an ffmpeg read reaches one within a frame or two -- not instantly, but quickly.
#: The wait matters because the caller is about to queue replacement work: returning early
#: would let a new job for a recording start while the old run was still writing that same
#: recording's rows, which is the one thing the claim's ``NOT EXISTS`` guard exists to
#: prevent and which it cannot see once the old job has been cancelled out from under it.
_ABORT_GRACE_S = 20.0


class ProcessingStillRunningError(TimeoutError):
    """An interrupted run has not confirmed it stopped writing its recording."""


@dataclass(slots=True)
class ActiveJob:
    job_id: int
    recording_id: int | None
    filename: str
    stage: str = "starting"
    progress: float = 0.0
    started_at: float = field(default_factory=time.monotonic)
    speed_realtime: float | None = None
    decoder: str | None = None
    inference_device: str | None = None
    #: Set once the job has been cancelled in the database, so the run can be stopped.
    cancelled: bool = False
    attempt_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "recording_id": self.recording_id,
            "filename": self.filename,
            "stage": self.stage,
            "progress": round(self.progress, 3),
            "elapsed_s": round(time.monotonic() - self.started_at, 1),
            "speed_realtime": self.speed_realtime,
            "decoder": self.decoder,
            "inference_device": self.inference_device,
        }


class LostAttempt(PublicationAborted):
    """This run is no longer authorised to publish results."""


class SourceUnavailable(PublicationAborted):
    """The share is unavailable or the scanner has seen a different generation."""


def guard_publication(session, active: ActiveJob, recording: Recording) -> None:
    """Fence every stage transaction, including intermediate and final commits.

    The conditional write takes the job lock only at publication, never over a decode.
    A failed guard aborts the transaction, including flushed child rows. A reclaim that
    races a successful guard must wait for that transaction to finish.
    """
    job_id, attempt_id = active.job_id, active.attempt_id
    rel_path = recording.rel_path
    recording_id, size, mtime, fingerprint = (
        recording.id,
        recording.size_bytes,
        recording.mtime_ns,
        recording.fingerprint,
    )

    @event.listens_for(session.sync_session, "before_commit")
    def verify_attempt(sync_session):
        if sync_session.in_nested_transaction():
            return
        connection = sync_session.connection()
        owned = connection.execute(
            update(ProcessingJob)
            .where(*queue.attempt_conditions(job_id, attempt_id))
            .values(heartbeat_at=utcnow())
        )
        if not owned.rowcount:
            raise LostAttempt
        # A source swap while decoding must roll back the stage just like a reclaim.
        # A worker may itself have hidden or retired this generation after a
        # damage verdict. Ordinary stage writes always require a visible input.
        visible = (
            (Recording.ignored == recording.ignored)
            & (Recording.file_missing == recording.file_missing)
            if sync_session.info.get("damage_transition")
            else queue.available_recording()
        )
        current = connection.execute(
            Recording.__table__.select()
            .with_only_columns(Recording.id)
            .where(
                Recording.id == recording_id,
                visible,
                Recording.rel_path == rel_path,
                Recording.size_bytes == size,
                Recording.mtime_ns == mtime,
                Recording.fingerprint == fingerprint,
            )
            .with_for_update()
        ).first()
        if current is None:
            raise SourceUnavailable

    # The irreversible path checks ownership after all expensive share reads.
    session.info["before_damage_unlink"] = verify_attempt


class WorkerPool:
    """Runs queued jobs, resizing itself when the concurrency setting changes."""

    def __init__(self) -> None:
        self._workers: dict[int, asyncio.Task[None]] = {}
        #: Worker indices asked to stop after their current job, when the concurrency
        #: setting was lowered. See :meth:`_supervise`.
        self._retiring: set[int] = set()
        #: Worker indices currently inside a run, so the shrink above can tell which ones
        #: are safe to cancel outright.
        self._busy: set[int] = set()
        self._active: dict[int, ActiveJob] = {}
        #: The in-flight run for each job, so a cancellation can interrupt it.
        self._work: dict[int, asyncio.Task] = {}
        #: Owners include hardware discovery, outcome writes and heartbeat cleanup, which
        #: can outlive the processing child. A reset must wait for the complete run.
        self._runs: dict[int, asyncio.Task] = {}
        self._reset_lock = asyncio.Lock()
        self._running = False
        self._supervisor: asyncio.Task[None] | None = None
        self._pool_id = uuid.uuid4().hex[:8]

    # -- lifecycle ---------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def reset_barrier(self):
        """Serialize queue resets with claims/registration and outcome transactions."""
        async with self._reset_lock:
            yield

    async def start(self) -> None:
        if self._running:
            return
        self._running = True

        # Anything left RUNNING belongs to a previous process that did not shut down
        # cleanly; reclaim it before taking new work. Both halves: the job, and the
        # recording that the job was halfway through, which nothing else puts right.
        async with session_scope() as session:
            await queue.reclaim_interrupted(session, roles.worker_profile())
            await queue.release_stranded_recordings(session)
            await queue.reconcile_legacy_contention_failures(session)
            await queue.reconcile_misclassified_probe_crashes(session)
            await queue.reconcile_media_failure_hides(session)

        # No settings subscription. The supervisor already reads `processing.max_workers`
        # on every heartbeat, which is what actually resizes the pool; the subscription that
        # used to sit here registered a callback that did nothing, behind a `hasattr` guard
        # against a method on our own settings service.
        self._supervisor = asyncio.create_task(self._supervise(), name="worker-supervisor")
        log.info("worker pool started", pool=self._pool_id)

    async def stop(self) -> None:
        self._running = False
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None

        for task in list(self._workers.values()):
            task.cancel()
        for task in list(self._workers.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._workers.clear()

        # Hand back anything still in flight so the next start picks it up immediately
        # rather than waiting for the heartbeat timeout.
        async with session_scope() as session:
            await queue.reclaim_interrupted(session, roles.worker_profile())
        log.info("worker pool stopped", pool=self._pool_id)

    async def _supervise(self) -> None:
        """Keep the number of workers matching the setting."""
        while self._running:
            try:
                desired = await _desired_workers()
                desired = max(1, min(16, desired))

                for index in list(self._workers):
                    if self._workers[index].done():
                        self._workers.pop(index, None)
                        self._retiring.discard(index)
                        self._busy.discard(index)

                while len(self._workers) - len(self._retiring) < desired:
                    # Prefer un-retiring one that has not stopped yet over starting a new
                    # task: the setting going down and straight back up is common while
                    # somebody is tuning it.
                    revived = next(iter(sorted(self._retiring)), None)
                    if revived is not None:
                        self._retiring.discard(revived)
                        continue
                    index = next(i for i in range(desired + 1) if i not in self._workers)
                    self._workers[index] = asyncio.create_task(
                        self._worker(index), name=f"worker-{index}"
                    )

                # Retired, not cancelled, when the worker is in the middle of something.
                #
                # Cancelling a busy worker unwinds through `_run_job_inner` with
                # `active.cancelled` False, so the run re-raises rather than recording an
                # outcome: the job row stays RUNNING with a dead heartbeat, shows as a
                # phantom running job for the whole reclaim timeout, and is then requeued by
                # `reclaim_stale` -- which, unlike `reclaim_interrupted`, does not refund the
                # attempt. Lowering the worker count in the UI therefore cost a retry
                # attempt and a full re-decode of whatever was in flight.
                while len(self._workers) - len(self._retiring) > desired:
                    index = max(i for i in self._workers if i not in self._retiring)
                    task = self._workers[index]
                    if index in self._busy:
                        self._retiring.add(index)
                        log.info("worker will stop after its current job", worker=index)
                    else:
                        self._workers.pop(index, None)
                        task.cancel()

            except Exception as exc:
                log.warning("worker supervisor error", error=str(exc))

            await asyncio.sleep(2.0)

    # -- the work ----------------------------------------------------------------------

    async def _worker(self, index: int) -> None:
        # Prefixed with the pool's profile so each pool reclaims only its own jobs.
        worker_id = f"{roles.worker_profile()}:{self._pool_id}-{os.getpid()}-{index}"
        while self._running and index not in self._retiring:
            try:
                job = None
                # Busy from the moment the claim starts, not from when it has committed.
                #
                # The shrink decides on this flag, and between `claim_next` flipping a row
                # to RUNNING and this worker reaching `_run_job` there are several awaits --
                # a `session.get`, the session's own commit. A cancellation landing in that
                # window kills a worker that already owns a RUNNING job, which is exactly
                # the outcome retiring was introduced to prevent.
                self._busy.add(index)
                async with self.reset_barrier():
                    async with session_scope() as session:
                        job = await queue.claim_next(
                            session,
                            worker_id,
                            active_recording_ids=tuple(
                                active.recording_id
                                for active in self._active.values()
                                if active.recording_id is not None
                            ),
                        )
                        if job is not None:
                            # Materialise what we need before the session closes.
                            recording = (
                                await session.get(Recording, job.recording_id)
                                if job.recording_id
                                else None
                            )
                            job_id = job.id
                            recording_id = job.recording_id
                            kind = job.kind
                            stages = list(job.stages) if job.stages else None
                            filename = recording.filename if recording else f"job {job.id}"
                    if job is not None:
                        # Register before releasing the barrier: reset cannot cancel a
                        # committed claim while its owner is still invisible to abort.
                        active = ActiveJob(
                            job_id, recording_id, filename, attempt_id=job.attempt_id
                        )
                        self._active[job_id] = active
                        run = asyncio.create_task(
                            self._run_job(job_id, recording_id, kind, stages, filename)
                        )
                        self._runs[job_id] = run

                if job is None:
                    self._busy.discard(index)
                    await asyncio.sleep(_IDLE_SLEEP_S)
                    continue

                try:
                    await run
                except asyncio.CancelledError:
                    # Reset cancels the owned run, not this reusable worker. A real pool
                    # shutdown still cancels the worker itself and must propagate.
                    if not active.cancelled or asyncio.current_task().cancelling():
                        raise
                finally:
                    self._active.pop(job_id, None)
                    self._runs.pop(job_id, None)
                    self._busy.discard(index)

            except asyncio.CancelledError:
                self._busy.discard(index)
                raise
            except Exception as exc:
                # A worker must never die on an unexpected error, or the pool silently
                # shrinks and processing stops with no visible cause.
                self._busy.discard(index)
                log.exception("worker loop error", worker=worker_id, error=str(exc))
                await asyncio.sleep(_IDLE_SLEEP_S)

    @staticmethod
    def _decoder_from(report) -> str | None:
        """Summarise the decoder actually used, preferring any software fallback."""
        found: str | None = None
        for stage in report.stages:
            decoder = (stage.stats or {}).get("decoder")
            if decoder == "software":
                return "software"
            if decoder:
                found = str(decoder)
        return found

    async def _run_job(
        self,
        job_id: int,
        recording_id: int | None,
        kind: JobKind,
        stages: list[str] | None,
        filename: str,
    ) -> None:
        # Everything logged from here down carries the job and the recording, including
        # lines raised from inside a thread executor. This is what makes a sighting
        # traceable: the coordinate a stage chose, the job that chose it and the file it
        # came from end up on the same rows of `log_entries`.
        with log_context(recording_id=recording_id, job_id=job_id, file=filename):
            await self._run_job_inner(job_id, recording_id, kind, stages, filename)

    async def _run_job_inner(
        self,
        job_id: int,
        recording_id: int | None,
        kind: JobKind,
        stages: list[str] | None,
        filename: str,
    ) -> None:
        active = self._active.get(job_id) or ActiveJob(job_id, recording_id, filename)
        self._active[job_id] = active
        owner = asyncio.current_task()
        self._runs.setdefault(job_id, owner)

        async def process():
            # Hardware discovery is part of the cancellable run too. No post-claim
            # await may happen before the owner and active recording are registered.
            hardware = await detect_hardware_async()
            active.decoder = None if hardware.vaapi_available else "software"
            if recording_id is None:
                return None
            if kind is JobKind.THUMBNAIL:
                return await self._make_thumbnail(recording_id, active)
            return await self._process(recording_id, stages, active)

        heartbeat_task = asyncio.create_task(self._heartbeat(active))
        try:
            # The run happens in its own task so the heartbeat can stop it. Cancelling is
            # the only way to interrupt work that is inside a model or an ffmpeg read;
            # without it the Cancel button changed a badge and nothing else, and the run
            # then wrote its own result over the top and un-cancelled itself.
            work = asyncio.create_task(process())
            self._work[job_id] = work
            try:
                report = await work
            except asyncio.CancelledError:
                if not active.cancelled:
                    raise
                log.info("job cancelled", job_id=job_id, file=filename)
                return
            except LostAttempt:
                log.info("job ownership changed", job_id=job_id)
                return
            except SourceUnavailable:
                async with session_scope() as session:
                    deferred = await session.execute(
                        update(ProcessingJob)
                        .where(*queue.attempt_conditions(job_id, active.attempt_id))
                        .values(
                            state=JobState.QUEUED,
                            worker_id=None,
                            attempt_id=None,
                            attempts=ProcessingJob.attempts - 1,
                            progress=0.0,
                            stage_current=None,
                            not_before=utcnow() + timedelta(minutes=2),
                            error_message="Waiting for the recording source to settle or return",
                        )
                    )
                    if deferred.rowcount and recording_id is not None:
                        await session.execute(
                            update(Recording)
                            .where(
                                Recording.id == recording_id,
                                Recording.state == RecordingState.PROCESSING,
                                queue.available_recording(),
                            )
                            .values(state=RecordingState.QUEUED)
                        )
                return
            except Exception as exc:
                # An exception that escapes the run has to be recorded as an outcome, not
                # allowed to unwind past `_finish`.
                #
                # `run_stages` catches everything a stage raises, but it is not the only
                # code inside `work`: `apply_damaged_policy`, the final `session.flush()`
                # and `session_scope`'s own commit all run after the last stage and outside
                # that guard. A lock taken at that instant used to propagate to the worker
                # loop, which logged "worker loop error" and moved on -- leaving the row
                # RUNNING with a dead heartbeat, a phantom running job on the Queue page
                # for the whole reclaim timeout, and then a requeue that spends an attempt
                # and decodes the recording again from the first frame. Which is precisely
                # what the `_finish` retry loop exists to prevent, reached through a
                # different door.
                log.exception("processing run raised", job_id=job_id, file=filename)
                await self._finish(
                    job_id,
                    active,
                    fail=f"{type(exc).__name__}: {exc}",
                    transient=is_locked_error(exc),
                )
                return

            if recording_id is None:
                await self._finish(job_id, active, note="no recording attached")
                return
            if report is None:
                await self._finish(
                    job_id, active, fail="recording no longer exists", permanent=True
                )
                return

            await self._finish(job_id, active, report=report)
            log.info(
                "processed recording",
                file=filename,
                ok=report.ok,
                elapsed_s=round(report.elapsed_s, 1),
                realtime=report.realtime_factor,
            )
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
            self._active.pop(job_id, None)
            self._work.pop(job_id, None)
            self._runs.pop(job_id, None)

    async def _make_thumbnail(self, recording_id: int, active: ActiveJob):
        """Run the thumbnail-first pass over one recording. Returns a report, or None.

        Shaped like ``_process`` so the outcome is recorded by the same code: a thumbnail
        job succeeds, retries and fails exactly as an analysis job does, and needs no second
        opinion about what any of those mean.

        Nothing here touches ``recordings.state``. The recording is still queued -- for its
        analysis, which this pass has deliberately not done -- and marking it ``processing``
        for the few seconds a thumbnail takes would report a run that is not happening and
        leave the row stranded if the process died mid-decode.
        """
        started = time.monotonic()
        async with session_scope() as session:
            recording = await session.get(Recording, recording_id)
            if recording is None:
                return None
            if not await queue.source_available(recording):
                raise SourceUnavailable
            guard_publication(session, active, recording)

            active.stage = "thumbnail"
            report = RunReport(recording_id=recording_id)
            try:
                outcome = await ensure_thumbnail(recording)
            except StageError as exc:
                report.ok = False
                report.error = str(exc)
                report.permanent = exc.permanent
                report.transient = exc.transient
            else:
                detail = (
                    "written"
                    if outcome.written
                    else ("already present" if outcome.present else "no usable frame")
                )
                report.stages.append(StageResult("thumbnail", True, detail=detail))
            report.elapsed_s = time.monotonic() - started
            active.progress = 1.0
            await session.flush()
            return report

    async def _process(self, recording_id: int, stages: list[str] | None, active: ActiveJob):
        """Run the stages. Returns the report, or None if the recording has gone."""
        async with session_scope() as session:
            recording = await session.get(Recording, recording_id)
            if recording is None:
                return None
            if not await queue.source_available(recording):
                raise SourceUnavailable
            guard_publication(session, active, recording)

            # A camera can reuse a path while a targeted retry is waiting. The scanner
            # resets every stage for the new generation but the job still names the old
            # subset. Clear it with the first guarded commit so even a mid-run restart
            # resumes the new clip's remaining work rather than the old request.
            if (
                stages
                and recording.fingerprint
                and recording.state in (RecordingState.DISCOVERED, RecordingState.QUEUED)
                and all(
                    state == StageState.PENDING
                    for state in (
                        recording.metadata_state,
                        recording.telemetry_state,
                        recording.detection_state,
                        recording.plate_state,
                    )
                )
            ):
                promoted = await session.execute(
                    update(ProcessingJob)
                    .where(*queue.attempt_conditions(active.job_id, active.attempt_id))
                    .values(stages=None)
                )
                if not promoted.rowcount:
                    raise LostAttempt
                stages = None
            selected = stages or list(pending_stages(recording)) or None

            def on_progress(stage: str, fraction: float) -> None:
                active.stage = stage
                active.progress = fraction

            def on_stage_complete(result) -> None:
                stats = result.stats or {}
                decoder = stats.get("decoder")
                if decoder == "software" or (decoder and active.decoder is None):
                    active.decoder = str(decoder)
                device = stats.get("device")
                if device:
                    active.inference_device = device_summary((active.inference_device, str(device)))

            report = await run_stages(
                session,
                recording,
                selected,
                progress=on_progress,
                stage_complete=on_stage_complete,
            )
            active.speed_realtime = report.realtime_factor
            active.decoder = self._decoder_from(report) or active.decoder

            # Metadata inspection can discover playable-but-damaged footage, while a
            # permanent stage failure identifies an unusable source. Apply the user's
            # policy only after the run has stopped reading the file.
            previous_visibility = recording.ignored, recording.file_missing
            await apply_damaged_policy(session, recording)
            if (recording.ignored, recording.file_missing) != previous_visibility:
                session.info["damage_transition"] = True

            # Flush the recording's own outcome here, in the session that owns it. Left
            # dirty, it was flushed later by the first query of the bookkeeping below --
            # an autoflush that took the write lock at the worst possible moment and
            # failed, taking the finished run down with it.
            await session.flush()
            return report

    async def _finish(
        self,
        job_id: int,
        active: ActiveJob,
        **kwargs,
    ) -> bool:
        # An outcome that read RUNNING before clear must not overwrite CANCELLED later.
        # Serialize the whole transaction with reset; a waiting owner stays abortable.
        async with self.reset_barrier():
            return await self._finish_under_barrier(job_id, active, **kwargs)

    async def _finish_under_barrier(
        self,
        job_id: int,
        active: ActiveJob,
        *,
        report=None,
        fail: str | None = None,
        permanent: bool = False,
        transient: bool = False,
        note: str | None = None,
    ) -> bool:
        """Record how a job ended, in a session of its own, retrying if the write fails.

        Separate from the run on purpose. These few writes are the only durable trace that
        minutes of decoding and inference happened at all, and they used to share both the
        session and the error handling with the work itself -- so a lock held elsewhere
        turned a completed job into a stranded RUNNING row, five idle minutes, a burned
        attempt, and a full reprocess from the first frame.
        """
        last: Exception | None = None
        for attempt in range(_FINISH_ATTEMPTS):
            try:
                completed_analysis_id: int | None = None
                async with session_scope() as session:
                    if not await queue.lock_attempt(session, job_id, active.attempt_id):
                        log.info("job cancelled or reclaimed before outcome", job_id=job_id)
                        return False
                    job = await session.get(ProcessingJob, job_id)
                    if fail is not None:
                        await queue.fail(
                            session, job, fail, permanent=permanent, transient=transient
                        )
                    elif report is not None and not report.ok:
                        await queue.fail(
                            session,
                            job,
                            report.error or "processing failed",
                            permanent=report.permanent,
                            transient=report.transient,
                        )
                        if report.retry_summary_only:
                            # All earlier stages committed. Keep their output across
                            # worker restarts even for an explicitly requested full job.
                            job.stages = ["summarise"]
                            recording = await session.get(Recording, job.recording_id)
                            if (
                                recording is not None
                                and recording.state == RecordingState.PROCESSING
                            ):
                                if job.state == JobState.QUEUED:
                                    recording.state = RecordingState.QUEUED
                                else:
                                    recording.state = RecordingState.FAILED
                                    recording.error_message = report.error
                                    recording.error_count += 1
                                    recording.last_error_at = utcnow()
                    else:
                        await queue.complete(
                            session,
                            job,
                            report.as_dict() if report is not None else {"note": note},
                            speed=active.speed_realtime,
                            decoder=active.decoder,
                            device=active.inference_device,
                        )
                        if (
                            report is not None
                            and report.ok
                            and job.recording_id is not None
                            and job.kind in (JobKind.PROCESS, JobKind.REPROCESS)
                        ):
                            completed_analysis_id = job.recording_id
                # The context manager has committed the outcome. Scheduling before this
                # point lets cleanup see a RUNNING job and then loses the only notification.
                if completed_analysis_id is not None:
                    try:
                        _request_idle_cleanup(completed_analysis_id)
                    except Exception as exc:
                        # Cleanup has its six-hour periodic fallback. Its notification is
                        # never allowed to turn an already committed successful job back
                        # into an outcome-write retry (or claim that the outcome was lost).
                        log.warning(
                            "could not schedule post-processing static cleanup",
                            recording_id=completed_analysis_id,
                            error=str(exc),
                        )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last = exc
                if attempt < _FINISH_ATTEMPTS - 1:
                    await asyncio.sleep(_FINISH_RETRY_S * (attempt + 1))

        # Out of attempts. Say so plainly: the row is now stranded RUNNING and will be
        # reclaimed, and this line is the only explanation of why the work was repeated.
        log.error(
            "could not record job outcome; it will be reclaimed and run again",
            job_id=job_id,
            attempts=_FINISH_ATTEMPTS,
            error=str(last),
        )
        return False

    async def _heartbeat(self, active: ActiveJob) -> None:
        """Publish progress, and notice if the job has been cancelled underneath us.

        This is also where a cancellation request is picked up. The pool has no other
        regular tick, and the alternative — polling from inside the stages — would put a
        database read in the middle of every decode loop.
        """
        consecutive_failures = 0
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL_S)
            try:
                async with session_scope() as session:
                    state = await queue.heartbeat(
                        session,
                        active.job_id,
                        attempt_id=active.attempt_id,
                        progress=active.progress,
                        stage=active.stage,
                        speed=active.speed_realtime,
                        decoder=active.decoder,
                        device=active.inference_device,
                        resource=(
                            "waiting_for_vaapi" if active.decoder == "vaapi-waiting" else "running"
                        ),
                    )
                consecutive_failures = 0
                if state != JobState.RUNNING and not active.cancelled:
                    active.cancelled = True
                    task = self._work.get(active.job_id)
                    if task is not None:
                        task.cancel()
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_failures += 1
                # A heartbeat that keeps failing is the only warning before the job is
                # reclaimed and its work thrown away. At debug level nobody ever saw it.
                report = log.warning if consecutive_failures >= _HEARTBEAT_WARN_AFTER else log.debug
                report(
                    "heartbeat failed",
                    job_id=active.job_id,
                    consecutive=consecutive_failures,
                    error=str(exc),
                )

    # -- interruption ------------------------------------------------------------------

    async def abort_active(self) -> int:
        """Stop every run in flight, and wait until they have actually stopped.

        For rebuilding the queue from scratch. Cancelling the job rows alone is not enough
        and is in fact the more dangerous half on its own: the claim refuses to start a
        second job for a recording that is ``RUNNING``, so cancelling the row removes the
        very guard that keeps the replacement job from starting on top of a run still
        decoding, deleting and rewriting that recording's tables.

        The pool itself keeps running. Workers whose job disappears simply find the queue
        empty and idle until the rebuild fills it, which is what should happen -- stopping
        and restarting the pool would reclaim jobs, restart the supervisor and run every
        reconciliation, none of which a queue reset wants.
        """
        interrupted = list(self._active.values())
        if not interrupted:
            return 0

        tasks: list[asyncio.Task] = []
        for job in interrupted:
            # Set before cancelling: this is what tells the run its cancellation was asked
            # for rather than propagating out as an unexplained failure, and what stops it
            # writing an outcome over a queue that has moved on without it.
            job.cancelled = True
            task = self._runs.get(job.job_id) or self._work.get(job.job_id)
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)

        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=_ABORT_GRACE_S)
            if pending:
                log.warning(
                    "some runs did not stop within the abort grace period",
                    still_running=len(pending),
                    grace_s=_ABORT_GRACE_S,
                )
                raise ProcessingStillRunningError(
                    "Processing is still stopping. No replacement jobs were queued. "
                    "Try again shortly."
                )
        log.info("stopped in-flight processing", jobs=len(interrupted))
        return len(interrupted)

    # -- introspection -----------------------------------------------------------------

    def current_jobs(self) -> list[dict[str, object]]:
        return [job.as_dict() for job in self._active.values()]

    @property
    def worker_count(self) -> int:
        return len(self._workers)

    @property
    def healthy(self) -> bool:
        return self._running and bool(self._workers)


async def _desired_workers() -> int:
    """Concurrency for this pool: the CPU assist worker has a setting of its own."""
    settings = get_settings_service()
    if roles.is_cpu_assist():
        return int(settings.get_nowait("processing.cpu_assist_workers"))
    return await settings.max_workers()


_pool: WorkerPool | None = None


def get_worker_pool() -> WorkerPool:
    global _pool
    if _pool is None:
        _pool = WorkerPool()
    return _pool
