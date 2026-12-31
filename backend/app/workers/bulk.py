"""Bounded, restartable targeted repairs. Full resets are handled by workers.reset."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings_service import get_settings_service
from app.db.models import BULK_PRIORITY, JobKind, JobState, ProcessingJob, Recording, RecordingState
from app.pipeline.orchestrator import expand_stages
from app.pipeline.revisions import REVISION_FIELDS, outdated_stages
from app.pipeline.telemetry_repair import COPY_REQUESTED, SOURCE_REQUESTED
from app.workers import queue

BATCH_SIZE = 200


def _selection(only_failed: bool):
    return select(
        Recording.id,
        Recording.state,
        Recording.telemetry_review_state,
        *(getattr(Recording, field) for field in REVISION_FIELDS.values()),
    ).where(
        queue.available_recording(),
        Recording.state != RecordingState.INVALID,
        Recording.state == RecordingState.FAILED
        if only_failed
        else Recording.processed_at.is_not(None),
    )


async def _append_jobs(session, work: dict[int, tuple[list[str], str | None]], failed: list[int]):
    if not work:
        return
    now = datetime.now(UTC)
    ids = list(work)
    await session.execute(
        update(ProcessingJob)
        .where(ProcessingJob.recording_id.in_(ids), ProcessingJob.state == JobState.FAILED)
        .values(
            state=JobState.CANCELLED,
            finished_at=now,
            worker_id=None,
            error_message="superseded by a newer request",
        )
        .execution_options(synchronize_session=False)
    )
    max_attempts = int(get_settings_service().get_nowait("processing.retry_max_attempts")) + 1
    await session.execute(
        insert(ProcessingJob.__table__),
        [
            {
                "recording_id": rid,
                "kind": JobKind.REPROCESS,
                "stages": stages,
                "priority": BULK_PRIORITY,
                "max_attempts": max_attempts,
                "queued_at": now,
                "state": JobState.QUEUED,
                "result": {"telemetry_review": role} if role else None,
            }
            for rid, (stages, role) in work.items()
        ],
    )
    if failed:
        await session.execute(
            update(Recording)
            .where(Recording.id.in_(failed), Recording.state == RecordingState.FAILED)
            .values(state=RecordingState.QUEUED, error_message=None)
            .execution_options(synchronize_session=False)
        )


async def targeted_reprocess(
    session: AsyncSession,
    *,
    stages: list[str],
    only_failed: bool,
    only_outdated: bool,
    preview: bool = False,
) -> dict:
    """Each committed page is durable. Repeating the request skips live and repaired rows.

    Keyset reads stay outside the writer. Lock the selected parents in a fixed order,
    then recheck eligibility, revisions and live jobs in the short write transaction.
    A pre-existing telemetry repair retains its job, review role and higher priority.
    """
    if not (only_failed or only_outdated):
        raise ValueError("Select failed or outdated recordings for targeted reprocessing")
    requested = expand_stages(stages)
    counts = Counter()
    matched = skipped = queued = cursor = 0
    selection = _selection(only_failed)
    upper = await session.scalar(select(func.max(Recording.id))) or 0
    while cursor < upper:
        rows = (
            await session.execute(
                selection.where(Recording.id > cursor, Recording.id <= upper)
                .order_by(Recording.id)
                .limit(BATCH_SIZE)
            )
        ).all()
        if not rows:
            break
        cursor = rows[-1].id
        candidates = [
            row
            for row in rows
            if not only_outdated or set(requested).intersection(outdated_stages(row))
        ]
        if not candidates:
            continue
        ids = [row.id for row in candidates]
        if not preview:
            await session.commit()
            if session.get_bind().dialect.name == "sqlite":
                await (await session.connection()).exec_driver_sql("BEGIN IMMEDIATE")
            candidates = (
                await session.execute(
                    selection.where(Recording.id.in_(ids)).order_by(Recording.id).with_for_update()
                )
            ).all()
        active = set(
            await session.scalars(
                select(ProcessingJob.recording_id).where(
                    ProcessingJob.recording_id.in_(ids),
                    ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
                )
            )
        )
        work = {}
        failed = []
        for row in candidates:
            if row.id in active or row.state == RecordingState.PROCESSING:
                continue
            selected = stages
            if only_outdated:
                stale = set(outdated_stages(row))
                selected = [name for name in requested if name in stale]
                if not selected:
                    continue
            expanded = expand_stages(selected)
            role = row.telemetry_review_state
            if "telemetry" not in expanded or role not in (SOURCE_REQUESTED, COPY_REQUESTED):
                role = None
            work[row.id] = (selected, role)
            if row.state == RecordingState.FAILED:
                failed.append(row.id)
            counts.update(expanded)
        skipped += len(ids) - len(work)
        matched += len(work)
        if not preview:
            await _append_jobs(session, work, failed)
            await session.commit()
            queued += len(work)
            await asyncio.sleep(0)
    return {
        "queued": queued,
        "matched": matched,
        "skipped": skipped,
        "paused": queue.is_paused(),
        "stages": [name for name in expand_stages(None) if counts[name]],
        "stage_counts": dict(counts),
    }
