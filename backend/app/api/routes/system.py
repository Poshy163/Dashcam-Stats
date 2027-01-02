"""Status, settings, scanning, retention, logs and hardware diagnostics."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import describe_models, is_present
from app.ai.openvino_session import (
    clear_gpu_failure_state,
    read_gpu_failure_marker,
)
from app.api import map_cache
from app.api.deps import PaginationDep, RowIdFilter, SessionDep
from app.api.schemas import (
    DisplaySettingsOut,
    FeatureStatus,
    JourneyOut,
    LogEntryOut,
    Paginated,
    ReprocessAllRequest,
    RetentionPassOut,
    RetentionPlanOut,
    SafetyReportOut,
    SettingCategoryOut,
    SettingsReset,
    SettingsUpdate,
    StatusOut,
    StatusProcessing,
    StatusStorage,
    StatusTotals,
    UnitLogEntryOut,
)
from app.api.visibility import (
    drive_filter,
    journey_has_visible_recording,
    plate_has_visible_observation,
    visible_revision,
)
from app.auth.service import ensure_credential_loaded
from app.config import get_config
from app.core import roles
from app.core.logging import get_logger
from app.core.metrics import get_metrics
from app.core.paths import (
    FOOTAGE_MEASURE_TTL_S,
    PathTraversalError,
    footage_root,
    is_mount_point,
    library_root,
)
from app.core.settings_service import (
    SettingValidationError,
    get_settings_service,
    local_midnight_utc,
)
from app.db.backup import (
    RestoreStorageError,
    RestoreTooLarge,
    RestoreUpload,
    RestoreValidationUnavailable,
    create_download,
    download_snapshot,
    recent_downloads,
)
from app.db.models import (
    JobState,
    Journey,
    LogEntry,
    Plate,
    ProcessingJob,
    Recording,
    RecordingState,
    RetentionRun,
    TelemetryPoint,
    TrackedObject,
    UnitLogEntry,
)
from app.db.session import current_revision, get_session_factory
from app.ingest import carplay_timing, temperature_capture, temperature_history
from app.pipeline.orchestrator import expand_stages
from app.retention import current_usage, evaluate_safety, plan_idle, plan_parked
from app.retention import execute as run_retention
from app.retention import plan as plan_retention
from app.scanner.discovery import Scanner
from app.workers import queue, remote
from app.workers.bulk import targeted_reprocess
from app.workers.worker import ProcessingStillRunningError

log = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["system"])


def _feature_status(settings, totals: StatusTotals) -> list[FeatureStatus]:
    """Why an analysis count is what it is.

    A zero on the dashboard has two completely different meanings and looked identical
    until now. On a real library, "0 vehicles seen" across 674 processed recordings was not
    a finding about quiet roads — the detection weights were fetched from a URL that did
    not exist, every attempt 404'd, and the stage silently produced nothing while the
    recordings were still marked completed. The number was accurate and told the user the
    opposite of the truth.
    """

    def describe(
        key: str, label: str, setting: str, models: tuple[str, ...], results: int
    ) -> FeatureStatus:
        enabled = bool(settings.get_nowait(setting))
        missing = [name for name in models if not is_present(name)]
        if not enabled:
            reason = "Switched off in settings."
        elif missing:
            reason = (
                f"Model{'s' if len(missing) > 1 else ''} not downloaded yet "
                f"({', '.join(missing)}). They are fetched on first use; a failure here "
                "leaves this feature unavailable rather than failing the recording."
            )
        elif results == 0:
            reason = (
                "Ready, but nothing has been analysed with it yet. Recordings processed "
                "before it became available need reprocessing to be included."
            )
        else:
            reason = None
        return FeatureStatus(
            key=key,
            label=label,
            enabled=enabled,
            ready=enabled and not missing,
            blocked_reason=reason,
            results=results,
        )

    detection_model = str(settings.get_nowait("processing.detection_model"))
    return [
        describe(
            "detection",
            "Vehicle detection",
            "processing.detection_enabled",
            (detection_model,),
            totals.tracked_objects,
        ),
        describe(
            "plates",
            "Plate reading",
            "plates.enabled",
            ("plate-detector", "plate-ocr"),
            totals.plates,
        ),
    ]


@dataclass(frozen=True, slots=True)
class _RecordingRollup:
    """What ``/api/status`` reads from ``recordings``."""

    states: dict[str, int]
    recordings: int
    duration_s: float
    #: Which recordings currently publish telemetry / detections, and the newest
    #: ``processed_at``. See :func:`_recording_rollup` for why these three.
    telemetry_stamp: tuple
    detection_stamp: tuple


async def _recording_rollup(session: AsyncSession) -> _RecordingRollup:
    """Everything the dashboard needs from ``recordings``, in one pass over it.

    This used to be six statements, each walking the table: the visible count, the total
    duration, the per-state counts, and one more inside each of the two cache fingerprints.
    A recording row carries its whole ffprobe document, so the table is larger than the
    page cache and every one of those walks reads it again from the top -- every ten
    seconds, for as long as a dashboard is open, competing with the workers for the same
    file. They all filter on the same handful of columns, so they are one ``GROUP BY``.

    The last three columns are the recording side of the stamp the two memoised totals are
    kept against. Counting ``telemetry_points`` to decide whether a count of
    ``telemetry_points`` is still good costs as much as the count; what is needed is only
    something that moves whenever that count could:

    * a row is added -- the newest id in the table rises (read separately, and free: it
      is the end of the primary key);
    * a recording starts or stops being visible -- how many are, and the sum of their
      ids. Both, because a count alone cannot tell one being hidden from another being
      restored, and a sum alone cannot tell one going from two others with the same total
      arriving;
    * a recording's rows are replaced by fewer -- nothing above need move, but that is a
      reprocess, and a reprocess ends by stamping ``processed_at``.
    """

    def tally(condition, value=1):
        return func.coalesce(func.sum(case((condition, value), else_=0)), 0)

    publishes_telemetry = visible_revision(Recording.telemetry_revision)
    publishes_detection = visible_revision(Recording.detection_revision)
    rows = (
        await session.execute(
            select(
                Recording.state,
                func.count(Recording.id),
                tally(Recording.file_missing.is_(False)),
                func.coalesce(func.sum(Recording.duration_s), 0.0),
                tally(publishes_telemetry),
                tally(publishes_telemetry, Recording.id),
                tally(publishes_detection),
                tally(publishes_detection, Recording.id),
                func.max(Recording.processed_at),
            )
            .where(Recording.ignored.is_(False))
            .group_by(Recording.state)
        )
    ).all()
    newest_processed = max((row[8] for row in rows if row[8] is not None), default=None)
    return _RecordingRollup(
        states={row[0].value: int(row[1]) for row in rows},
        recordings=sum(int(row[2]) for row in rows),
        duration_s=sum(float(row[3] or 0.0) for row in rows),
        telemetry_stamp=(
            sum(int(row[4]) for row in rows),
            sum(int(row[5]) for row in rows),
            newest_processed,
        ),
        detection_stamp=(
            sum(int(row[6]) for row in rows),
            sum(int(row[7]) for row in rows),
            newest_processed,
        ),
    )


@router.get("/activity")
async def live_activity(session: SessionDep) -> dict:
    """Cheap navigation status, independent of the library rollups and footprint scan."""
    from app.ingest.status import get_status as get_ingest_status
    from app.media.hevc_archive import activity

    # A stale worker may leave in-flight rows behind. Do not report them as live.
    reporting = remote.pool_status()["healthy"] and remote.scheduler_healthy()
    return {
        "worker_available": reporting,
        "backup": get_ingest_status().activity(),
        "archive": await activity(session) if reporting else None,
    }


def _volume_space(require_mount: bool) -> tuple[int | None, int | None]:
    """Read the filesystem containing the selected library. Never probe by writing."""
    try:
        root = library_root()
        if require_mount and not (is_mount_point(footage_root()) or is_mount_point(root)):
            return None, None
        usage = shutil.disk_usage(root)
        return usage.free, usage.total
    except (OSError, PathTraversalError, RuntimeError):
        return None, None


class _OverviewCache:
    """One result and one task per application database, owned by the web event loop."""

    def __init__(self, factory):
        self.factory = factory
        self.task: asyncio.Task | None = None
        self.last: StatusOut | None = None
        self.as_of: datetime | None = None
        self.failed = False
        self.next_refresh = 0.0
        self.costs: dict[str, float] = {}

    async def _refresh(self):
        timings: dict[str, float] = {}
        try:
            # Never borrow the requesting session. A client can leave before this finishes.
            async with self.factory() as session:
                result = await _library_status(session, timings, background=True)
            self.last = result
            self.costs = timings
            self.as_of = datetime.now(UTC)
            self.failed = False
        except Exception:
            self.failed = True
            log.exception("overview refresh failed")
        finally:
            self.next_refresh = time.monotonic() + 8
            self.task = None

    def request(self):
        if self.task is None and time.monotonic() >= self.next_refresh:
            self.task = asyncio.create_task(self._refresh(), name="overview-refresh")


_overview: _OverviewCache | None = None


async def stop_overview() -> None:
    global _overview
    previous, _overview = _overview, None
    if previous is not None and (task := previous.task) is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _storage_status(used: int, limit: int) -> StatusStorage:
    settings = get_settings_service()
    free, total = await asyncio.to_thread(
        _volume_space, bool(settings.get_nowait("storage.require_mountpoint"))
    )
    return StatusStorage(
        volume_free_bytes=free,
        volume_total_bytes=total,
        reserve_bytes=int(float(settings.get_nowait("ingest.min_free_gb")) * 1e9),
        limit_bytes=limit,
        used_bytes=used,
        deletion_enabled=bool(settings.get_nowait("storage.enable_deletion")),
        cleanup_enabled=bool(settings.get_nowait("storage.cleanup_enabled")),
        idle_delete_enabled=bool(settings.get_nowait("storage.delete_idle")),
        parked_delete_enabled=bool(settings.get_nowait("storage.delete_parked_journeys")),
        footage_writable=None,
    )


@router.get("/overview")
async def overview(response: Response) -> dict:
    """Serve live space and health immediately, even on the first library scan."""
    global _overview
    factory = get_session_factory()
    if _overview is None or _overview.factory is not factory:
        _overview = _OverviewCache(factory)
    cache = _overview
    cache.request()
    response.headers["Cache-Control"] = "private, no-store"
    # Only the measured library footprint comes from the snapshot. Check the
    # reserve, mount, cleanup switches and configured limit again on every poll.
    settings = get_settings_service()
    limit = int(settings.get_nowait("storage.max_footage_gb")) * 1024**3
    storage = await _storage_status(0, limit)
    snapshot = cache.last
    if snapshot is not None:
        storage.used_bytes = snapshot.totals.footage_bytes
        snapshot = snapshot.model_copy(update={"storage": storage})
    return {
        "snapshot": snapshot,
        "as_of": cache.as_of,
        "refreshing": cache.task is not None,
        "refresh_failed": cache.failed,
        "timings_ms": cache.costs,
        "volume_free_bytes": storage.volume_free_bytes,
        "volume_total_bytes": storage.volume_total_bytes,
        "reserve_bytes": storage.reserve_bytes,
        "worker_available": remote.pool_status()["healthy"] and remote.scheduler_healthy(),
    }


@router.get("/status", response_model=StatusOut)
async def get_status(session: SessionDep):
    """Existing clients and explicit reads still get synchronous, up-to-date results."""
    return await _library_status(session, {})


async def _library_status(
    session: AsyncSession, timings: dict[str, float], *, background: bool = False
) -> StatusOut:
    previous = time.perf_counter()

    def measured(name, value):
        nonlocal previous
        now = time.perf_counter()
        timings[name] = round((now - previous) * 1000, 2)
        previous = now
        return value

    async def count_telemetry() -> int:
        return int(
            (
                await session.execute(
                    select(func.count(TelemetryPoint.id))
                    .join(Recording, Recording.id == TelemetryPoint.recording_id)
                    .where(visible_revision(Recording.telemetry_revision))
                )
            ).scalar()
            or 0
        )

    async def count_tracked_objects() -> int:
        return int(
            (
                await session.execute(
                    select(func.count(TrackedObject.id))
                    .join(Recording, Recording.id == TrackedObject.recording_id)
                    .where(visible_revision(Recording.detection_revision))
                )
            ).scalar()
            or 0
        )

    rollup = measured("recordings", await _recording_rollup(session))
    newest_point, newest_track, waiting_replacements = (
        await session.execute(
            select(
                select(func.max(TelemetryPoint.id)).scalar_subquery(),
                select(func.max(TrackedObject.id)).scalar_subquery(),
                # A queued reanalysis keeps its published recording COMPLETED until
                # the worker verifies the input. Count that pending work once.
                select(func.count(ProcessingJob.recording_id.distinct()))
                .join(Recording, Recording.id == ProcessingJob.recording_id)
                .where(
                    ProcessingJob.state == JobState.QUEUED,
                    Recording.state == RecordingState.COMPLETED,
                    queue.available_recording(),
                )
                .scalar_subquery(),
            )
        )
    ).one()

    measured("fingerprints", None)
    totals = StatusTotals(
        recordings=rollup.recordings,
        # Drives, not journeys. The parked sessions are hidden from the list beside this
        # tile, and a count that included them would disagree with what the page shows.
        journeys=measured(
            "journeys",
            int(
                (
                    await session.execute(
                        select(func.count(Journey.id)).where(
                            journey_has_visible_recording(), drive_filter()
                        )
                    )
                ).scalar()
                or 0
            ),
        ),
        # The two million-row joins are memoised against what they are counted from.
        telemetry_points=measured(
            "telemetry_points",
            await map_cache.cached_for(
                ("status", "telemetry_points"),
                (newest_point, *rollup.telemetry_stamp),
                count_telemetry,
            ),
        ),
        tracked_objects=measured(
            "tracked_objects",
            await map_cache.cached_for(
                ("status", "tracked_objects"),
                (newest_track, *rollup.detection_stamp),
                count_tracked_objects,
            ),
        ),
        # Plates with a sighting in a visible recording. Asked plate by plate, because the
        # first visible sighting settles it: the join this replaces visited every
        # observation in the library and then threw all but one per plate away. Not
        # memoised -- a plate merge moves it and is in no stamp -- and it no longer needs
        # to be.
        plates=measured(
            "plates",
            int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(Plate)
                        .where(plate_has_visible_observation())
                    )
                ).scalar()
                or 0
            ),
        ),
        duration_s=rollup.duration_s,
    )

    # Cached, because the dashboard polls this every ten seconds and the walk behind it is
    # one stat per file over a network share. See ``FOOTAGE_MEASURE_TTL_S``.
    used, files, limit = await current_usage(session, max_age_s=FOOTAGE_MEASURE_TTL_S)
    measured("footprint", None)
    totals.footage_bytes = used
    totals.footage_files = files

    counts = rollup.states

    since = datetime.now(UTC) - timedelta(hours=1)
    processed_last_hour = int(
        (
            await session.execute(
                select(func.count(Recording.id)).where(
                    Recording.processed_at >= since, Recording.ignored.is_(False)
                )
            )
        ).scalar()
        or 0
    )

    # "Today" is the user's day, not UTC's.
    #
    # UTC midnight is 09:30 in Adelaide, so counting from it filed the whole morning's
    # driving as "not today" and pulled in the previous night's late drives instead. On
    # 2026-08-08 the tile read 28 when 50 recordings were made that day. The pipeline
    # already localises every OSD timestamp with this same setting.
    midnight = local_midnight_utc()
    processing = StatusProcessing(
        completed=counts.get("completed", 0),
        pending=counts.get("discovered", 0)
        + counts.get("metadata_extracted", 0)
        + counts.get("queued", 0)
        + waiting_replacements,
        processing=counts.get("processing", 0),
        failed=counts.get("failed", 0),
        invalid=counts.get("invalid", 0),
        settling=counts.get("settling", 0),
        recordings_today=int(
            (
                await session.execute(
                    select(func.count(Recording.id)).where(
                        Recording.started_at >= midnight, Recording.ignored.is_(False)
                    )
                )
            ).scalar()
            or 0
        ),
        throughput_per_hour=float(processed_last_hour) if processed_last_hour else None,
    )

    settings = get_settings_service()
    measured("processing", processing)
    # Overview refreshes read free space separately on every request.
    storage = (
        StatusStorage(used_bytes=used, limit_bytes=limit)
        if background
        else await _storage_status(used, limit)
    )

    # "Latest run telemetry" means the last time the car was driven. Without the filter
    # this panel showed whatever had been recorded most recently, which for a car that
    # spends most of its life parked is almost always a parked session: nineteen minutes,
    # forty-seven metres, zero average, and the last real drive nowhere on the page.
    latest = (
        await session.execute(
            select(Journey)
            .where(journey_has_visible_recording(), drive_filter())
            .order_by(Journey.started_at.desc(), Journey.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    measured("latest_journey", None)
    # Probed by whichever process runs analysis; in the `web` role, read from the worker's
    # heartbeat rather than probed again here (app.workers.remote).
    hardware_dict = await remote.hardware()
    hardware_dict["inference"]["backend_name"] = remote.runtime().get("using")
    # What the two consumers of the iGPU are actually doing, as opposed to what the chip
    # can do. "Decoder: software" beside a working VAAPI device is the intended state
    # whenever inference holds the GPU, and this is what says so.
    hardware_dict["policy"] = remote.media_policy()

    return StatusOut(
        totals=totals,
        processing=processing,
        storage=storage,
        latest_journey=JourneyOut.model_validate(latest) if latest else None,
        hardware=hardware_dict,
        features=_feature_status(settings, totals),
        version=get_config().version,
        timezone=str(settings.get_nowait("general.timezone")),
    )


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------


@router.get("/settings", response_model=list[SettingCategoryOut])
async def get_settings():
    return get_settings_service().describe_settings()


@router.get("/settings/display", response_model=DisplaySettingsOut)
async def display_settings() -> DisplaySettingsOut:
    """Presentation settings shared by the application shell and map views."""
    settings = get_settings_service()
    return DisplaySettingsOut(
        timezone=settings.get_nowait("general.timezone"),
        tile_url=settings.get_nowait("maps.tile_url"),
        attribution=settings.get_nowait("maps.attribution"),
        max_zoom=settings.get_nowait("maps.max_zoom"),
    )


@router.put("/settings", response_model=list[SettingCategoryOut])
async def update_settings(body: SettingsUpdate):
    # `security.require_login` is refused without an account, by a cross-field rule inside
    # the settings service rather than by a check here. All this has to do is make sure the
    # process knows whether an account exists before that rule is consulted.
    await ensure_credential_loaded()
    try:
        await get_settings_service().set_many(body.values)
    except SettingValidationError as exc:
        # Surface which key was rejected so the UI can mark that field rather than
        # showing a generic failure.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return get_settings_service().describe_settings()


@router.post("/settings/reset", response_model=list[SettingCategoryOut])
async def reset_settings(body: SettingsReset):
    try:
        await get_settings_service().reset_many(body.keys)
    except SettingValidationError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return get_settings_service().describe_settings()


# --------------------------------------------------------------------------------------
# Scanning
# --------------------------------------------------------------------------------------


@router.post("/scan")
async def scan_now():
    already = HTTPException(
        status.HTTP_409_CONFLICT,
        "A scan is already running. Its results will appear when it finishes.",
    )
    try:
        return await remote.scan_now()
    except Scanner.AlreadyScanning:
        # 409 rather than a wait: the caller asked for a scan and one is happening, which is
        # a different answer from "here is your scan" and a much better one than a request
        # that hangs for the length of somebody else's walk of a network share.
        raise already from None
    except remote.RemoteCommandError as exc:
        if exc.error_type == Scanner.AlreadyScanning.__name__:
            raise already from None
        raise


@router.post("/process")
async def process_new():
    return {"queued": await remote.process_new()}


@router.post("/reprocess")
async def reprocess_all(body: ReprocessAllRequest, session: SessionDep):
    """Rebuild the queue from the footage, or requeue a targeted subset of it.

    Needed whenever a processing change invalidates earlier results -- a decoder fix, a
    new model, a corrected overlay region. Per-recording reprocessing does not scale to a
    library of hundreds of files, and re-running only the stages that changed is far
    cheaper than re-running everything.

    **Three different requests share this endpoint, and only one of them resets anything.**
    "Reprocess all footage" means start again: the queue is emptied, the runs in flight are
    stopped, the counters begin from zero, missing thumbnails are made first and the
    analysis then works through the library oldest first. See ``app.workers.reset``.

    "Failed only" and "outdated only" are targeted repairs of a queue the user wants to
    keep. Wiping it to service them would throw away the waiting work they were not asking
    about, so they still add rather than replace, and are queued below new footage so a
    bulk rerun never starves the scanner.
    """
    if not body.only_failed and not body.only_outdated:
        try:
            summary = await remote.reset_and_rebuild(session, stages=body.stages)
        except ProcessingStillRunningError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except remote.RemoteCommandError as exc:
            if exc.error_type == ProcessingStillRunningError.__name__:
                raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
            raise
        return {
            **summary,
            "reset": True,
            "stages": list(expand_stages(list(summary["stages"]))),
            # An operator's pause outlives a reset -- it is a decision about the machine,
            # not state belonging to a run -- so the rebuilt queue may be sitting still on
            # purpose. Said here rather than left to be discovered.
            "paused": queue.is_paused(),
        }

    return await targeted_reprocess(
        session, stages=body.stages, only_failed=body.only_failed, only_outdated=body.only_outdated
    )


@router.post("/reprocess/preview")
async def preview_reprocess(body: ReprocessAllRequest, session: SessionDep):
    """A separate read-only route keeps older servers from mistaking a preview for a run."""
    if not (body.only_failed or body.only_outdated):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Select a targeted repair.")
    return await targeted_reprocess(
        session,
        stages=body.stages,
        only_failed=body.only_failed,
        only_outdated=body.only_outdated,
        preview=True,
    )


# --------------------------------------------------------------------------------------
# Retention
# --------------------------------------------------------------------------------------


def _plan_out(plan, preview_id, passes) -> RetentionPlanOut:
    return RetentionPlanOut(
        preview_id=preview_id,
        passes=passes,
        bytes_before=plan.bytes_before,
        bytes_limit=plan.bytes_limit,
        bytes_to_free=plan.bytes_to_free,
        would_delete_count=plan.would_delete_count,
        would_free_bytes=plan.would_free_bytes,
        over_limit=plan.over_limit,
        blocked=plan.blocked,
        blocked_reason=plan.blocked_reason,
        deletion_enabled=plan.deletion_enabled,
        candidates=[c.as_dict() for c in plan.candidates],
        skipped=plan.skipped_reasons,
        safety=SafetyReportOut(
            **{
                k: v
                for k, v in (plan.safety.as_dict() if plan.safety else {}).items()
                if k in SafetyReportOut.model_fields
            }
        )
        if plan.safety
        else None,
    )


def _merge_into(plan, other) -> None:
    """Fold a self-authorising pass into the preview the size-based one is building.

    Candidates are deduplicated by recording, because a clip can satisfy more than one rule
    and the preview is a list of files rather than of verdicts. A block on either pass wins:
    hiding a tripped runaway guard behind a clean size-based plan would show a preview that
    looks safe while the real run refuses.
    """
    seen = {c.recording_id for c in plan.candidates}
    for candidate in other.candidates:
        if candidate.recording_id not in seen:
            plan.candidates.append(candidate)
            seen.add(candidate.recording_id)
    if other.blocked and not plan.blocked:
        plan.blocked, plan.blocked_reason = True, other.blocked_reason


@router.get("/retention/hevc")
async def hevc_status(session: SessionDep) -> dict:
    """Read-only backfill totals. Enabling replacement is a separate storage setting."""
    from app.media.hevc_archive import status

    return await status(session)


def _preview_id(plans) -> str:
    """Stable across equivalent evaluations, sensitive to changed rules and generations."""
    settings = get_settings_service().snapshot()
    policy = {
        key: value
        for key, value in settings.items()
        if key.startswith(("storage.", "journeys.")) or key == "general.footage_dir"
    }
    digest = hashlib.sha256(json.dumps(policy, sort_keys=True, default=str).encode())
    for rule, plan in plans.items():
        digest.update(
            json.dumps(
                [
                    rule,
                    plan.deletion_enabled,
                    plan.root,
                    plan.blocked,
                    plan.blocked_reason,
                    plan.safety.writable if plan.safety else False,
                ]
            ).encode()
        )
        for candidate in sorted(plan.candidates, key=lambda c: c.recording_id):
            digest.update(json.dumps(dataclasses.astuple(candidate), default=str).encode())
    return digest.hexdigest()


async def _review_cleanup(session: AsyncSession, *, execute: bool, preview_id: str | None = None):
    size = await plan_retention(session)
    plans = {
        "size": size,
        "idle": await plan_idle(session, size.safety),
        "parked": await plan_parked(session, size.safety),
    }
    token = _preview_id(plans)
    if execute and preview_id != token:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Review a fresh cleanup preview before running these rules."
        )
    combined = dataclasses.replace(size, candidates=list(size.candidates))
    passes = []
    for rule, plan in plans.items():
        if rule != "size":
            _merge_into(combined, plan)
        blocked = plan.blocked or bool(
            plan.deletion_enabled and plan.safety and not plan.safety.writable
        )
        item = RetentionPassOut(
            rule=rule,
            enabled=plan.deletion_enabled,
            candidate_count=plan.would_delete_count,
            candidate_bytes=plan.would_free_bytes,
            dry_run=True,
            blocked=blocked,
            blocked_reason=plan.blocked_reason
            or ("The footage directory is read-only" if blocked else None),
        )
        if execute:
            # Each pass authorises only its own reviewed candidates. An overlap that
            # a preceding pass already removed counts as skipped, never freed twice.
            run = await run_retention(
                session,
                plan,
                dry_run=not plan.deletion_enabled,
                trigger="manual" if rule == "size" else f"{rule}-cleanup",
            )
            item.dry_run = run.dry_run
            item.deleted_count, item.deleted_bytes = run.deleted_count, run.deleted_bytes
            item.failed_count = plan.failed_count
            item.skipped_count = item.candidate_count - item.deleted_count - item.failed_count
            if run.blocked and item.enabled:
                item.blocked, item.blocked_reason = True, run.blocked_reason
        passes.append(item)
    return _plan_out(combined, token, passes)


@router.post("/retention/plan", response_model=RetentionPlanOut)
async def retention_plan(session: SessionDep):
    """Evaluate all three independently authorised passes without touching footage."""
    return await _review_cleanup(session, execute=False)


@router.post("/retention/run", response_model=RetentionPlanOut)
async def retention_run(session: SessionDep, preview_id: str | None = None):
    """Run only the exact cleanup reviewed by the operator."""
    return await _review_cleanup(session, execute=True, preview_id=preview_id)


@router.get("/retention/safety", response_model=SafetyReportOut)
async def retention_safety(session: SessionDep):
    report = await evaluate_safety(session)
    data = report.as_dict()
    return SafetyReportOut(**{k: v for k, v in data.items() if k in SafetyReportOut.model_fields})


@router.get("/retention/history")
async def retention_history(session: SessionDep, page: PaginationDep):
    total = int((await session.execute(select(func.count(RetentionRun.id)))).scalar() or 0)
    rows = (
        (
            await session.execute(
                select(RetentionRun)
                .order_by(RetentionRun.started_at.desc(), RetentionRun.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "trigger": r.trigger,
                "dry_run": r.dry_run,
                "blocked": r.blocked,
                "blocked_reason": r.blocked_reason,
                "candidate_count": r.candidate_count,
                "candidate_bytes": r.candidate_bytes,
                "deleted_count": r.deleted_count,
                "deleted_bytes": r.deleted_bytes,
            }
            for r in rows
        ],
        "total": total,
        "page": page.page,
        "page_size": page.page_size,
        "pages": page.pages(total),
    }


# --------------------------------------------------------------------------------------
# Logs and diagnostics
# --------------------------------------------------------------------------------------


@router.get("/logs", response_model=Paginated[LogEntryOut])
async def list_logs(
    session: SessionDep,
    page: PaginationDep,
    level: str | None = None,
    recording_id: RowIdFilter = None,
    job_id: RowIdFilter = None,
    search: str | None = Query(None),
):
    stmt = select(LogEntry)
    count_stmt = select(func.count(LogEntry.id))
    for condition in (
        (LogEntry.level == level.upper()) if level else None,
        (LogEntry.recording_id == recording_id) if recording_id is not None else None,
        (LogEntry.job_id == job_id) if job_id is not None else None,
        LogEntry.message.ilike(f"%{search}%") if search else None,
    ):
        if condition is not None:
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)

    total = int((await session.execute(count_stmt)).scalar() or 0)
    rows = (
        (
            await session.execute(
                stmt.order_by(LogEntry.ts.desc(), LogEntry.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )

    return Paginated[LogEntryOut](
        items=[LogEntryOut.model_validate(r) for r in rows],
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


@router.get("/unit-logs", response_model=Paginated[UnitLogEntryOut])
async def list_unit_logs(
    session: SessionDep,
    page: PaginationDep,
    level: str | None = None,
    tag: str | None = None,
    search: str | None = Query(None),
):
    """The head unit's own system log: the built-in recorder, the platform, the kernel.

    Separate from ``/api/logs`` (this server's log) and from ``/api/obd/events`` (our
    companion app's structured stream). This is the vendor side, which the firmware ships
    with logging disabled -- see ``app/ingest/unit_logs.py``.
    """
    stmt = select(UnitLogEntry)
    count_stmt = select(func.count(UnitLogEntry.id))
    for condition in (
        (UnitLogEntry.level == level.upper()[:1]) if level else None,
        (UnitLogEntry.tag == tag) if tag else None,
        UnitLogEntry.message.ilike(f"%{search}%") if search else None,
    ):
        if condition is not None:
            stmt = stmt.where(condition)
            count_stmt = count_stmt.where(condition)

    total = int((await session.execute(count_stmt)).scalar() or 0)
    rows = (
        (
            await session.execute(
                stmt.order_by(UnitLogEntry.occurred_at.desc(), UnitLogEntry.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )

    return Paginated[UnitLogEntryOut](
        items=[UnitLogEntryOut.model_validate(r) for r in rows],
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


@router.get(
    "/unit-logs/carplay-timing",
    summary="CarPlay frame timing sampled on the head unit",
)
async def carplay_timing_samples(
    session: SessionDep, hours: int = Query(24, ge=1, le=24 * 14)
) -> dict[str, object]:
    """The sampler's lines, parsed into numbers and bucketed by minute.

    Read straight from the collected unit log rather than a table of its own: the
    sampler is one tag among the rest, and the collector already carries it home.
    """
    since = datetime.now(UTC) - timedelta(hours=hours)
    rows = (
        (
            await session.execute(
                select(UnitLogEntry)
                .where(
                    UnitLogEntry.tag == carplay_timing.TAG,
                    UnitLogEntry.occurred_at >= since,
                )
                .order_by(UnitLogEntry.occurred_at.asc())
            )
        )
        .scalars()
        .all()
    )
    samples = [
        parsed
        for parsed in (carplay_timing.parse_sample(r.occurred_at, r.message) for r in rows)
        if parsed is not None
    ]
    # Frame timing alone cannot distinguish a smooth interval from an interval the sampler
    # did not observe.  Return non-frame observations separately, including explicit
    # no-surface/no-new-frame lines from newer sampler versions.
    events = [
        parsed
        for parsed in (carplay_timing.parse_event(r.occurred_at, r.message) for r in rows)
        if parsed is not None
    ]
    return {
        "hours": hours,
        "sampler_schema": carplay_timing.SAMPLER_SCHEMA,
        "sampler_bundle": carplay_timing.bundle_id(),
        "total": len(samples),
        "samples": samples,
        "minutes": carplay_timing.summarise(samples),
        "events": events,
        "sessions": carplay_timing.sessions(samples, events),
    }


@router.get("/unit-logs/temperature/advisory", summary="Latest parked-work temperature evidence")
async def temperature_advisory(session: SessionDep) -> dict[str, object]:
    """Bounded journal evidence. Never probe, wake, or control the camera."""
    rows = (
        await session.execute(
            select(UnitLogEntry.occurred_at, UnitLogEntry.message)
            .where(UnitLogEntry.tag == temperature_capture.TAG)
            .order_by(UnitLogEntry.occurred_at.desc(), UnitLogEntry.id.desc())
            .limit(4)
        )
    ).all()
    if not rows:
        return {"state": "missing", "observed_at": None, "soc_c": None}
    at, message = rows[0]
    sample = temperature_history.parse_observation(at, message)
    age = (datetime.now(UTC) - at).total_seconds()
    # A failed sensor read must supersede an older valid one. Transfer or import time
    # cannot renew an old observation, even when this request itself just succeeded.
    result = {"observed_at": at, "soc_c": None}
    if not sample or sample.source != temperature_capture.SOURCE or sample.copied or age < 0:
        return {**result, "state": "invalid"}
    if age > temperature_history.GAP_THRESHOLD_S:
        return {**result, "state": "stale"}
    if sample.soc_c is None:
        return {**result, "state": sample.quality}
    return {
        "state": "fresh",
        "observed_at": at,
        "soc_c": sample.soc_c,
        "sustained_hot": temperature_history.sustained_hot(
            [sample, *(temperature_history.parse_observation(*row) for row in rows[1:])]
        ),
        "expires_at": at + timedelta(seconds=temperature_history.GAP_THRESHOLD_S),
    }


@router.get("/unit-logs/temperature", summary="Temperature observations in retained device logs")
async def unit_temperature_history(
    session: SessionDep, hours: int = Query(24)
) -> dict[str, object]:
    if hours not in temperature_history.BUCKET_SECONDS:
        raise HTTPException(422, "Temperature hours must be one of 1, 6, 24 or 168")
    end = datetime.now(UTC)
    start = end - timedelta(hours=hours)
    # The two columns, not entities: up to twenty thousand rows come back, and building
    # an ORM object for each is itself work done on the event loop.
    rows = (
        await session.execute(
            select(UnitLogEntry.occurred_at, UnitLogEntry.message)
            .where(
                UnitLogEntry.tag.in_((carplay_timing.TAG, temperature_capture.TAG)),
                UnitLogEntry.message.contains("soc="),
                # A copied context just inside the range may belong to a direct
                # observation just outside it. Read a bounded attribution margin.
                UnitLogEntry.occurred_at
                >= start - timedelta(milliseconds=temperature_history.MAX_CONTEXT_AGE_MS),
                UnitLogEntry.occurred_at <= end,
            )
            .order_by(UnitLogEntry.occurred_at.desc(), UnitLogEntry.id.desc())
            .limit(temperature_history.MAX_INPUT_ROWS + 1)
        )
    ).all()
    truncated = len(rows) > temperature_history.MAX_INPUT_ROWS
    # Off the event loop. Parsing, hashing and sorting a week of readings is several
    # hundred milliseconds of pure computation, the temperature card asks again every
    # thirty seconds, and for that long nothing else in the process runs -- not another
    # request, and not the ingest's radio-lease and ignition heartbeats either.
    result = await asyncio.to_thread(
        temperature_history.history,
        rows[: temperature_history.MAX_INPUT_ROWS],
        hours=hours,
        range_start=start,
        range_end=end,
        input_truncated=truncated,
    )
    collector = temperature_capture.collector_snapshot()
    if collector is not None:
        result["collector"] = collector
    return result


@router.get("/unit-logs/tags", summary="Tags present in the collected unit log")
async def unit_log_tags(session: SessionDep) -> list[dict[str, object]]:
    """Tag counts, so the UI can offer a filter without scanning every row client-side."""
    rows = (
        await session.execute(
            select(UnitLogEntry.tag, func.count(UnitLogEntry.id))
            .group_by(UnitLogEntry.tag)
            .order_by(func.count(UnitLogEntry.id).desc())
            .limit(50)
        )
    ).all()
    return [{"tag": tag, "count": int(count)} for tag, count in rows]


@router.get("/system/hardware")
async def system_hardware():
    data = await remote.hardware()
    data["inference"]["backend"] = remote.runtime()
    # What actually executes the detection and OCR graphs, which is not the same thing as
    # the OpenVINO devices probed above: those describe the hardware, this describes where
    # inference is really scheduled.
    data["inference"]["onnx"] = remote.runtime()
    data["policy"] = remote.media_policy()
    data["models"] = describe_models()
    return data


@router.get("/system/gpu")
async def system_gpu() -> dict[str, object]:
    """Why the iGPU is or is not being used for inference, including the durable verdict.

    ``/system/hardware`` already reports *that* the GPU is disabled in this process. This
    reports the part that decides what to do about it: whether the verdict was inherited
    from a previous run, and how many times the chip has actually aborted. One failure
    weeks ago and thirty failures today want opposite responses.
    """
    marker = read_gpu_failure_marker()
    return {
        "disabled_reason": remote.media_policy().get("gpu_inference_disabled"),
        "durable_failure": marker,
        "retryable": marker is not None,
    }


@router.post("/system/gpu/retry")
async def system_gpu_retry() -> dict[str, object]:
    """Forget the durable verdict so the iGPU is tried again on the next restart.

    Deliberately does not re-arm the chip inside this process. The disable is one-way on
    purpose: the failure it exists for poisons the OpenCL context, so every later request
    on the same compiled model fails identically until the process is replaced. Clearing
    the marker and letting the next start decide is the only honest recovery, and saying
    so here keeps the button from implying more than it does.
    """
    cleared = clear_gpu_failure_state()
    if not cleared:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "The durable GPU marker could not be removed.",
        )
    log.info("cleared the durable iGPU failure marker on request")
    # With analysis in a worker process of its own, the process to replace is that one, and
    # this can do it now instead of asking for a container restart.
    try:
        restarted = await remote.restart_worker()
    except (remote.RemoteCommandError, remote.RemoteUnavailableError) as exc:
        log.warning("could not restart the analysis worker", error=str(exc))
        restarted = False
    if restarted:
        return {
            "cleared": True,
            "restart_required": False,
            "detail": (
                "The analysis worker is restarting and will try the iGPU again. Consider "
                "setting the decoder to CPU first, so decode and inference are not "
                "competing for it."
            ),
        }
    return {
        "cleared": True,
        "restart_required": True,
        "detail": (
            "The iGPU will be tried again after the container restarts. Consider setting "
            "the decoder to CPU first, so decode and inference are not competing for it."
        ),
    }


@router.get("/system/info")
async def system_info(session: SessionDep):
    config = get_config()
    return {
        "version": config.version,
        "source_revision": config.source_revision,
        "data_dir": str(config.data_dir),
        "footage_dir": str(config.footage_dir),
        "role": roles.role(),
        "scheduler": remote.scheduler_tasks(),
        "workers": {
            "count": (pool := remote.pool_status())["worker_count"],
            "active": pool["active"],
        },
        "worker_process": remote.worker_process(),
    }


@router.get("/system/metrics")
async def system_metrics(response: Response):
    """Per-route latency, event-loop lag and database-lock retries since this process started.

    In memory only; see ``app.core.metrics``. ``tools/api_bench.py`` reads it after a run.
    """
    response.headers["Cache-Control"] = "private, no-store"
    process = remote.worker_process()
    return {
        "role": roles.role(),
        **get_metrics().describe(),
        # The worker's own loop and lock counters, from its heartbeat, when it runs apart.
        "worker": process.get("metrics") if process else None,
    }


@router.get("/system/map-revision")
async def map_revision(session: SessionDep, response: Response) -> str | None:
    """Opaque token shared by all map filters. A change invalidates cached layers."""
    response.headers["Cache-Control"] = "private, no-store"
    revision = await map_cache.source_revision(session)
    return revision.hex() if revision is not None else None


@router.get("/system/database")
async def system_database(session: SessionDep):
    from app.db.backup import local_backup_inventory

    config = get_config()
    size = config.db_path.stat().st_size if config.db_path.exists() else 0
    counts = {}
    for model in (Recording, Journey, TelemetryPoint, TrackedObject, Plate, LogEntry):
        counts[model.__tablename__] = int(
            (await session.execute(select(func.count()).select_from(model))).scalar() or 0
        )
    return {
        "path": str(config.db_path),
        "size_bytes": size,
        "migration_revision": current_revision(),
        "row_counts": counts,
        "restore_max_bytes": config.restore_max_bytes,
        "local_backups": await asyncio.to_thread(local_backup_inventory),
        "downloads": await asyncio.to_thread(recent_downloads),
    }


@router.post("/system/database/backup")
async def prepare_database_backup():
    if get_config().database_url:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Backups require the built-in SQLite database"
        )
    try:
        return await create_download()
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except OSError:
        raise HTTPException(
            507, "The backup could not be stored; check free disk space and permissions"
        ) from None


@router.head("/system/database/backup/{snapshot_id}", response_model=None)
@router.get("/system/database/backup/{snapshot_id}", response_model=None)
async def download_database_backup(snapshot_id: str):
    """Use Starlette's range and If-Range handling on a stable export."""
    if get_config().database_url:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Backups require the built-in SQLite database"
        )
    try:
        path, info, metadata = await asyncio.to_thread(download_snapshot, snapshot_id)
    except (OSError, ValueError, OverflowError):
        raise HTTPException(404, "Database snapshot unavailable or changed") from None
    return FileResponse(
        path,
        media_type="application/vnd.sqlite3",
        filename=path.name,
        stat_result=info,
        headers={
            "Cache-Control": "private, no-store",
            "ETag": f'"{metadata["sha256"]}"',
            "X-Checksum-SHA256": metadata["sha256"],
        },
    )


async def _restore_io(function, *args):
    # A cancelled request must wait for its current disk operation before closing or
    # deleting that file. Otherwise a worker thread can keep writing after cleanup.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        owner = getattr(function, "__self__", None)
        if isinstance(owner, RestoreUpload):
            owner.abandoned.set()
        try:
            result = await task
            if isinstance(result, RestoreUpload):
                # Constructor cancellation happens before the caller can bind `upload`.
                await asyncio.to_thread(result.close)
        except Exception:
            pass
        finally:
            raise


@router.post("/system/database/restore")
async def upload_database_restore(request: Request):
    """Validate and stage a database restore for the next container restart."""
    if get_config().database_url:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Restore requires the built-in SQLite database"
        )
    from starlette.requests import ClientDisconnect

    raw_length = request.headers.get("content-length")
    try:
        length = int(raw_length) if raw_length is not None else None
        if length is not None and length < 0:
            raise ValueError
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Content-Length") from None
    upload = None
    try:
        upload = await _restore_io(RestoreUpload, length)
        async for chunk in request.stream():
            await _restore_io(upload.write, chunk)
        await _restore_io(upload.validate)
        await _restore_io(upload.publish)
    except RestoreTooLarge as exc:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, str(exc)) from None
    except ClientDisconnect:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Backup upload was interrupted") from None
    except RestoreValidationUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except (RestoreStorageError, OSError) as exc:
        raise HTTPException(
            507, "The backup could not be stored; check free disk space and permissions"
        ) from exc
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    finally:
        if upload is not None:
            await _restore_io(upload.close)
    return {
        "validated": True,
        "size_bytes": upload.size,
        "migration_revision": upload.revision,
        "restart_required": True,
        "message": "Restore validated and staged. Restart the container to apply it.",
    }
