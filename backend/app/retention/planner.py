"""Retention planning and execution.

Default behaviour is **report-only**. The recommended deployment mounts footage read-only,
so the planner's normal job is to answer "what would be removed if deletion were enabled?"
rather than to remove anything. Deletion requires four independent conditions to hold at
once: the safety guards pass, the mount is genuinely writable, the user has explicitly
enabled deletion, and the caller asked for a real run.

Deleting a recording never deletes what was learned from it. The telemetry, tracks and
plate observations stay; only the video file goes.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.paths import (
    PathTraversalError,
    forget_tree_measurements,
    library_root,
    measure_tree,
    recording_target,
)
from app.core.settings_service import get_settings_service
from app.db.models import (
    JobState,
    ProcessingJob,
    Recording,
    RecordingState,
    RetentionRun,
)
from app.retention.safety import SafetyReport, can_delete, evaluate_safety

log = get_logger(__name__)

#: Rows fetched per round trip while choosing deletion candidates. The plan normally stops
#: after a handful, so the batch only has to be large enough that the round trips do not
#: dominate.
_PLAN_FETCH_BATCH = 500

_GB = 1024**3


@dataclass(slots=True)
class RetentionCandidate:
    recording_id: int
    rel_path: str
    filename: str
    size_bytes: int
    started_at: datetime | None
    reason: str = "oldest eligible"
    mtime_ns: int = 0
    fingerprint: str | None = None
    fingerprint_size_bytes: int | None = None
    fingerprint_mtime_ns: int | None = None
    # A snapshot taken at planning time for pre-scanner imports only.
    legacy_fingerprint: str | None = None
    legacy_mtime_ns: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "recording_id": self.recording_id,
            "filename": self.filename,
            "rel_path": self.rel_path,
            "size_bytes": self.size_bytes,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "reason": self.reason,
        }


@dataclass(slots=True)
class RetentionPlan:
    root: str | None = None
    failed_count: int = 0
    bytes_before: int = 0
    bytes_limit: int = 0
    bytes_to_free: int = 0
    candidates: list[RetentionCandidate] = field(default_factory=list)
    blocked: bool = False
    blocked_reason: str | None = None
    deletion_enabled: bool = False
    # Some retention policies remove only the source video while preserving what was
    # learned from it.  A clip proven to be wholly static and empty is different: it is
    # junk, not archived evidence, and must disappear from maps, journeys and totals too.
    exclude_from_stats: bool = False
    safety: SafetyReport | None = None
    skipped_reasons: dict[str, int] = field(default_factory=dict)

    @property
    def would_delete_count(self) -> int:
        return len(self.candidates)

    @property
    def would_free_bytes(self) -> int:
        return sum(c.size_bytes for c in self.candidates)

    @property
    def over_limit(self) -> bool:
        return self.bytes_before > self.bytes_limit

    def as_dict(self) -> dict[str, object]:
        return {
            "bytes_before": self.bytes_before,
            "bytes_limit": self.bytes_limit,
            "bytes_to_free": self.bytes_to_free,
            "would_delete_count": self.would_delete_count,
            "would_free_bytes": self.would_free_bytes,
            "blocked": self.blocked,
            "blocked_reason": self.blocked_reason,
            "deletion_enabled": self.deletion_enabled,
            "exclude_from_stats": self.exclude_from_stats,
            "over_limit": self.over_limit,
            "skipped": self.skipped_reasons,
            "candidates": [c.as_dict() for c in self.candidates],
            "safety": self.safety.as_dict() if self.safety else None,
        }


async def plan(session: AsyncSession) -> RetentionPlan:
    """Work out which recordings would be removed to get back under the limit."""
    settings = get_settings_service()
    result = RetentionPlan()

    safety = await evaluate_safety(session)
    result.safety = safety
    result.deletion_enabled = bool(settings.get_nowait("storage.enable_deletion"))

    limit_gb = int(settings.get_nowait("storage.max_footage_gb"))
    result.bytes_limit = limit_gb * _GB

    if not safety.ok:
        result.blocked = True
        result.blocked_reason = safety.blocked_reason
        # Still report the size when it is known, so the UI is not blank when blocked.
        result.bytes_before = safety.total_bytes
        return result

    result.bytes_before = safety.total_bytes
    result.bytes_to_free = max(0, result.bytes_before - result.bytes_limit)

    if result.bytes_to_free <= 0:
        return result

    if not bool(settings.get_nowait("storage.delete_oldest")):
        result.blocked = True
        result.blocked_reason = (
            "over the storage limit, but 'Delete oldest footage when limit exceeded' is off"
        )
        return result

    min_age_days = int(settings.get_nowait("storage.min_age_days"))
    keep_with_detections = bool(settings.get_nowait("storage.keep_with_detections"))
    keep_events = bool(settings.get_nowait("storage.keep_events"))
    cutoff = datetime.now(UTC) - timedelta(days=min_age_days)

    active_jobs = select(ProcessingJob.recording_id).where(
        ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
        ProcessingJob.recording_id.isnot(None),
    )

    # Columns, not entities, and streamed rather than buffered.
    #
    # This selected whole `Recording` objects with no eligibility predicate and no limit,
    # and `AsyncSession.execute` buffers its result -- so picking the handful of oldest
    # files that would free a few gigabytes first hydrated *every* live recording in the
    # library into the identity map, and the `break` below stopped a loop over rows that
    # had already been fetched. `stream` with a `yield_per` makes the break real, and the
    # eight columns the candidate needs are a fraction of the sixty-odd on the entity.
    stmt = (
        select(
            Recording.id,
            Recording.rel_path,
            Recording.filename,
            Recording.size_bytes,
            Recording.mtime_ns,
            Recording.fingerprint,
            Recording.fingerprint_size_bytes,
            Recording.fingerprint_mtime_ns,
            Recording.started_at,
            Recording.state,
            Recording.vehicle_count,
            Recording.plate_count,
            Recording.protected,
            Recording.event_type,
        )
        .where(
            Recording.file_missing.is_(False),
            Recording.state != RecordingState.DELETED,
            Recording.id.notin_(active_jobs),
        )
        # Oldest first. Recordings with no known start time sort last rather than being
        # treated as infinitely old — an unparsed filename must not make a file a
        # deletion candidate ahead of everything else.
        .order_by(Recording.started_at.asc().nullslast(), Recording.id.asc())
        .execution_options(yield_per=_PLAN_FETCH_BATCH)
    )

    skipped: dict[str, int] = {}
    freed = 0

    stream = await session.stream(stmt)
    try:
        async for recording in stream:
            if freed >= result.bytes_to_free:
                break

            if min_age_days > 0 and recording.started_at and recording.started_at > cutoff:
                skipped["too recent"] = skipped.get("too recent", 0) + 1
                continue
            if keep_with_detections and (recording.vehicle_count or recording.plate_count):
                skipped["contains detections"] = skipped.get("contains detections", 0) + 1
                continue
            if _is_event(recording, keep_events=keep_events):
                skipped["event recording"] = skipped.get("event recording", 0) + 1
                continue
            if recording.state in (RecordingState.PROCESSING, RecordingState.SETTLING):
                skipped["currently processing"] = skipped.get("currently processing", 0) + 1
                continue

            result.candidates.append(
                RetentionCandidate(
                    recording_id=recording.id,
                    rel_path=recording.rel_path,
                    filename=recording.filename,
                    size_bytes=recording.size_bytes,
                    started_at=recording.started_at,
                    mtime_ns=recording.mtime_ns,
                    fingerprint=recording.fingerprint,
                    fingerprint_size_bytes=recording.fingerprint_size_bytes,
                    fingerprint_mtime_ns=recording.fingerprint_mtime_ns,
                )
            )
            freed += recording.size_bytes
    finally:
        await stream.close()

    result.skipped_reasons = skipped

    # A plan that would wipe out a large fraction of the library in one pass is far more
    # likely to be a bug or a misconfiguration than a genuine intent.
    max_fraction = float(settings.get_nowait("storage.max_delete_fraction"))
    indexed_bytes = int(
        (
            await session.execute(
                select(func.coalesce(func.sum(Recording.size_bytes), 0)).where(
                    Recording.file_missing.is_(False)
                )
            )
        ).scalar()
        or 0
    )
    if indexed_bytes and result.would_free_bytes > indexed_bytes * max_fraction:
        result.blocked = True
        result.blocked_reason = (
            f"plan would remove {result.would_free_bytes / _GB:.1f} GB, more than the "
            f"{max_fraction:.0%} single-run limit ({indexed_bytes * max_fraction / _GB:.1f} GB)"
        )

    await bind_sources(result)
    return result


def _is_event(recording: object, *, keep_events: bool = True) -> bool:
    """A manual keep always wins. Event classification is a separate policy."""
    return bool(recording.protected or (keep_events and recording.event_type))


async def bind_sources(plan: RetentionPlan) -> None:
    """Bind the plan before review. Never learn a file identity during execution."""
    from app.scanner.fingerprint import fingerprint_file

    if not plan.candidates or plan.blocked:
        return
    try:
        root = await asyncio.to_thread(library_root)
    except (PathTraversalError, OSError):
        plan.blocked = True
        plan.blocked_reason = "The configured footage folder is unavailable"
        return
    plan.root = str(root)
    sample_bytes = int(get_settings_service().get_nowait("scanner.fingerprint_bytes"))
    for candidate in plan.candidates:
        if candidate.fingerprint:
            continue
        try:
            target = await asyncio.to_thread(recording_target, root, candidate.rel_path)
            info = await asyncio.to_thread(target.stat)
            if info.st_size == candidate.size_bytes:
                candidate.legacy_mtime_ns = info.st_mtime_ns
                candidate.legacy_fingerprint = await fingerprint_file(target, sample_bytes)
        except (OSError, PathTraversalError):
            # An unbound candidate is shown for diagnosis but never unlinked.
            continue


async def execute(
    session: AsyncSession,
    retention_plan: RetentionPlan | None = None,
    *,
    dry_run: bool = True,
    trigger: str = "scheduled",
) -> RetentionRun:
    """Record the plan and, only if everything permits it, carry it out.

    This operation commits its audit checkpoints: filesystem removal cannot roll back,
    and no SQLite writer may remain held while the footage share is being accessed.
    """
    settings = get_settings_service()
    if retention_plan is None:
        retention_plan = await plan(session)

    allowed, refusal = can_delete(
        retention_plan.safety or await evaluate_safety(session),
        retention_plan.deletion_enabled,
    )
    really_delete = allowed and not dry_run and not retention_plan.blocked

    run = RetentionRun(
        trigger=trigger,
        dry_run=not really_delete,
        blocked=retention_plan.blocked or not allowed,
        blocked_reason=retention_plan.blocked_reason or refusal,
        bytes_before=retention_plan.bytes_before,
        bytes_limit=retention_plan.bytes_limit,
        candidate_count=retention_plan.would_delete_count,
        candidate_bytes=retention_plan.would_free_bytes,
        plan=[c.as_dict() for c in retention_plan.candidates],
    )
    session.add(run)

    if not really_delete:
        run.finished_at = datetime.now(UTC)
        await session.commit()
        log.info(
            "retention evaluated (report only)",
            trigger=trigger,
            over_limit=retention_plan.over_limit,
            would_delete=retention_plan.would_delete_count,
            would_free_gb=round(retention_plan.would_free_bytes / _GB, 2),
            reason=run.blocked_reason,
        )
        return run

    # Persist intent before irreversible IO, releasing the writer first. A flush alone
    # held SQLite's only writer through every network-mount stat/unlink, preventing the
    # radio safety heartbeat from renewing its lease. An interrupted removal now also
    # leaves a durable, unfinished audit instead of losing the plan on rollback.
    await session.commit()
    from app.media.hevc_store import archiving, locked, publication_lock
    from app.scanner.fingerprint import fingerprint_file

    sample_bytes = int(settings.get_nowait("scanner.fingerprint_bytes"))
    deleted_count = deleted_bytes = 0
    retention_plan.failed_count = 0
    active_job = (
        select(ProcessingJob.id)
        .where(
            ProcessingJob.recording_id == Recording.id,
            ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
        )
        .exists()
    )

    def unlink_verified(target, info):
        # No SQL writer spans a potentially slow share operation.
        if locked(target) or archiving(target) or target.is_symlink():
            return False
        current = target.lstat()
        if current.st_nlink != 1 or (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) != (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        ):
            return False
        target.unlink()
        return True

    for candidate in retention_plan.candidates:
        expected = candidate.fingerprint or candidate.legacy_fingerprint
        if (
            not expected
            or not retention_plan.root
            or candidate.fingerprint_size_bytes not in (None, candidate.size_bytes)
            or candidate.fingerprint_mtime_ns not in (None, candidate.mtime_ns)
        ):
            continue
        try:
            root = await asyncio.to_thread(library_root)
            if str(root) != retention_plan.root:
                continue
            target = await asyncio.to_thread(recording_target, root, candidate.rel_path)
            with publication_lock(target):
                info = await asyncio.to_thread(target.stat)
                if (
                    info.st_size != candidate.size_bytes
                    or info.st_mtime_ns != (candidate.mtime_ns or candidate.legacy_mtime_ns)
                    or await fingerprint_file(target, sample_bytes) != expected
                ):
                    continue
                # PATCH protection uses the same lock through its commit. Refresh all
                # predicates from SQL after the share read, never from the identity map.
                conditions = [
                    Recording.id == candidate.recording_id,
                    Recording.rel_path == candidate.rel_path,
                    Recording.size_bytes == candidate.size_bytes,
                    Recording.mtime_ns == candidate.mtime_ns,
                    Recording.fingerprint == candidate.fingerprint,
                    Recording.fingerprint_size_bytes == candidate.fingerprint_size_bytes,
                    Recording.fingerprint_mtime_ns == candidate.fingerprint_mtime_ns,
                    Recording.file_missing.is_(False),
                    Recording.protected.is_(False),
                    Recording.state.not_in(
                        [RecordingState.DELETED, RecordingState.PROCESSING, RecordingState.SETTLING]
                    ),
                    ~active_job,
                ]
                if retention_plan.exclude_from_stats or settings.get_nowait("storage.keep_events"):
                    conditions.append(Recording.event_type.is_(None))
                eligible = await session.scalar(select(Recording.id).where(*conditions))
                await session.commit()
                if not eligible:
                    continue
                removal = asyncio.create_task(asyncio.to_thread(unlink_verified, target, info))
                cancelled = False
                try:
                    removed = await asyncio.shield(removal)
                except asyncio.CancelledError:
                    # Hold the lock through a non-cancellable filesystem operation and
                    # publish a durable tombstone if the unlink already succeeded.
                    removed = await removal
                    cancelled = True
                if not removed:
                    if cancelled:
                        raise asyncio.CancelledError
                    continue
                deleted_count += 1
                deleted_bytes += info.st_size
                values = {
                    "file_missing": True,
                    "deleted_at": datetime.now(UTC),
                    "state": RecordingState.DELETED,
                }
                if retention_plan.exclude_from_stats:
                    values["ignored"] = True
                # Publish the tombstone before another ingest can reuse this filename.
                await session.execute(
                    update(Recording)
                    .where(Recording.id == candidate.recording_id)
                    .values(**values)
                    .execution_options(synchronize_session="fetch")
                )
                await session.commit()
                if cancelled:
                    raise asyncio.CancelledError
        except (FileNotFoundError, PathTraversalError, TimeoutError):
            continue
        except OSError as exc:
            retention_plan.failed_count += 1
            log.warning("could not delete recording", file=candidate.filename, error=str(exc))

    run.deleted_count = deleted_count
    run.deleted_bytes = deleted_bytes
    run.finished_at = datetime.now(UTC)
    # Callers run size, idle and parked cleanup back-to-back in this session. Release
    # this pass before the next plan starts reading the share or walking telemetry.
    await session.commit()
    if deleted_count:
        # The share is not what it was measured to be a moment ago. Cheaper and more honest
        # than waiting out the TTL, which would leave the storage bar reporting the bytes
        # this run has just freed.
        forget_tree_measurements()

    log.info(
        "retention deleted footage",
        trigger=trigger,
        deleted=deleted_count,
        freed_gb=round(deleted_bytes / _GB, 2),
    )
    return run


async def current_usage(session: AsyncSession, *, max_age_s: float = 0.0) -> tuple[int, int, int]:
    """``(bytes_used, file_count, bytes_limit)`` for the dashboard's storage bar.

    ``max_age_s`` is passed through to :func:`measure_tree`; the dashboard's ten-second poll
    supplies a TTL so it cannot re-walk the share on every request, while the retention
    planner keeps the default of always measuring.
    """
    settings = get_settings_service()
    root = await settings.footage_dir()
    extensions = await settings.media_extensions()
    limit = int(settings.get_nowait("storage.max_footage_gb")) * _GB

    used, count = 0, 0
    with contextlib.suppress(OSError):
        used, count = await measure_tree(root, extensions, max_age_s=max_age_s)
    return used, count, limit
