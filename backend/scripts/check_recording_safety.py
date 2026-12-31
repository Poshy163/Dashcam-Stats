"""Exercise worker and deletion guards in a separate process with synthetic files.

Run from the service container with python backend/scripts/check_recording_safety.py.
This starts no app server, scheduler, archive, camera or background worker.
"""

import asyncio
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path


async def trial(temp_dir: str) -> None:
    root = Path(temp_dir).resolve()
    media = root / "clips"
    media.mkdir()
    os.environ.pop("DASHCAM_DATABASE_URL", None)
    os.environ.update(DASHCAM_DATA_DIR=str(root), DASHCAM_FOOTAGE_DIR=str(media))
    from app.config import get_config

    config = get_config()
    if config.db_path != root / "dashcam.db" or config.footage_dir != media or config.database_url:
        raise RuntimeError("Refusing to use a non-temporary database or library")
    from app.core.paths import library_root
    from app.core.settings_service import init_settings_service, shutdown_settings_service
    from app.db.models import JobState, ProcessingJob, Recording, RecordingState
    from app.db.session import dispose_engine, get_session_factory, init_db, session_scope
    from app.retention.planner import RetentionCandidate, RetentionPlan, bind_sources, execute
    from app.retention.safety import SafetyReport
    from app.workers import queue

    try:
        await init_db()
        await init_settings_service(get_session_factory())
        if library_root() != media:
            raise RuntimeError("The trial library is not isolated")
        source = media / "test.ts"
        source.write_bytes(b"1234")
        async with session_scope() as session:
            recording = Recording(
                filename=source.name,
                rel_path=source.name,
                state=RecordingState.COMPLETED,
                size_bytes=4,
                telemetry_point_count=42,
            )
            session.add(recording)
            await session.flush()
            recording_id = recording.id
            job = await queue.enqueue(session, recording_id, preserve_recording_state=True)
        async with session_scope() as session:
            old_attempt = await queue.claim_next(session, "same")
            old_attempt.heartbeat_at = datetime.now(UTC) - timedelta(days=1)
        async with session_scope() as session:
            assert await queue.reclaim_stale(session) == 1
            replacement = await queue.claim_next(session, "same")
            assert replacement.attempt_id != old_attempt.attempt_id
        async with session_scope() as session:
            assert (
                await queue.heartbeat(
                    session, job.id, attempt_id=old_attempt.attempt_id, progress=0.98
                )
                is None
            )
            await queue.complete(session, old_attempt, {"old": True})
            current = await session.get(ProcessingJob, job.id)
            assert (
                current.state == JobState.RUNNING
                and current.progress == 0
                and current.attempt_id == replacement.attempt_id
            )
            await queue.complete(session, current, {"new": True})
        async with session_scope() as session:
            assert (await session.get(ProcessingJob, job.id)).result == {"new": True}
            recording = await session.get(Recording, recording_id)
            assert recording.telemetry_point_count == 42
            plan = RetentionPlan(
                candidates=[RetentionCandidate(recording_id, source.name, source.name, 4, None)],
                deletion_enabled=True,
                safety=SafetyReport(ok=True, writable=True),
            )
            await bind_sources(plan)
            assert plan.root == str(media) and plan.candidates[0].legacy_fingerprint
            old = source.stat()
            source.write_bytes(b"5678")
            os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
            result = await execute(session, plan, dry_run=False, trigger="scratch")
            assert (
                result.deleted_count == 0
                and source.read_bytes() == b"5678"
                and not recording.file_missing
            )
            recording.protected = True
            await session.commit()
            protected_plan = RetentionPlan(
                candidates=[RetentionCandidate(recording_id, source.name, source.name, 4, None)],
                deletion_enabled=True,
                safety=SafetyReport(ok=True, writable=True),
            )
            await bind_sources(protected_plan)
            result = await execute(session, protected_plan, dry_run=False, trigger="scratch")
            assert result.deleted_count == 0 and source.exists() and not recording.file_missing

            # Positive control. The preceding checks must not pass simply because
            # the scratch directory or the test recording could never be removed.
            recording.protected = False
            await session.commit()
            result = await execute(session, protected_plan, dry_run=False, trigger="scratch")
            assert result.deleted_count == 1 and not source.exists() and recording.file_missing
            assert recording.telemetry_point_count == 42
    finally:
        await shutdown_settings_service()
        await dispose_engine()


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("The recording safety checks require assertions")
    with tempfile.TemporaryDirectory(prefix="dashcam-trial-") as scratch:
        asyncio.run(trial(scratch))
    assert not Path(scratch).exists()
    print("PASS: rejected expired attempt, completed new attempt, retained history")
    print(
        "PASS: same-stat replacement spared, protected clip spared, control removed and scratch cleaned"
    )
