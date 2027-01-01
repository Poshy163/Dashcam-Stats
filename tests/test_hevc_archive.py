"""Publication boundaries on a disposable library, including both crash windows."""

import asyncio
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import update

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
            len(BEFORE),
            len(AFTER),
            1500,
            0.991,
            1 - len(AFTER) / len(BEFORE),
            60,
            60,
            1920,
            1080,
            verified_digest=store.digest(target),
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
    assert (await get_status())["eta_samples"] == 1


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
    assert result.json()["skip_reasons"] == result.json()["error_reasons"] == []
    assert result.json()["eta_seconds"] == 0
    assert result.json()["eta_samples"] == 0


def test_eta_includes_current_clip_and_pacing_but_never_blends_encoders():
    active = {"encoder": "hevc_vaapi", "started_unix_s": 96.0}
    recent = [
        {"encoder": "libx265", "elapsed_s": 138},
        {"encoder": "hevc_vaapi", "elapsed_s": 15},
        {},
        {"encoder": "hevc_vaapi", "elapsed_s": 25},
        {"encoder": "hevc_vaapi", "elapsed_s": -1},
    ]
    estimate = archive._eta(recent, active, 4, 100)
    assert estimate == {"eta_samples": 2, "eta_encoder": "hevc_vaapi", "eta_seconds": None}
    recent.insert(0, {"encoder": "hevc_vaapi", "elapsed_s": 20})
    assert archive._eta(recent, active, 4, 100)["eta_seconds"] == 4 * 21 + 16
    assert archive._eta(recent, active, 0, 150)["eta_seconds"] == 1
    assert archive._eta(recent, None, 4, 100)["eta_seconds"] == 84
    assert archive._eta(recent, None, 0, 100)["eta_seconds"] == 0


async def test_eta_uses_skips_and_ignores_untimed_legacy_rows(source, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("quality")

    monkeypatch.setattr(archive, "transcode", reject)
    assert await tick()
    result = await get_status()
    assert result["eta_samples"] == 1 and result["eta_encoder"] == "libx265"
    async with session_scope() as session:
        row = await session.get(HevcArchive, source[1])
        row.evidence = {"path": source[0].name}
    assert (await get_status())["eta_samples"] == 0


@pytest.fixture
async def intel_worker(source, monkeypatch):
    from app.workers import runtime

    device = "/dev/dri/renderD128"
    hardware = {
        "gpu": {"vendor": "Intel"},
        "decode": {"vaapi_available": True, "vaapi_device": device},
    }
    monkeypatch.setattr(runtime, "hardware_snapshot", lambda: hardware)
    monkeypatch.setattr(archive, "gpu_context_failed", lambda: False)
    monkeypatch.setattr(archive, "gpu_backend_disabled", lambda: None)
    monkeypatch.setattr(archive, "_gpu_retry_at", 0)
    assert archive._intel_device() == device
    return hardware


@pytest.mark.parametrize("blocked", ["failed", "disabled", "other_vendor", "cpu_assist", "off"])
async def test_intel_fallback_without_touching_gpu(source, intel_worker, monkeypatch, blocked):
    if blocked == "failed":
        monkeypatch.setattr(archive, "gpu_context_failed", lambda: True)
    elif blocked == "disabled":
        monkeypatch.setattr(archive, "gpu_backend_disabled", lambda: "failed")
    elif blocked == "other_vendor":
        intel_worker["gpu"]["vendor"] = "other"
    elif blocked == "cpu_assist":
        monkeypatch.setattr(archive.roles, "is_cpu_assist", lambda: True)
    else:
        await get_settings_service().set("storage.hevc_intel", False)
    assert archive._intel_device() is None


async def test_archive_intel_is_independent_of_analysis_decode(source, intel_worker):
    settings = get_settings_service()
    await settings.set_many(
        {"processing.hardware_acceleration": False, "processing.decoder_preference": "cpu"}
    )
    assert archive._intel_device() == "/dev/dri/renderD128"
    assert await tick()
    assert (await get_status())["intel_completed"] == 1
    assert settings.get_nowait("processing.hardware_acceleration") is False
    assert settings.get_nowait("processing.decoder_preference") == "cpu"


@pytest.mark.parametrize("reason,second", [("quality", 27), ("size_savings", 28)])
async def test_intel_retry_and_verified_accounting(
    source, intel_worker, monkeypatch, reason, second
):
    src, rid = source
    original = archive.transcode
    attempts = []

    def encode(path, target, **kwargs):
        assert kwargs["min_ssim"] == 0.97 and kwargs["min_savings"] == 0.10
        assert kwargs["vaapi_device"] == "/dev/dri/renderD128"
        attempts.append((kwargs["qp"], kwargs["high_effort"]))
        if len(attempts) == 1:
            raise CodecRejected(reason)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", encode)
    assert await tick()
    assert attempts == [(28, False), (second, True)]
    assert src.read_bytes() == AFTER
    assert (await get_status())["intel_completed"] == 1
    async with session_scope() as session:
        proof = (await session.get(HevcArchive, rid)).evidence
        assert proof["encoder"] == "hevc_vaapi" and proof["qp"] == second
        assert proof["elapsed_s"] > 0 and proof["high_effort"]
        assert "crf" not in proof


async def test_intel_repeated_rejection_keeps_original(source, intel_worker, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("size_savings" if kwargs["high_effort"] else "quality")

    monkeypatch.setattr(archive, "transcode", reject)
    assert await tick()
    assert not await tick()
    assert source[0].read_bytes() == BEFORE
    status = await get_status()
    assert status["skipped"] == 1 and status["intel_completed"] == 0


async def test_intel_failure_falls_back_and_cools_down(source, intel_worker, monkeypatch):
    original = archive.transcode

    def encode(path, target, **kwargs):
        if kwargs.get("vaapi_device"):
            raise RuntimeError("ffmpeg_failed")
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", encode)
    assert await tick()
    assert archive._intel_device() is None
    async with session_scope() as session:
        proof = (await session.get(HevcArchive, source[1])).evidence
        assert proof["encoder"] == "libx265" and "qp" not in proof
    status = await get_status()
    assert status["completed"] == 1 and status["intel_completed"] == 0


@pytest.mark.parametrize("interrupt", ["analysis", "backup", "shutdown"])
async def test_intel_yields_and_retries_original(source, intel_worker, monkeypatch, interrupt):
    src, rid = source
    launched, stopped = asyncio.Event(), asyncio.Event()
    original = archive.transcode

    async def runner(cmd, output, cancel):
        launched.set()
        while not cancel():
            await asyncio.sleep(0.01)
        stopped.set()
        raise RuntimeError("cancelled")

    def encode(path, target, **kwargs):
        with target.open("xb") as output:
            kwargs["run_gpu"](["ffmpeg"], output)

    monkeypatch.setattr(archive, "run_archive_encoder", runner)
    monkeypatch.setattr(archive, "transcode", encode)
    task = asyncio.create_task(tick())
    await asyncio.wait_for(launched.wait(), timeout=10)
    try:
        assert (await get_status())["encoder"] == "hevc_vaapi"
        if interrupt == "analysis":
            async with session_scope() as session:
                session.add(ProcessingJob(recording_id=rid))
        elif interrupt == "backup":
            monkeypatch.setattr(archive, "_transfers_active", lambda: True)
        else:
            task.cancel()
        if interrupt == "shutdown":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert not await asyncio.wait_for(task, timeout=5)
        assert stopped.is_set() and src.read_bytes() == BEFORE
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    if interrupt == "analysis":
        async with session_scope() as session:
            await session.execute(
                update(ProcessingJob)
                .where(ProcessingJob.recording_id == rid)
                .values(state="COMPLETED")
            )
    elif interrupt == "backup":
        monkeypatch.setattr(archive, "_transfers_active", lambda: False)
    else:
        assert await tick()  # recover the interrupted intent before a retry
    assert not list(src.parent.glob("*.partial"))
    assert (await get_status())["eligible"] == 1
    monkeypatch.setattr(archive, "transcode", original)
    assert await tick()
    assert src.read_bytes() == AFTER


@pytest.fixture
async def pair(source, intel_worker, monkeypatch):
    first, rid = source
    second = first.with_name(first.name.replace("camera_0.ts", "camera_1.ts"))
    second.write_bytes(BEFORE)
    size, mtime = store.identity(second)
    async with session_scope() as session:
        rear = Recording(
            filename=second.name,
            rel_path=second.name,
            state=RecordingState.COMPLETED,
            metadata_state=StageState.DONE,
            telemetry_state=StageState.DONE,
            detection_state=StageState.DONE,
            plate_state=StageState.DONE,
            video_codec="h264",
            processed_at=utcnow(),
            fingerprint=await fingerprint_file(second),
            size_bytes=size,
            mtime_ns=mtime,
            fingerprint_size_bytes=size,
            fingerprint_mtime_ns=mtime,
        )
        session.add(rear)
        await session.flush()
        second_id = rear.id
    monkeypatch.setattr(archive, "_pair_retry_at", 0)
    return [(first, rid), (second, second_id)]


async def test_parallel_archive_has_two_distinct_intents_and_one_shared_timer(pair, monkeypatch):
    original = archive.transcode
    ready = threading.Barrier(2, timeout=10)
    release = threading.Event()
    calls = {}

    def encode(path, target, **kwargs):
        calls[path] = (target, kwargs["qp"])
        assert kwargs["low_power"] and kwargs["high_effort"]
        ready.wait()
        assert release.wait(timeout=10)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", encode)
    task = asyncio.create_task(tick())
    try:
        async with asyncio.timeout(12):
            while len(calls) != 2 and not task.done():
                await asyncio.sleep(0.02)
        assert len(calls) == 2
        status = await get_status()
        assert status["running"] == 2 and status["eligible"] == 0 and status["parallel_active"]
        assert status["eta_parallel"] and status["eta_seconds"] is None
        assert len({v[0] for v in calls.values()}) == 2
        assert [calls[path][1] for path, _ in pair] == [28, 27]
    finally:
        release.set()
        await task
    status = await get_status()
    assert status["parallel_completed"] == 2 and status["parallel_fallbacks"] == 0
    assert status["eta_batches"] == 1 and status["eta_samples"] == 2
    assert status["intel_completed"] == 2 and not status["parallel_active"]
    assert all(path.read_bytes() == AFTER for path, _ in pair)
    async with session_scope() as session:
        jobs = [await session.get(HevcArchive, rid) for _, rid in pair]
        for key in ("batch_id", "started_unix_s"):
            assert jobs[0].evidence[key] == jobs[1].evidence[key]
        assert jobs[0].evidence["token"] != jobs[1].evidence["token"]


@pytest.mark.parametrize(
    "failure", ["quality", "size_savings", "ffmpeg_failed", "verification_failed", "cpu", "never"]
)
async def test_fallback_is_bounded_to_the_failed_clip(pair, monkeypatch, failure):
    original = archive.transcode
    front, rear = pair[0][0], pair[1][0]
    calls = []
    inspections = {}

    def encode(path, target, **kwargs):
        assert inspections.setdefault(path, kwargs["inspection"]) is kwargs["inspection"]
        calls.append((path, kwargs.get("low_power", False), kwargs.get("vaapi_device")))
        if path == rear:
            if failure == "never":
                raise CodecRejected("size_savings")
            if failure == "cpu" and kwargs.get("vaapi_device"):
                raise RuntimeError("ffmpeg_failed")
            if kwargs.get("low_power"):
                if failure in ("quality", "size_savings"):
                    raise CodecRejected(failure)
                raise RuntimeError(failure)
            assert front.read_bytes() == AFTER
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", encode)
    assert await tick()
    status = await get_status()
    assert status["parallel_completed"] == 1 and status["parallel_fallbacks"] == 1
    assert status["errors"] == 0 and status["eta_batches"] == 1
    assert front.read_bytes() == AFTER
    assert rear.read_bytes() == (BEFORE if failure == "never" else AFTER)
    assert sum(entry[0] == front for entry in calls) == 1
    assert len(calls) == (4 if failure in ("never", "cpu") else 3)
    assert inspections[front] is not inspections[rear]
    if failure == "cpu":
        assert status["intel_completed"] == 1 and calls[-1][2] is None
    if failure == "ffmpeg_failed":
        assert archive._pair_retry_at > 0 and archive._intel_device()
    assert not await tick()


@pytest.mark.parametrize("cause", ["backup", "analysis", "pause", "shutdown", "off"])
async def test_parallel_preemption_drains_both_threads(pair, monkeypatch, cause):
    began, ended = set(), set()
    ready = threading.Barrier(2, timeout=10)

    def encode(path, target, **kwargs):
        target.write_bytes(AFTER)
        began.add(path)
        ready.wait()
        try:
            for _ in range(500):
                if kwargs["cancel"]():
                    raise RuntimeError("cancelled")
                threading.Event().wait(0.01)
            raise AssertionError("encoder did not yield")
        finally:
            ended.add(path)

    monkeypatch.setattr(archive, "transcode", encode)
    task = asyncio.create_task(tick())
    try:
        async with asyncio.timeout(10):
            while len(began) < 2 and not task.done():
                await asyncio.sleep(0.02)
        assert len(began) == 2
        if cause == "analysis":
            async with session_scope() as session:
                session.add(ProcessingJob(recording_id=pair[0][1]))
        elif cause == "backup":
            monkeypatch.setattr(archive, "_transfers_active", lambda: True)
        elif cause == "pause":
            monkeypatch.setattr(archive.queue, "is_paused", lambda: True)
        elif cause == "off":
            await get_settings_service().set("storage.hevc_parallel", False)
        if cause == "shutdown":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await tick()
            assert await tick()
        else:
            assert not await asyncio.wait_for(task, timeout=8)
        assert ended == began
        assert not archive.intel_media_lock().locked()
        assert all(path.read_bytes() == BEFORE for path, _ in pair)
        assert not list(pair[0][0].parent.glob("*.partial"))
        status = await get_status()
        assert status["running"] == status["completed"] == status["errors"] == 0
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_opt_out_runs_only_one_intel_clip(pair):
    await get_settings_service().set("storage.hevc_parallel", False)
    assert await tick()
    status = await get_status()
    assert status["intel_completed"] == status["eligible"] == 1
    assert not status["parallel_completed"] and not status["eta_parallel"]


async def test_modified_verified_candidate_never_replaces_original(pair, monkeypatch):
    original = archive.transcode
    first = pair[0][0]

    def encode(path, target, **kwargs):
        report = original(path, target, **kwargs)
        verified = store.digest(target)
        if path == first:
            target.write_bytes(b"x" * len(AFTER))
        return replace(report, verified_digest=verified)

    monkeypatch.setattr(archive, "transcode", encode)
    assert await tick()
    assert first.read_bytes() == BEFORE and pair[1][0].read_bytes() == AFTER
    assert (await get_status())["eligible"] == 1
    assert not list(first.parent.glob("*.partial"))


async def test_temporary_gpu_contention_does_not_promote_pair_to_cpu(pair, monkeypatch):
    calls = []

    def encode(path, target, **kwargs):
        calls.append(kwargs.get("low_power"))
        raise RuntimeError("gpu_unavailable")

    monkeypatch.setattr(archive, "transcode", encode)
    assert not await tick()
    assert calls == [True, True]
    assert (await get_status())["eligible"] == 2
    assert all(path.read_bytes() == BEFORE for path, _ in pair)


async def test_temporary_serial_gpu_contention_leaves_work_eligible(
    source, intel_worker, monkeypatch
):
    def busy(path, target, **kwargs):
        assert kwargs["vaapi_device"]
        raise RuntimeError("gpu_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "transcode", busy)
        assert not await tick()
    assert source[0].read_bytes() == BEFORE
    assert (await get_status())["eligible"] == 1 and archive._intel_device()
    assert await tick()
    assert source[0].read_bytes() == AFTER


@pytest.mark.parametrize("mode", ["software", "intel", "fallback", "missing"])
async def test_serial_digest_is_required_after_metadata_probe(
    source, intel_worker, monkeypatch, mode
):
    if mode == "software":
        await get_settings_service().set("storage.hevc_intel", False)
    encode, probe = archive.transcode, archive.probe
    calls = []

    def produce(path, target, **kwargs):
        calls.append(bool(kwargs.get("vaapi_device")))
        if mode == "fallback" and calls[-1]:
            raise CodecRejected("video_layout")
        result = encode(path, target, **kwargs)
        return replace(result, verified_digest="") if mode == "missing" else result

    async def change(path):
        meta = await probe(path)
        if mode != "missing":
            path.write_bytes(AFTER[::-1])
        return meta

    monkeypatch.setattr(archive, "transcode", produce)
    monkeypatch.setattr(archive, "probe", change)
    assert not await tick()
    assert calls == ([True, False] if mode == "fallback" else [mode != "software"])
    assert source[0].read_bytes() == BEFORE and not store.archive_identity(source[0])
    assert (await get_status())["eligible"] == 1
    assert not list(source[0].parent.glob("*.partial"))


async def test_non_encoder_timeouts_do_not_disable_intel(pair, monkeypatch):
    calls = []

    def fail(path, target, **kwargs):
        calls.append(kwargs["low_power"])
        if path == pair[0][0]:
            raise archive.MediaFailure(
                "ffmpeg_timeout", "source_probe_failed", "timeout", None, 120
            )
        if kwargs["low_power"]:
            raise CodecRejected("size_savings")
        raise archive.MediaFailure("ffmpeg_timeout", "quality_check_failed", "timeout", None, 600)

    monkeypatch.setattr(archive, "transcode", fail)
    assert not await tick()
    assert sorted(calls) == [False, True, True]
    assert archive._intel_device() and not archive._pair_retry_at
    status = await get_status()
    assert {f["stage"] for f in status["history"]["recent_failures"]} == {
        "source_probe",
        "comparison",
    }
    assert status["errors"] == 2
    assert all(path.read_bytes() == BEFORE for path, _ in pair)


async def test_same_size_candidate_replacement_after_journaling_is_never_published(
    source, monkeypatch
):
    src, _ = source
    set_state = archive._set_state

    async def replace_after_journal(job, state, detail=None):
        await set_state(job, state, detail)
        if state == "publishing":
            target = store.Swap(src, job.evidence["token"]).target
            original_stat = target.stat()
            replacement = target.with_suffix(".tampered")
            replacement.write_bytes(AFTER[::-1])
            os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            os.replace(replacement, target)

    monkeypatch.setattr(archive, "_set_state", replace_after_journal)
    assert not await tick()
    assert src.read_bytes() == BEFORE and not store.archiving(src)
    assert (await get_status())["eligible"] == 1
    assert not list(src.parent.glob("*.partial"))


async def test_failed_source_diagnostic_does_not_waste_another_encode(pair, monkeypatch):
    original = archive.transcode
    calls = []

    def fail(path, target, **kwargs):
        calls.append(path)
        if path == pair[0][0]:
            error = archive.VerificationFailed("quality_check_failed")
            error.diagnostic["source_decode"] = "failed"
            raise error
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", fail)
    assert await tick()
    assert len(calls) == 2 and pair[0][0].read_bytes() == BEFORE
    assert pair[1][0].read_bytes() == AFTER
    assert (await get_status())["errors"] == 1


async def test_primary_software_fallback_shares_the_thermal_limit_and_cpu_slot(
    source, intel_worker, monkeypatch
):
    await get_settings_service().set("storage.hevc_cpu_retry", True)
    original = archive.transcode
    calls = []

    def fallback(path, target, **kwargs):
        if kwargs.get("vaapi_device"):
            raise CodecRejected("video_layout")
        calls.append(path)
        assert kwargs["retry_hold"] is archive.hevc_thermal.held
        assert not kwargs["cpu_retry"]
        assert archive.try_acquire(archive.shared_state.run_dir() / "hevc-x265.lock") is None
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", fallback)
    monkeypatch.setattr(archive.hevc_thermal, "held", lambda: True)
    assert not await tick()
    assert calls == [] and source[0].read_bytes() == BEFORE
    monkeypatch.setattr(archive.hevc_thermal, "held", lambda: False)
    with archive.try_acquire(archive.shared_state.run_dir() / "hevc-x265.lock"):
        assert not await tick()
    assert calls == [] and (await get_status())["eligible"] == 1
    assert await tick()
    assert calls == [source[0]] and source[0].read_bytes() == AFTER


async def test_cpu_retry_yields_to_queued_analysis(pair, monkeypatch):
    entered = threading.Event()

    def encode(path, target, **kwargs):
        if kwargs.get("vaapi_device"):
            raise RuntimeError("ffmpeg_failed")
        entered.set()
        for _ in range(400):
            if kwargs["cancel"]():
                raise RuntimeError("cancelled")
            threading.Event().wait(0.02)
        raise AssertionError("CPU fallback blocked analysis")

    monkeypatch.setattr(archive, "transcode", encode)
    task = asyncio.create_task(tick())
    try:
        assert await asyncio.to_thread(entered.wait, 8)
        async with session_scope() as session:
            session.add(ProcessingJob(recording_id=pair[0][1]))
        assert not await asyncio.wait_for(task, timeout=5)
        status = await get_status()
        assert status["running"] == status["errors"] == 0
        assert all(path.read_bytes() == BEFORE for path, _ in pair)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_failure_breakdown_preserves_originals_and_distinguishes_stages(pair, monkeypatch):
    front, rear = pair[0][0], pair[1][0]

    def fail(path, target, **kwargs):
        if path == front:
            raise CodecRejected("quality")
        raise archive.VerificationFailed("output_probe_failed")

    monkeypatch.setattr(archive, "transcode", fail)
    assert await tick()
    status = await get_status()
    assert status["skipped"] == status["errors"] == 1
    assert status["skip_reasons"] == [{"reason": "quality", "count": 1}]
    assert status["error_reasons"] == [{"reason": "output_probe_failed", "count": 1}]
    assert status["parallel_fallbacks"] == 2
    assert status["cpu_retry"]["errors"] == 0
    assert front.read_bytes() == rear.read_bytes() == BEFORE
