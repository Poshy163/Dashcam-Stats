"""A reclaimed attempt cannot publish, even under the same worker name."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.db.models import JobState, ProcessingJob, Recording, RecordingState
from app.db.session import session_scope
from app.pipeline.orchestrator import RunReport
from app.workers import queue
from app.workers.worker import (
    ActiveJob,
    LostAttempt,
    SourceUnavailable,
    WorkerPool,
    guard_publication,
)


async def test_expired_attempt_loses_progress_stage_and_outcome(db_session):
    recording = Recording(rel_path="claim.ts", filename="claim.ts", state=RecordingState.QUEUED)
    db_session.add(recording)
    await db_session.flush()
    job = await queue.enqueue(db_session, recording.id)
    await db_session.commit()
    async with session_scope() as session:
        first = await queue.claim_next(session, "reused")
        old = ActiveJob(job.id, recording.id, recording.filename, attempt_id=first.attempt_id)
        first.heartbeat_at = datetime.now(UTC) - timedelta(days=1)
    async with session_scope() as session:
        assert await queue.reclaim_stale(session) == 1
        second = await queue.claim_next(session, "reused")
        assert second.attempt_id and second.attempt_id != old.attempt_id
    async with session_scope() as session:
        assert (
            await queue.heartbeat(session, job.id, attempt_id=old.attempt_id, progress=0.98) is None
        )
        await queue.fail(session, first, "expired")
        await queue.complete(session, first, {"old": True})
    pool = WorkerPool()
    assert not await pool._finish(job.id, old, report=RunReport(recording_id=recording.id))
    assert not await pool._finish(job.id, old, fail="expired")
    with pytest.raises(LostAttempt):
        async with session_scope() as session:
            row = await session.get(Recording, recording.id)
            guard_publication(session, old, row)
            row.vehicle_count = 100
            await session.flush()
    async with session_scope() as session:
        current = await session.get(ProcessingJob, job.id)
        assert current.state == JobState.RUNNING
        assert current.attempt_id == second.attempt_id
        assert current.progress == 0 and current.result is None
        assert (await session.get(Recording, recording.id)).vehicle_count == 0
        assert (
            await queue.heartbeat(session, job.id, attempt_id=second.attempt_id, progress=0.4)
            == JobState.RUNNING
        )
    active = ActiveJob(job.id, recording.id, recording.filename, attempt_id=second.attempt_id)
    assert await pool._finish(job.id, active, report=RunReport(recording_id=recording.id))


@pytest.mark.parametrize(
    "changes",
    [
        {"state": RecordingState.SETTLING},
        {"file_missing": True},
        {"state": RecordingState.DELETED},
        {"size_bytes": 100},
        {"mtime_ns": 130},
    ],
)
async def test_unavailable_queue_head_cannot_block_next_claim(db_session, changes):
    for name in ("growing.ts", "ready.ts"):
        row = Recording(
            rel_path=name,
            filename=name,
            state=RecordingState.QUEUED,
            size_bytes=15,
            mtime_ns=5,
            fingerprint_size_bytes=15,
            fingerprint_mtime_ns=5,
        )
        db_session.add(row)
        await db_session.flush()
        await queue.enqueue(db_session, row.id)
    await db_session.execute(
        update(Recording).where(Recording.filename == "growing.ts").values(**changes)
    )
    claimed = await queue.claim_next(db_session, "worker")
    assert claimed.recording_id == row.id


@pytest.mark.parametrize(
    "changes",
    [
        {"ignored": True},
        {"file_missing": True},
        {"state": RecordingState.DELETED},
        {"rel_path": "changed.ts"},
        {"fingerprint": "replaced"},
        {"state": RecordingState.SETTLING},
    ],
)
async def test_publish_rechecks_input_generation_after_claim(db_session, changes):
    row = Recording(filename="original.ts", rel_path="original.ts", state=RecordingState.QUEUED)
    db_session.add(row)
    await db_session.flush()
    await queue.enqueue(db_session, row.id)
    job = await queue.claim_next(db_session, "worker")
    await db_session.commit()
    active = ActiveJob(job.id, row.id, row.filename, attempt_id=job.attempt_id)
    with pytest.raises(SourceUnavailable):
        async with session_scope() as run:
            recording = await run.get(Recording, row.id)
            guard_publication(run, active, recording)
            async with session_scope() as scanner:
                await scanner.execute(
                    update(Recording).where(Recording.id == row.id).values(**changes)
                )
            recording.vehicle_count = 500
            await run.flush()
    await db_session.refresh(row)
    assert row.vehicle_count == 0


async def test_disconnected_share_defers_worker_and_bulk_retry_without_hiding_history(db_session):
    row = Recording(
        filename="gone.ts",
        rel_path="gone.ts",
        state=RecordingState.COMPLETED,
        telemetry_point_count=42,
        telemetry_revision="telemetry-v5",
        size_bytes=4,
    )
    db_session.add(row)
    await db_session.flush()
    await queue.enqueue(db_session, row.id, stages=["telemetry"], preserve_recording_state=True)
    job = await queue.claim_next(db_session, "offline")
    await db_session.commit()
    pool = WorkerPool()
    pool._active[job.id] = ActiveJob(job.id, row.id, row.filename, attempt_id=job.attempt_id)
    await pool._run_job_inner(job.id, row.id, job.kind, job.stages, row.filename)
    await db_session.refresh(job)
    await db_session.refresh(row)
    assert job.state == JobState.QUEUED and job.attempts == 0 and job.not_before is not None
    assert (row.state, row.telemetry_point_count, row.telemetry_revision) == (
        RecordingState.COMPLETED,
        42,
        "telemetry-v5",
    )
    job.state = JobState.FAILED
    await db_session.commit()
    assert await queue.retry_failed(db_session) == 0
