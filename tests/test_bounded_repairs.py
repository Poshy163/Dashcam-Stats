"""Bounded targeted reprocessing, interrupted requests and stable history."""

import asyncio
import os
import time
from contextvars import ContextVar
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func, insert, select

from app.db.models import JobState, ProcessingJob, Recording, RecordingState
from app.db.session import get_engine, session_scope
from app.workers import bulk, queue


async def _seed(session, n):
    now = datetime.now(UTC)
    await session.execute(
        insert(Recording.__table__),
        [
            {
                "filename": f"{i}.ts",
                "rel_path": f"{i}.ts",
                "processed_at": now,
                "state": RecordingState.COMPLETED,
                "plate_revision": "plates-v4",
                "telemetry_point_count": 42,
                "telemetry_review_state": "source_requested" if i == 0 else "checked",
            }
            for i in range(n)
        ],
    )
    await session.commit()


async def test_targeted_preview_is_read_only_and_preserves_review_and_pause(
    client, db_session, monkeypatch
):
    await _seed(db_session, 4)
    monkeypatch.setattr(queue, "is_paused", lambda: True)
    ids = list(await db_session.scalars(select(Recording.id).order_by(Recording.id)))
    previous = ProcessingJob(recording_id=ids[1], state=JobState.RUNNING)
    db_session.add(previous)
    await db_session.commit()
    body = {"stages": ["telemetry"], "only_outdated": True}
    preview = (await client.post("/api/reprocess/preview", json=body)).json()
    assert preview["queued"] == 0 and preview["matched"] == 3 and preview["skipped"] == 1
    assert preview["stage_counts"] == {"telemetry": 3, "detection": 3, "plates": 3, "summarise": 3}
    assert await db_session.scalar(select(func.count()).select_from(ProcessingJob)) == 1
    result = (await client.post("/api/reprocess", json=body)).json()
    assert result["queued"] == 3 and result["paused"]
    rows = list(
        await db_session.scalars(select(ProcessingJob).order_by(ProcessingJob.recording_id))
    )
    assert rows[0].result == {"telemetry_review": "source_requested"}
    await db_session.refresh(previous)
    assert previous.state == JobState.RUNNING
    assert await db_session.scalar(select(func.min(Recording.telemetry_point_count))) == 42


async def test_interrupted_repair_restarts_without_a_duplicate(db_session, monkeypatch):
    await _seed(db_session, 9)
    monkeypatch.setattr(bulk, "BATCH_SIZE", 3)
    original = bulk._append_jobs
    batches = 0

    async def stop_after_first(*args, **kwargs):
        nonlocal batches
        batches += 1
        await original(*args, **kwargs)
        if batches == 2:
            raise asyncio.CancelledError

    options = {"stages": ["plates"], "only_failed": False, "only_outdated": True}
    monkeypatch.setattr(bulk, "_append_jobs", stop_after_first)
    with pytest.raises(asyncio.CancelledError):
        async with session_scope() as session:
            await bulk.targeted_reprocess(session, **options)
    monkeypatch.setattr(bulk, "_append_jobs", original)
    async with session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(ProcessingJob)) == 3
        assert (
            await session.scalar(
                select(func.count()).where(Recording.plate_revision == "plates-v4")
            )
            == 9
        )

    async def resume():
        async with session_scope() as session:
            return await bulk.targeted_reprocess(session, **options)

    results = await asyncio.gather(resume(), resume())
    assert sum(r["queued"] for r in results) == 6
    assert await db_session.scalar(select(func.count()).select_from(ProcessingJob)) == 9
    assert await db_session.scalar(select(func.count(ProcessingJob.recording_id.distinct()))) == 9


async def test_projection_and_statement_budget(client, db_session):
    """Opt into the larger measurement with DASHCAM_REPAIR_TEST_ROWS=25000."""
    n = int(os.getenv("DASHCAM_REPAIR_TEST_ROWS", "1000"))
    await _seed(db_session, n)
    engine = get_engine().sync_engine
    measuring = ContextVar("measuring", default=False)
    statements = 0
    started = None
    transactions = []
    reads = []

    def observe(_conn, _cursor, statement, *args):
        nonlocal statements, started
        if measuring.get():
            statements += 1
            assert "recordings.probe_json" not in statement
            if statement.startswith("BEGIN IMMEDIATE"):
                started = time.perf_counter()

    def committed(_conn):
        nonlocal started
        if measuring.get() and started is not None:
            transactions.append(time.perf_counter() - started)
            started = None

    async def monitor():
        while True:
            t = time.perf_counter()
            response = await client.get("/api/jobs/stats")
            assert response.status_code == 200
            reads.append(time.perf_counter() - t)
            await asyncio.sleep(0.003)

    event.listen(engine, "before_cursor_execute", observe)
    event.listen(engine, "commit", committed)
    monitor_task = asyncio.create_task(monitor())
    try:
        measuring.set(True)
        start = time.perf_counter()
        response = await client.post(
            "/api/reprocess", json={"stages": ["plates"], "only_outdated": True}
        )
        elapsed = time.perf_counter() - start
        assert response.status_code == 200 and response.json()["queued"] == n
    finally:
        measuring.set(False)
        event.remove(engine, "before_cursor_execute", observe)
        event.remove(engine, "commit", committed)
        monitor_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
    print(
        f"rows={n} statements={statements} elapsed={elapsed:.3f}s longest_precommit={max(transactions, default=0) * 1000:.1f}ms concurrent_stats={len(reads)} max_stats={max(reads, default=0) * 1000:.1f}ms"
    )
    assert statements <= 10 * (-(-n // bulk.BATCH_SIZE)) + 10
    assert await db_session.scalar(select(func.count(ProcessingJob.recording_id.distinct()))) == n
