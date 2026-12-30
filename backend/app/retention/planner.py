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
    measure_tree,
    safe_join,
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

#: Ids per ``IN`` clause when marking deleted rows. SQLite bounds the bound parameters in
#: one statement, and a large cleanup can name thousands of recordings.
_ROW_UPDATE_BATCH = 500

_GB = 1024**3


@dataclass(slots=True)
class RetentionCandidate:
    recording_id: int
    rel_path: str
    filename: str
    size_bytes: int
    started_at: datetime | None
    reason: str = "oldest eligible"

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
            if keep_events and _is_event(recording):
                skipped["event recording"] = skipped.get("event recording", 0) + 1
                continue
            if recording.state is RecordingState.PROCESSING:
                skipped["currently processing"] = skipped.get("currently processing", 0) + 1
                continue

            result.candidates.append(
                RetentionCandidate(
                    recording_id=recording.id,
                    rel_path=recording.rel_path,
                    filename=recording.filename,
                    size_bytes=recording.size_bytes,
                    started_at=recording.started_at,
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

    return result


def _is_event(recording: object) -> bool:
    """Whether manual protection or an analysis rule marked this as an event.

    Takes anything carrying the two columns -- a `Recording` or a row from the column
    query the planner streams -- because the planner no longer hydrates entities.
    """
    return bool(recording.protected or recording.event_type)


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
    root = await settings.footage_dir()

    def unlink_candidate(candidate: RetentionCandidate) -> int | None:
        """Validate the path again and remove it without blocking the event loop."""
        try:
            target = safe_join(root, candidate.rel_path)
        except PathTraversalError as exc:
            log.error(
                "refusing to delete a path outside the footage root",
                rel_path=candidate.rel_path,
                error=str(exc),
            )
            return None
        if not target.is_file():
            return None
        try:
            from app.media.hevc_store import archiving, locked, publication_lock

            with publication_lock(target):
                if archiving(target) or locked(target):
                    return None
                size = target.stat().st_size
                if size != candidate.size_bytes:
                    return None
                target.unlink()
        except OSError as exc:
            log.warning("could not delete recording", file=candidate.filename, error=str(exc))
            return None
        return size

    removed_ids: list[int] = []
    deleted_bytes = 0
    spare_events = retention_plan.exclude_from_stats or bool(
        settings.get_nowait("storage.keep_events")
    )
    for candidate in retention_plan.candidates:
        # Another request can now protect/reprocess a later candidate while the first
        # file is being removed. Re-read scalars before each unlink; ORM instances or a
        # single batch snapshot could hide those newly committed changes.
        active_job = (
            select(ProcessingJob.id)
            .where(
                ProcessingJob.recording_id == Recording.id,
                ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
            )
            .exists()
        )
        current = (
            await session.execute(
                select(
                    Recording.rel_path,
                    Recording.state,
                    Recording.file_missing,
                    Recording.protected,
                    Recording.event_type,
                    active_job.label("active_job"),
                ).where(Recording.id == candidate.recording_id)
            )
        ).one_or_none()
        await session.commit()
        if (
            current is None
            or current.rel_path != candidate.rel_path
            or current.file_missing
            or current.state in (RecordingState.DELETED, RecordingState.PROCESSING)
            or current.active_job
            or (spare_events and _is_event(current))
        ):
            continue
        size = await asyncio.to_thread(unlink_candidate, candidate)
        if size is not None:
            removed_ids.append(candidate.recording_id)
            deleted_bytes += size
    deleted_count = len(removed_ids)

    # One statement rather than a `session.get` per candidate. The file is gone but
    # everything derived from it survives — the plates and journeys remain searchable
    # after cleanup.
    now = datetime.now(UTC)
    for start in range(0, len(removed_ids), _ROW_UPDATE_BATCH):
        batch = removed_ids[start : start + _ROW_UPDATE_BATCH]
        values: dict[str, object] = {
            "file_missing": True,
            "deleted_at": now,
            "state": RecordingState.DELETED,
        }
        if retention_plan.exclude_from_stats:
            # ``ignored`` is the shared visibility gate used by recording, journey, map
            # and status queries.  Keep the tombstone for auditability and duplicate-scan
            # protection, but make a junk clip contribute to none of those views.
            values["ignored"] = True
        await session.execute(
            update(Recording)
            .where(Recording.id.in_(batch))
            .values(**values)
            # `fetch`, not False: a caller holding one of these `Recording` instances --
            # the scheduler's session does, and so does every test -- must see the row it
            # is looking at change. One extra SELECT per batch, against the N `session.get`
            # round trips this replaced.
            .execution_options(synchronize_session="fetch")
        )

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
