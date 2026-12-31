"""Only verified footage can be published, repaired or discarded."""

import asyncio
import os
import time
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.core.paths import relative_to_footage, resolve_footage_path
from app.core.settings_service import SettingValidationError, get_settings_service
from app.damaged_policy import apply_damaged_policy
from app.db.models import (
    HevcArchive,
    JobKind,
    JobState,
    ProcessingJob,
    Recording,
    RecordingState,
    StageState,
)
from app.db.session import session_scope
from app.ingest import puller
from app.ingest.models import DeltaPlan, RemoteFile, UnitInfo
from app.media import hevc_store
from app.pipeline.stages import STAGE_ORDER, STAGES, StageResult
from app.retention.safety import SafetyReport
from app.scanner import fingerprint
from app.scanner.discovery import Scanner, queue_unprocessed
from app.workers import queue
from app.workers.worker import ActiveJob, WorkerPool


def _write(path, data):
    path.write_bytes(data)
    os.utime(path, (time.time() - 3600,) * 2)


async def _indexed(session, path):
    _write(path, b"original")
    summary = await Scanner().scan()
    assert not summary.errors
    return (await session.scalars(select(Recording))).one()


async def test_recording_paths_are_relative_to_the_indexed_library(db_session, temp_dirs):
    _, root = temp_dirs
    nested = root / "trip"
    nested.mkdir()
    (root / "clip.ts").write_bytes(b"other")
    settings = get_settings_service()
    await settings.set("general.footage_dir", str(nested))
    rec = await _indexed(db_session, nested / "clip.ts")
    assert relative_to_footage(nested / "clip.ts") == rec.rel_path == "clip.ts"
    assert resolve_footage_path(rec.rel_path, must_exist=True).read_bytes() == b"original"
    with pytest.raises(SettingValidationError, match="already indexed"):
        await settings.reset("general.footage_dir")
    with pytest.raises(SettingValidationError, match="already indexed"):
        await settings.set("general.footage_dir", str(root))
    assert await settings.footage_dir() == nested


async def test_queued_generation_waits_until_the_new_bytes_have_settled(db_session, temp_dirs):
    path = temp_dirs[1] / "clip.ts"
    rec = await _indexed(db_session, path)
    assert await queue_unprocessed(db_session) == 1
    await db_session.commit()
    old = rec.fingerprint
    _write(path, b"newly completed footage")
    assert (await Scanner().scan()).unsettled == 1
    await db_session.refresh(rec)
    assert rec.state == RecordingState.SETTLING
    assert await queue.claim_next(db_session, "worker") is None
    await db_session.commit()
    assert (await Scanner().scan()).changed == 1
    await db_session.refresh(rec)
    assert rec.fingerprint != old and rec.size_bytes == rec.fingerprint_size_bytes
    assert await queue_unprocessed(db_session) == 0
    assert (await queue.claim_next(db_session, "worker")).recording_id == rec.id


@pytest.mark.parametrize("replace", [False, True])
async def test_targeted_job_only_reuses_analysis_of_the_same_generation(
    db_session, temp_dirs, monkeypatch, replace
):
    path = temp_dirs[1] / "clip.ts"
    rec = await _indexed(db_session, path)
    rec.state = RecordingState.COMPLETED
    rec.processed_at = datetime.now(UTC)
    fields = {
        "metadata": "metadata_state",
        "telemetry": "telemetry_state",
        "detection": "detection_state",
        "plates": "plate_state",
    }
    for name, field in fields.items():
        setattr(rec, field, StageState.DONE)

        async def stage(session, recording, *, progress, name=name, field=field):
            setattr(recording, field, StageState.DONE)
            return StageResult(name, True)

        monkeypatch.setitem(STAGES, name, stage)

    await queue.enqueue(
        db_session,
        rec.id,
        kind=JobKind.REPROCESS,
        stages=["plates"],
        force=True,
        preserve_recording_state=True,
    )
    await db_session.commit()
    if replace:
        _write(path, b"new recording at the old path")
        assert (await Scanner().scan()).unsettled == 1
        assert (await Scanner().scan()).changed == 1
    assert await queue_unprocessed(db_session) == 0
    job = await queue.claim_next(db_session, "worker")
    assert job.stages == ["plates"]
    await db_session.commit()

    active = ActiveJob(job.id, rec.id, rec.filename, attempt_id=job.attempt_id)
    report = await WorkerPool()._process(rec.id, job.stages, active)
    assert report.ok
    expected = STAGE_ORDER if replace else ("plates", "summarise")
    assert tuple(stage.name for stage in report.stages) == expected
    await db_session.refresh(rec)
    assert rec.state == RecordingState.COMPLETED
    assert all(getattr(rec, field) == StageState.DONE for field in fields.values())
    # A retry after a partial run must pick up the remaining stages of the new clip.
    await db_session.refresh(job)
    assert job.stages == (None if replace else ["plates"])


@pytest.mark.parametrize("manual", [False, True])
async def test_replacement_forgets_only_policy_owned_suppression(db_session, temp_dirs, manual):
    path = temp_dirs[1] / "clip.ts"
    rec = await _indexed(db_session, path)
    rec.state = RecordingState.INVALID
    rec.ignored = manual
    rec.protected = True
    rec.probe_json = {"source_unusable": True, "source_damaged": True}
    assert await apply_damaged_policy(db_session, rec, action="hide") == "hidden"
    await db_session.commit()
    _write(path, b"newly restored healthy footage")
    assert (await Scanner().scan()).unsettled == 1
    assert (await Scanner().scan()).changed == 1
    await db_session.refresh(rec)
    assert rec.ignored == manual and rec.protected
    assert not rec.probe_json and rec.state == RecordingState.DISCOVERED
    assert await queue_unprocessed(db_session) == int(not manual)


@pytest.mark.parametrize("reason", ["locked", "protected", "event", "same_size", "changed"])
async def test_damage_removal_requires_current_unprotected_bytes(db_session, temp_dirs, reason):
    path = temp_dirs[1] / "clip.ts"
    rec = await _indexed(db_session, path)
    rec.state = RecordingState.INVALID
    rec.protected = reason == "protected"
    rec.event_type = "incident" if reason == "event" else None
    if reason == "locked":
        hevc_store.mark_locked(path)
    elif reason == "same_size":
        path.write_bytes(b"new file")
        os.utime(path, ns=(rec.mtime_ns, rec.mtime_ns))
    elif reason == "changed":
        _write(path, b"replacement")
        await db_session.commit()
        await Scanner().scan()
        await db_session.refresh(rec)
    before = path.read_bytes()
    assert (
        await apply_damaged_policy(
            db_session, rec, action="delete", safety=SafetyReport(ok=True, writable=True)
        )
        == "blocked"
    )
    assert path.read_bytes() == before and not rec.file_missing


@pytest.mark.parametrize("reason", ["late_protection", "swap", "camera_lock"])
async def test_damage_removal_rechecks_after_slow_read(db_session, temp_dirs, monkeypatch, reason):
    path = temp_dirs[1] / "clip.ts"
    rec = await _indexed(db_session, path)
    rec.state = RecordingState.INVALID
    await db_session.commit()
    original = fingerprint.fingerprint_file

    async def change_after_read(path, sample_bytes):
        digest = await original(path, sample_bytes)
        if reason == "late_protection":
            async with session_scope() as other:
                await other.execute(
                    update(Recording).where(Recording.id == rec.id).values(protected=True)
                )
        elif reason == "swap":
            replacement = path.with_suffix(".new")
            replacement.write_bytes(b"new file")
            os.utime(replacement, ns=(rec.mtime_ns, rec.mtime_ns))
            replacement.replace(path)
        else:
            hevc_store.mark_locked(path)
        return digest

    monkeypatch.setattr(fingerprint, "fingerprint_file", change_after_read)
    assert (
        await apply_damaged_policy(
            db_session, rec, action="delete", safety=SafetyReport(ok=True, writable=True)
        )
        == "blocked"
    )
    assert path.read_bytes() == (b"new file" if reason == "swap" else b"original")
    assert not rec.file_missing


@pytest.mark.parametrize("reason", ["unrelated", "locked", "protected", "job", "prefix"])
async def test_truncated_repair_requires_unchanged_unprotected_prefix(
    db_session, temp_dirs, reason
):
    root = temp_dirs[1]
    path = root / "clip.ts"
    rec = await _indexed(db_session, path)
    if reason == "locked":
        hevc_store.mark_locked(path)
    if reason == "protected":
        rec.protected = True
    if reason == "job":
        db_session.add(ProcessingJob(recording_id=rec.id, state=JobState.QUEUED))
    await db_session.commit()
    stage = root / ".ingest_staging"
    stage.mkdir()
    payload = b"different recording" if reason == "unrelated" else b"original and more"
    (stage / path.name).write_bytes(payload)
    token = puller._run_lifecycle.set(puller._RunLifecycle(datetime.now(UTC)))
    try:
        saved = await asyncio.to_thread(puller.commit, stage, root, {path.name: len(payload)})
    finally:
        puller._run_lifecycle.reset(token)
    if reason == "prefix":
        assert saved == [path.name] and path.read_bytes() == payload
    else:
        assert saved == [] and path.read_bytes() == b"original"
        assert (stage / ".conflicts" / path.name).read_bytes() == payload


async def test_only_deliberate_matching_removals_suppress_camera_fetch(db_session, temp_dirs):
    root = temp_dirs[1]
    remote = [RemoteFile(f"clip{i}.ts", 4, 1) for i in range(10)]
    for item in remote:
        _write(root / item.name, b"data")
    assert (await Scanner().scan()).new == 10
    (root / remote[0].name).unlink()
    assert (await Scanner().scan()).missing == 1
    rec = await db_session.scalar(select(Recording).where(Recording.file_missing.is_(True)))

    async def pending():
        return puller.delta(
            remote,
            root,
            camera="both",
            skip_active_s=0,
            already_seen=await puller._deliberately_removed(),
        ).files

    assert await pending() == [remote[0]]
    rec.state = RecordingState.DELETED
    await db_session.commit()
    assert await pending() == []
    remote[0] = RemoteFile(rec.filename, 12, 10)
    assert await pending() == [remote[0]]
    rec.video_codec = "hevc"
    db_session.add(
        HevcArchive(
            recording_id=rec.id,
            state="completed",
            source_bytes=12,
            output_bytes=4,
            source_fingerprint="prior",
            evidence={},
        )
    )
    await db_session.commit()
    assert await pending() == []


async def test_reappearing_source_rechecks_fingerprint_even_when_stat_matches(
    db_session, temp_dirs
):
    root = temp_dirs[1]
    path = root / "clip.ts"
    rec = await _indexed(db_session, path)
    rec.state = RecordingState.COMPLETED
    old = rec.fingerprint
    await db_session.commit()
    _write(root / "remaining.ts", b"present")
    path.unlink()
    assert (await Scanner().scan()).missing == 1
    path.write_bytes(b"new file")
    os.utime(path, ns=(rec.mtime_ns, rec.mtime_ns))
    assert (await Scanner().scan()).changed == 1
    await db_session.refresh(rec)
    assert rec.fingerprint != old and rec.state == RecordingState.DISCOVERED
    assert not rec.file_missing and rec.deleted_at is None


async def test_empty_share_with_existing_index_blocks_camera_writes(db_session, temp_dirs):
    root = temp_dirs[1]
    await get_settings_service().set("storage.require_mountpoint", False)
    assert (await puller._footage_is_safe_to_write(root))[0]
    await _indexed(db_session, root / "clip.ts")
    (root / "clip.ts").unlink()
    assert not (await puller._footage_is_safe_to_write(root))[0]


def test_staging_cleanup_cannot_follow_a_redirected_directory(tmp_path):
    outside = tmp_path / "source"
    outside.mkdir()
    original = outside / "clip.ts"
    original.write_bytes(b"original")
    staging = tmp_path / ".ingest_staging"
    try:
        staging.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating a directory symlink needs additional privileges")
    with pytest.raises(OSError, match="redirected ingest staging"):
        puller._clean(staging)
    with pytest.raises(OSError, match="redirected ingest staging"):
        puller.commit(staging, tmp_path, {original.name: 8})
    assert original.read_bytes() == b"original"


async def test_orphan_rescue_observes_disk_reserve_and_reports_backlog(
    db_session, temp_dirs, monkeypatch
):
    root = temp_dirs[1]
    item = RemoteFile("pre_20260812115900_camera_1.ts", 2048, 0, "/card/DCIM")
    monkeypatch.setattr(puller.adb, "list_orphan_partials", AsyncMock(return_value=[item]))
    monkeypatch.setattr(puller, "_free_bytes", lambda _: 0)
    move = AsyncMock()
    monkeypatch.setattr(puller, "_move", move)
    backlog = DeltaPlan(backlog_files=2, backlog_bytes=1024)
    result = await puller._rescue_partials(
        UnitInfo("demo", source="/card/DCIM/Video"),
        staging=root / ".ingest_staging",
        footage=root,
        host="demo",
        port=1,
        timeout_s=5,
        unit_now=10000,
        backlog=backlog,
    )
    move.assert_not_awaited()
    assert result == ([], [], {})
    assert (backlog.backlog_files, backlog.backlog_bytes) == (3, 3072)
