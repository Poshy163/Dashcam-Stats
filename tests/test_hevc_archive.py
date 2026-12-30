"""Publication boundaries on a disposable library, including both crash windows."""

import threading
from pathlib import Path

import pytest

from app.core.settings_service import get_settings_service
from app.db.models import HevcArchive, ProcessingJob, Recording, RecordingState, StageState, utcnow
from app.db.session import session_scope
from app.hardware.ffmpeg import ProbeResult
from app.media import hevc_archive as archive
from app.media import hevc_store as store
from app.media.hevc_codec import CodecRejected, CodecReport
from app.scanner.fingerprint import fingerprint_file

BEFORE = b"recording" * 500
AFTER = b"hevc" * 400


@pytest.fixture
async def source(db_session, temp_dirs, monkeypatch):
    root = temp_dirs[1]
    settings = get_settings_service()
    await settings.set_many(
        {
            "general.footage_dir": str(root),
            "storage.require_mountpoint": False,
            "storage.min_expected_files": 1,
            "storage.hevc_enabled": True,
        }
    )
    monkeypatch.setattr(archive.queue, "is_paused", lambda: False)
    monkeypatch.setattr(archive, "_transfers_active", lambda: False)
    src = root / "20261230100449_camera_0.ts"
    src.write_bytes(BEFORE)
    size, mtime = store.identity(src)
    rec = Recording(
        rel_path=src.name,
        filename=src.name,
        size_bytes=size,
        mtime_ns=mtime,
        state=RecordingState.COMPLETED,
        metadata_state=StageState.DONE,
        telemetry_state=StageState.DONE,
        detection_state=StageState.DONE,
        plate_state=StageState.SKIPPED,
        processed_at=utcnow(),
        vehicle_count=7,
        fingerprint=await fingerprint_file(src),
        fingerprint_size_bytes=size,
        fingerprint_mtime_ns=mtime,
        video_codec="h264",
    )
    db_session.add(rec)
    await db_session.commit()

    def encode(path, target, **kwargs):
        assert not kwargs["cancel"]()
        assert path.read_bytes() == BEFORE
        target.write_bytes(AFTER)
        return CodecReport(
            len(BEFORE), len(AFTER), 1500, 0.991, 1 - len(AFTER) / len(BEFORE), 60, 60, 1920, 1080
        )

    async def inspect(path):
        return ProbeResult(
            str(path), size_bytes=len(AFTER), video_codec="hevc", width=1920, height=1080
        )

    monkeypatch.setattr(archive, "transcode", encode)
    monkeypatch.setattr(archive, "probe", inspect)
    return src, rec.id


async def tick():
    return await archive.process_one(threading.Event())


async def get_status():
    async with session_scope() as session:
        return await archive.status(session)


async def test_archive_replaces_once_and_keeps_recording_identity(source):
    src, rid = source
    assert (await get_status())["eligible"] == 1
    assert await tick()
    assert not await tick()
    assert src.read_bytes() == AFTER
    assert not store.archiving(src)
    assert store.archive_identity(src) == (len(BEFORE), *store.identity(src))
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        assert rec.vehicle_count == 7 and rec.state == RecordingState.COMPLETED
        assert rec.fingerprint == await fingerprint_file(src)
        assert (rec.fingerprint_size_bytes, rec.fingerprint_mtime_ns) == store.identity(src)
    assert (await get_status())["saved_bytes"] == len(BEFORE) - len(AFTER)


@pytest.mark.parametrize(
    "reason",
    [
        "setting",
        "pause",
        "backup",
        "lock",
        "event",
        "protected",
        "queued",
        "missing",
        "ignored",
        "processing",
        "unanalysed",
        "hevc",
    ],
)
async def test_veto_preserves_source(source, reason, monkeypatch):
    src, rid = source
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        if reason == "setting":
            await get_settings_service().set("storage.hevc_enabled", False)
        elif reason == "pause":
            monkeypatch.setattr(archive.queue, "is_paused", lambda: True)
        elif reason == "backup":
            monkeypatch.setattr(archive, "_transfers_active", lambda: True)
        elif reason == "lock":
            store.mark_locked(src)
        elif reason == "event":
            rec.event_type = "collision"
        elif reason == "protected":
            rec.protected = True
        elif reason == "queued":
            session.add(ProcessingJob(recording_id=rid))
        elif reason == "missing":
            rec.file_missing = True
        elif reason == "ignored":
            rec.ignored = True
        elif reason == "processing":
            rec.state = RecordingState.PROCESSING
        elif reason == "unanalysed":
            rec.telemetry_state = StageState.PENDING
        elif reason == "hevc":
            rec.video_codec = "hevc"
    await tick()
    assert src.read_bytes() == BEFORE and not store.archiving(src)
    assert store.archive_identity(src) is None
    assert (await get_status())["completed"] == 0


async def test_rejected_file_is_not_retried_endlessly(source, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("quality")

    monkeypatch.setattr(archive, "transcode", reject)
    assert await tick()
    assert not await tick()
    status = await get_status()
    assert status["skipped"] == 1 and status["last_reason"] == "quality"
    assert source[0].read_bytes() == BEFORE


async def test_protected_during_encode_is_not_swapped(source, monkeypatch):
    src, rid = source
    inspect = archive.probe

    async def protect(path):
        async with session_scope() as session:
            (await session.get(Recording, rid)).protected = True
        return await inspect(path)

    monkeypatch.setattr(archive, "probe", protect)
    assert not await tick()
    assert src.read_bytes() == BEFORE and not store.archiving(src)
    assert not list(src.parent.glob("*.partial"))


class PowerLoss(BaseException):
    pass


@pytest.mark.parametrize("stage", ["before_rename", "after_rename", "committed", "receipt_saved"])
async def test_recover_at_each_commit_boundary(source, monkeypatch, stage):
    src, rid = source
    publish = store.Swap.publish
    finish = store.Swap.finish

    def crash_publish(swap, *args):
        if stage == "before_rename":
            raise PowerLoss
        publish(swap, *args)
        if stage == "after_rename":
            raise PowerLoss

    def crash_finish(swap, *args):
        if stage == "committed":
            raise PowerLoss
        finish(swap, *args)
        raise PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(store.Swap, "publish", crash_publish)
        patch.setattr(store.Swap, "finish", crash_finish)
        with pytest.raises(PowerLoss):
            await tick()
    assert await tick()
    expect_old = stage in ("before_rename", "after_rename")
    assert src.read_bytes() == (BEFORE if expect_old else AFTER)
    assert not store.archiving(src)
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        assert rec.video_codec == ("h264" if expect_old else "hevc")
        assert rec.fingerprint == await fingerprint_file(src)
        job = await session.get(HevcArchive, rid)
        assert job is None if expect_old else job.state == "completed"
    assert not list(src.parent.glob("*.partial"))


async def test_protection_at_final_check_pins_original(source, monkeypatch):
    src, rid = source
    finish = archive._finish

    async def protect(swap, job):
        async with session_scope() as session:
            (await session.get(Recording, rid)).protected = True
        await finish(swap, job)

    monkeypatch.setattr(archive, "_finish", protect)
    assert await tick()
    assert store.archiving(src)
    assert next(src.parent.glob("*.original")).read_bytes() == BEFORE
    assert (await get_status())["last_reason"] == "original_retained"
    assert not await tick()


def test_publication_lock_is_separate_from_singleton(app_config):
    path = Path("x.ts")
    with (
        store.publication_lock(),
        store.publication_lock(path),
        pytest.raises(TimeoutError),
        store.publication_lock(path),
    ):
        pytest.fail("concurrent publication")


async def test_archive_status_route(client):
    result = await client.get("/api/retention/hevc")
    assert result.status_code == 200
    assert result.json()["enabled"] is False
    assert result.json()["completed"] == 0
