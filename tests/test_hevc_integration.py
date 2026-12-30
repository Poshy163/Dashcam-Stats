"""Exercise the real HEVC worker, file swap, scanner, and web remux on disposable footage."""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.settings_service import get_settings_service
from app.db.models import HevcArchive, Recording, RecordingState, StageState, utcnow
from app.hardware.ffmpeg import probe
from app.media import hevc_archive, hevc_store
from app.media.playback import ensure_playable
from app.scanner.discovery import Scanner
from app.scanner.fingerprint import fingerprint_file


def _front_clip(executable: str, path: Path) -> None:
    # Q30 front recordings have an AAC mono stream first and variable-rate,
    # full-range AVC video. Keep the synthetic 16:9 frames small for CI.
    encoders = subprocess.check_output([executable, "-v", "error", "-encoders"], timeout=15)
    if not shutil.which("ffprobe") or not all(e in encoders for e in (b"libx264", b"libx265")):
        pytest.skip("Requires ffprobe and both software video encoders")
    subprocess.run(
        [
            executable,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30:d=3",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=8000:d=3",
            "-map",
            "1:a",
            "-map",
            "0:v",
            "-c:a",
            "aac",
            "-vf",
            "select='not(eq(mod(n,5),3))'",
            "-fps_mode:v",
            "passthrough",
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            "-preset",
            "ultrafast",
            "-profile:v",
            "baseline",
            "-crf",
            "9",
            "-color_range",
            "pc",
            "-mpegts_copyts",
            "1",
            "-muxdelay",
            "0",
            "-f",
            "mpegts",
            str(path),
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("retry", [False, True])
async def test_real_hevc_backfill_preserves_analysis_and_skips_protected_clips(
    retry,
    db_session,
    app_config,
    ffmpeg_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings_service()
    await settings.set_many(
        {
            "scanner.settle_seconds": 0,
            "storage.min_expected_files": 2,
            "storage.require_mountpoint": False,
        }
    )
    # Isolate process-wide background signals without bypassing the opt-in or
    # the database checks for queued work, protected files and settled analysis.
    monkeypatch.setattr(hevc_archive, "_transfers_active", lambda: False)
    monkeypatch.setattr(hevc_archive.queue, "is_paused", lambda: False)
    monkeypatch.setattr("app.media.hevc_thermal.held", lambda: False)
    root = app_config.footage_dir
    clip = root / "20261230171100_camera_0.ts"
    protected = root / "20261230171200_camera_0.ts"
    _front_clip(ffmpeg_path, clip)
    shutil.copyfile(clip, protected)
    original_hash, original_size = hevc_store.digest(clip), clip.stat().st_size
    scan = Scanner(root)
    assert (await scan.scan()).new == 2
    rows = (await db_session.scalars(select(Recording).order_by(Recording.filename))).all()
    regular, locked = rows
    processed = utcnow()
    for row in rows:
        row.state = RecordingState.COMPLETED
        row.processed_at = processed
        row.metadata_state = row.telemetry_state = StageState.DONE
        row.detection_state = row.plate_state = StageState.DONE
        row.telemetry_revision = "preserve"
        row.max_speed_kmh = 74.5
        row.video_codec = "h264"
        row.has_audio = True
        row.audio_codec = "aac"
    locked.protected = True
    await db_session.commit()
    before = await ensure_playable(clip, regular.id, video_codec="h264")
    assert before.from_cache and (await probe(before.path)).video_codec == "h264"
    cancel = threading.Event()
    assert not await hevc_archive.process_one(cancel)
    assert hevc_store.digest(clip) == original_hash
    await settings.set("storage.hevc_enabled", True)
    if retry:
        # Force the first decision, then run the actual CPU retry end to end.
        def size_miss(*args, **kwargs):
            raise hevc_archive.CodecRejected("size_savings")

        with monkeypatch.context() as patch:
            patch.setattr(hevc_archive, "transcode", size_miss)
            assert await hevc_archive.process_one(cancel)
        assert hevc_store.digest(clip) == original_hash
        await settings.set("storage.hevc_cpu_retry", True)
        assert await hevc_archive.process_one(cancel, cpu_slot=0)
    else:
        assert await hevc_archive.process_one(cancel)
    job = await db_session.get(HevcArchive, regular.id)
    assert job and job.state == "completed", job.detail if job else None
    assert job.evidence["source_hash"] == original_hash
    assert job.evidence["output_hash"] == hevc_store.digest(clip)
    assert job.evidence["frames"] == 72
    assert job.evidence["ssim"] >= hevc_archive.MIN_SSIM
    assert job.evidence["savings"] >= hevc_archive.MIN_SAVINGS
    assert hevc_store.archive_identity(clip) == (original_size, *hevc_store.identity(clip))
    assert not hevc_store.archiving(clip) and not list(root.glob("*.partial"))
    await db_session.commit()

    rescanned = await scan.scan()
    assert rescanned.seen == 2
    assert rescanned.changed == rescanned.new == rescanned.missing == rescanned.errors == 0
    await db_session.refresh(regular)
    assert regular.state == RecordingState.COMPLETED and regular.processed_at == processed
    assert regular.telemetry_revision == "preserve" and regular.max_speed_kmh == 74.5
    assert regular.video_codec == "hevc"
    assert regular.fingerprint == await fingerprint_file(
        clip, settings.get_nowait("scanner.fingerprint_bytes")
    )
    assert (
        regular.fingerprint_size_bytes == regular.size_bytes == clip.stat().st_size < original_size
    )
    assert regular.fingerprint_mtime_ns == regular.mtime_ns == clip.stat().st_mtime_ns
    after = await ensure_playable(clip, regular.id, video_codec=regular.video_codec)
    assert after.from_cache and after.path != before.path
    playable = await probe(after.path)
    assert playable.video_codec == "hevc" and playable.audio_codec == "aac"
    assert b"hvc1" in after.path.read_bytes()
    assert not await hevc_archive.process_one(cancel)
    assert await db_session.get(HevcArchive, locked.id) is None
    assert hevc_store.digest(protected) == original_hash
    assert hevc_store.digest(clip) == job.evidence["output_hash"]
    stats = await hevc_archive.status(db_session)
    assert stats["completed"] == 1 and stats["eligible"] == 0
    assert stats["saved_bytes"] == original_size - regular.size_bytes
    if retry:
        assert stats["cpu_retry"]["completed"] == 1
        assert stats["cpu_retry"]["eligible"] == 0
        assert job.evidence["verified_digest"] == hevc_store.digest(clip)
