"""Queue and event edits are conditional on the source and a durable commit."""

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select, text, update

from app.db.models import JobState, Journey, ProcessingJob, Recording, RecordingState
from app.db.session import session_scope
from app.media.hevc_store import publication_lock
from app.workers import queue

AT = datetime(2026, 8, 4, 7, tzinfo=UTC)


def _recording(name, **kwargs):
    kwargs.setdefault("state", RecordingState.COMPLETED)
    return Recording(
        filename=name,
        rel_path=name,
        processed_at=AT,
        telemetry_revision="old",
        telemetry_point_count=42,
        distance_m=123,
        **kwargs,
    )


@pytest.mark.sqlite_only
async def test_commit_failure_cannot_send_success(db_session, temp_dirs):
    (temp_dirs[1] / "event.ts").write_bytes(b"clip")
    from app.main import app

    async with session_scope() as session:
        rec = _recording("event.ts", size_bytes=4)
        session.add(rec)
        await session.flush()
        # Both writes can flush. Only the eventual COMMIT raises a constraint error.
        await session.execute(
            text(
                "CREATE TABLE bad_commit (rid INTEGER REFERENCES recordings(id) "
                "DEFERRABLE INITIALLY DEFERRED)"
            )
        )
        for name, clause in (
            ("protection", "UPDATE OF protected ON recordings"),
            ("enqueue", "INSERT ON processing_jobs"),
        ):
            await session.execute(
                text(
                    f"CREATE TRIGGER fail_{name} AFTER {clause} BEGIN "
                    "INSERT INTO bad_commit (rid) VALUES (-1); END"
                )
            )
    # The default transport re-raises even an exception *after* the response.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        url = f"/api/recordings/{rec.id}"
        for response in (
            await client.patch(f"{url}/event", json={"protected": True}),
            await client.post(f"{url}/reprocess", json={}),
        ):
            assert response.status_code == 500, response.text
            assert response.json()["error"]["code"] == "internal_error"
    async with session_scope() as session:
        assert not (await session.get(Recording, rec.id)).protected
        assert await session.scalar(select(ProcessingJob.id)) is None


async def test_protection_conflicts_with_an_active_unlink(client, temp_dirs):
    _, root = temp_dirs
    path = root / "event.ts"
    path.write_bytes(b"clip")
    async with session_scope() as session:
        rec = _recording(path.name, size_bytes=4, mtime_ns=path.stat().st_mtime_ns)
        session.add(rec)
    url = f"/api/recordings/{rec.id}/event"
    with publication_lock(path):
        assert (await client.patch(url, json={"protected": True})).status_code == 409
    async with session_scope() as session:
        assert not (await session.get(Recording, rec.id)).protected
    assert (await client.patch(url, json={"protected": True})).json()["protected"]
    async with session_scope() as session:
        assert (await session.get(Recording, rec.id)).protected


async def test_paused_journey_reprocess_preserves_history_and_skips_unavailable_sources(
    client, temp_dirs, monkeypatch
):
    monkeypatch.setattr(queue, "is_paused", lambda: True)
    _, root = temp_dirs
    present = root / "ok.ts"
    present.write_bytes(b"clip")
    async with session_scope() as session:
        mixed = Journey(started_at=AT, ended_at=AT, distance_m=234)
        history = Journey(started_at=AT, ended_at=AT, distance_m=456)
        session.add_all([mixed, history])
        await session.flush()
        good = _recording(
            present.name, journey_id=mixed.id, mtime_ns=present.stat().st_mtime_ns, size_bytes=4
        )
        missing = [
            _recording(
                "retired.ts", journey_id=history.id, file_missing=True, state=RecordingState.DELETED
            ),
            _recording("missing.ts", journey_id=mixed.id, file_missing=True),
            _recording("hidden.ts", journey_id=mixed.id, ignored=True),
            _recording("not-on-disk.ts", journey_id=mixed.id, size_bytes=4, mtime_ns=1),
            _recording("growing.ts", journey_id=mixed.id, state=RecordingState.SETTLING),
        ]
        session.add_all([good, *missing])
    for rec in missing:
        assert (
            await client.post(f"/api/recordings/{rec.id}/reprocess", json={})
        ).status_code == 409
    for journey, count, skipped in ((history, 0, 1), (mixed, 1, 4)):
        response = await client.post(f"/api/journeys/{journey.id}/reprocess", json={})
        assert response.status_code == 200
        body = response.json()
        assert (body["queued"], body["skipped"], body["paused"]) == (count, skipped, True)
    async with session_scope() as session:
        assert (await session.scalars(select(ProcessingJob.recording_id))).all() == [good.id]
        for old in [good, *missing]:
            row = await session.get(Recording, old.id)
            assert (row.state, row.journey_id, row.distance_m) == (old.state, old.journey_id, 123)
            assert (row.telemetry_point_count, row.telemetry_revision) == (42, "old")
        assert (await session.get(Journey, history.id)).distance_m == 456
        assert (await session.get(Journey, mixed.id)).distance_m == 234
    assert (await client.get(f"/api/journeys/{history.id}")).status_code == 200


async def test_changed_source_is_rechecked_inside_the_write_lock(client, monkeypatch):
    async with session_scope() as session:
        rec = _recording("race.ts")
        session.add(rec)

    async def mark_missing(recording):
        async with session_scope() as writer:
            await writer.execute(
                update(Recording).where(Recording.id == recording.id).values(file_missing=True)
            )
        return True

    monkeypatch.setattr(queue, "source_available", mark_missing)
    assert (await client.post(f"/api/recordings/{rec.id}/reprocess", json={})).status_code == 409
    async with session_scope() as session:
        assert await session.scalar(select(ProcessingJob.id)) is None
        assert (await session.get(Recording, rec.id)).telemetry_point_count == 42


async def test_retry_only_one_failed_or_cancelled_job_per_available_recording(client, temp_dirs):
    (temp_dirs[1] / "ok.ts").write_bytes(b"clip")
    async with session_scope() as session:
        rec = _recording("ok.ts", size_bytes=4)
        missing = _recording("gone.ts", file_missing=True)
        session.add_all([rec, missing])
        await session.flush()
        jobs = [
            ProcessingJob(
                recording_id=rec.id,
                state=state,
                worker_id="old",
                finished_at=AT,
                result={"old": True},
                progress=0.99,
                attempts=3,
                started_at=AT,
                heartbeat_at=AT,
            )
            for state in (JobState.FAILED, JobState.CANCELLED)
        ]
        stale = [
            ProcessingJob(state=state, worker_id="keep", result={"old": True})
            for state in (JobState.RUNNING, JobState.QUEUED, JobState.COMPLETED)
        ]
        stale.append(
            ProcessingJob(
                recording_id=missing.id,
                state=JobState.FAILED,
                worker_id="keep",
                result={"old": True},
            )
        )
        session.add_all([*jobs, *stale])
    for j in stale:
        assert (await client.post(f"/api/jobs/{j.id}/retry")).status_code == 409
    responses = await asyncio.gather(*(client.post(f"/api/jobs/{j.id}/retry") for j in jobs))
    assert sorted(r.status_code for r in responses) == [200, 409]
    success = next(r.json() for r in responses if r.status_code == 200)
    assert success["state"] == "queued" and success["progress"] == 0
    assert (await client.post(f"/api/jobs/{success['id']}/retry")).status_code == 409
    async with session_scope() as session:
        for old in stale:
            row = await session.get(ProcessingJob, old.id)
            assert (row.state, row.worker_id, row.result) == (old.state, "keep", {"old": True})
        row = await session.get(ProcessingJob, success["id"])
        assert (row.state, row.attempts, row.progress) == (JobState.QUEUED, 0, 0)
        assert (
            row.worker_id
            is row.started_at
            is row.finished_at
            is row.heartbeat_at
            is row.result
            is None
        )
