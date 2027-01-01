"""Ignored failed recordings can leave QUEUED rows which analysis will never claim."""

import threading
from datetime import timedelta

from sqlalchemy import select

from app.core.settings_service import get_settings_service
from app.db.models import JobState, ProcessingJob, Recording, RecordingState, StageState, utcnow
from app.db.session import session_scope
from app.hardware.ffmpeg import ProbeResult
from app.media import hevc_archive as archive
from app.media import hevc_store as store
from app.media.hevc_codec import CodecReport
from app.scanner.discovery import Scanner


async def test_deferred_jobs_yield_until_runnable_but_running_jobs_always_preempt(db_session):
    rec = Recording(
        rel_path="clip.ts",
        filename="clip.ts",
        state=RecordingState.QUEUED,
        size_bytes=10,
        mtime_ns=5,
        fingerprint_size_bytes=10,
        fingerprint_mtime_ns=5,
    )
    db_session.add(rec)
    await db_session.flush()
    job = ProcessingJob(recording_id=rec.id, state=JobState.QUEUED)
    db_session.add(job)

    async def pending():
        await db_session.flush()
        return await db_session.scalar(archive._analysis_pending())

    assert await pending()
    for field, unavailable in (
        ("file_missing", True),
        ("state", RecordingState.DELETED),
        ("state", RecordingState.SETTLING),
        ("mtime_ns", 6),
        ("size_bytes", 11),
    ):
        prior = getattr(rec, field)
        setattr(rec, field, unavailable)
        assert not await pending()
        job.state = JobState.RUNNING
        assert await pending()
        job.state = JobState.QUEUED
        setattr(rec, field, prior)
    job.not_before = utcnow() + timedelta(minutes=2)
    assert not await pending()
    job.not_before = utcnow() - timedelta(seconds=1)
    assert await pending()
    job.recording_id = None
    assert await pending()


async def test_ignored_queued_jobs_do_not_starve_other_recordings(
    db_session, temp_dirs, monkeypatch
):
    root = temp_dirs[1]
    await get_settings_service().set_many(
        {
            "scanner.settle_seconds": 0,
            "storage.require_mountpoint": False,
            "storage.hevc_enabled": True,
        }
    )
    monkeypatch.setattr(archive.queue, "is_paused", lambda: False)
    monkeypatch.setattr(archive, "_transfers_active", lambda: False)
    for index in range(6):
        (root / f"20261230120{index}00_camera_0.ts").write_bytes(bytes([index]) * 940)
    assert (await Scanner(root).scan()).new == 6
    ready, *ignored = (await db_session.scalars(select(Recording).order_by(Recording.id))).all()
    ready.state = RecordingState.COMPLETED
    ready.processed_at = utcnow()
    ready.metadata_state = ready.telemetry_state = StageState.DONE
    ready.detection_state = ready.plate_state = StageState.DONE
    ready.video_codec = "h264"
    jobs = []
    for row in ignored:
        row.ignored = True
        row.state = RecordingState.FAILED
        jobs.append(ProcessingJob(recording_id=row.id, state=JobState.QUEUED))
    db_session.add_all(jobs)
    await db_session.commit()

    async def status():
        async with session_scope() as session:
            return await archive.status(session)

    stop = threading.Event()
    # A single running job must block, even on a now-ignored row. A queued
    # non-ignored job must also block, including a retry of a failed recording.
    for is_ignored, state in ((True, JobState.RUNNING), (False, JobState.QUEUED)):
        ignored[0].ignored = is_ignored
        jobs[0].state = state
        await db_session.commit()
        assert (await status())["analysis_active"]
        assert not await archive.process_one(stop)

    # A pending job for the candidate itself still excludes that recording.
    ignored[0].ignored = True
    own_job = ProcessingJob(
        recording_id=ready.id, state=JobState.QUEUED, not_before=utcnow() + timedelta(minutes=2)
    )
    db_session.add(own_job)
    await db_session.commit()
    assert not (await status())["analysis_active"]
    assert (await status())["eligible"] == 0
    assert not await archive.process_one(stop)
    own_job.state = JobState.COMPLETED
    await db_session.commit()

    def encode(path, target, **kwargs):
        assert path == root / ready.filename
        target.write_bytes(b"h" * 376)
        return CodecReport(940, 376, 1500, 0.99, 0.6, 60, 60, 1920, 1080, store.digest(target))

    async def inspect(path):
        return ProbeResult(path, size_bytes=376, video_codec="hevc", width=1920, height=1080)

    monkeypatch.setattr(archive, "transcode", encode)
    monkeypatch.setattr(archive, "probe", inspect)
    before = await status()
    assert not before["analysis_active"] and before["eligible"] == 1
    assert await archive.process_one(stop)
    assert (await status())["completed"] == 1
    assert not await archive.process_one(stop)
    async with session_scope() as session:
        queued = await session.scalars(
            select(ProcessingJob.recording_id).where(ProcessingJob.state == JobState.QUEUED)
        )
        assert set(queued) == {row.id for row in ignored}
