"""Single-worker CPU retries and recovery of both former slots on a disposable share."""

import asyncio
import threading

import pytest
from test_hevc_archive import AFTER, BEFORE, PowerLoss, get_status, tick
from test_hevc_archive import intel_worker as intel_worker
from test_hevc_archive import pair as pair
from test_hevc_archive import source as source

from app.core.settings_service import get_settings_service
from app.db.models import HevcArchive, ProcessingJob, Recording
from app.db.session import session_scope
from app.media import hevc_archive as archive
from app.media import hevc_store as store
from app.media.hevc_codec import CodecRejected

KEY = "storage.hevc_cpu_retry"


@pytest.fixture(autouse=True)
def cool_cpu(monkeypatch):
    monkeypatch.setattr("app.media.hevc_thermal.held", lambda: False)


async def retry(slot=0):
    return await archive.process_one(threading.Event(), cpu_slot=slot)


@pytest.fixture
async def missed(source, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("size_savings")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "transcode", reject)
        assert await tick()
    return source


async def test_opt_in_retries_unchanged_source_once(missed, monkeypatch):
    src, rid = missed
    status = await get_status()
    assert not status["cpu_retry"]["enabled"]
    assert status["cpu_retry"]["eligible"] == 1 and not await retry()
    assert status["cpu_retry"]["arrivals"] == 1 and status["cpu_retry"]["decisions"] == 0
    assert not await tick()
    await get_settings_service().set(KEY, True)
    original = archive.transcode
    calls = []

    def inspect(path, target, **kwargs):
        calls.append(kwargs)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", inspect)
    assert not await retry(1)
    assert await retry()
    assert not await retry() and not await tick()
    assert len(calls) == 1 and calls[0]["cpu_retry"] and calls[0]["crf"] == 26.7
    assert calls[0]["retry_hold"] is archive.hevc_thermal.held
    assert calls[0]["min_ssim"] == 0.97 and calls[0]["min_savings"] == 0.1
    assert src.read_bytes() == AFTER
    status = await get_status()
    cpu = status["cpu_retry"]
    assert cpu["completed"] == status["completed"] == 1
    assert cpu["worker_limit"] == 1
    assert cpu["arrivals"] == cpu["decisions"] == 1
    assert cpu["net_per_hour"] == 0 and cpu["drain_eta_seconds"] is None
    assert cpu["saved_bytes"] == status["saved_bytes"] == len(BEFORE) - len(AFTER)
    assert cpu["eta_samples"] == status["eta_samples"] == 1
    assert cpu["eligible"] == cpu["running"] == status["skipped"] == 0
    async with session_scope() as session:
        row = await session.get(HevcArchive, rid)
        assert row.evidence["cpu_slot"] == 0
        assert row.evidence["primary"]["crf"] == archive.CRF


async def test_split_worker_thermal_status_uses_fresh_main_heartbeat(missed, monkeypatch):
    await get_settings_service().set(KEY, True)
    monkeypatch.setattr(archive.roles, "runs_analysis", lambda: False)
    sample = {"temperature_c": 84, "thermal_state": "cooling"}
    heartbeat = {"hevc_thermal": sample}

    def read(name, *, max_age_s):
        assert name == "worker" and max_age_s == 6
        return heartbeat

    monkeypatch.setattr(archive.shared_state, "read", read)
    cpu = (await get_status())["cpu_retry"]
    assert cpu["temperature_c"] == 84 and cpu["thermal_state"] == "cooling"
    assert (cpu["worker_limit"], cpu["pause_c"], cpu["resume_c"]) == (1, 87, 82)
    heartbeat.clear()
    cpu = (await get_status())["cpu_retry"]
    assert cpu["temperature_c"] is None and cpu["thermal_state"] == "sensor_unavailable"


async def test_high_temperature_holds_only_cpu_and_preserves_skip(missed, monkeypatch):
    src, _ = missed
    await get_settings_service().set(KEY, True)
    monkeypatch.setattr(archive.hevc_thermal, "held", lambda: True)
    monkeypatch.setattr(
        archive.hevc_thermal, "snapshot", lambda: {"temperature_c": 88, "thermal_state": "cooling"}
    )
    assert not await retry()
    cpu = (await get_status())["cpu_retry"]
    assert cpu["eligible"] == 1 and cpu["running"] == 0
    assert cpu["thermal_state"] == "cooling" and cpu["temperature_c"] == 88
    assert cpu["eta_seconds"] is None and cpu["clips_per_hour"] is None
    assert src.read_bytes() == BEFORE
    monkeypatch.setattr(archive.hevc_thermal, "held", lambda: False)
    assert await retry()
    assert src.read_bytes() == AFTER


@pytest.mark.parametrize("reason", ["size_savings", "quality", "frame_count", "audio_mismatch"])
async def test_second_miss_is_terminal(missed, reason, monkeypatch):
    await get_settings_service().set(KEY, True)

    def reject(*args, **kwargs):
        raise CodecRejected(reason)

    monkeypatch.setattr(archive, "transcode", reject)
    assert await retry()
    assert not await retry() and not await tick()
    status = await get_status()
    assert status["cpu_retry"]["skipped"] == status["skipped"] == 1
    assert status["cpu_retry"]["last_reason"] == reason
    assert status["skip_reasons"] == [{"reason": reason, "count": 1}]
    assert missed[0].read_bytes() == BEFORE


@pytest.mark.parametrize(
    "reason",
    [
        "protected",
        "ignored",
        "event",
        "source",
        "size",
        "path",
        "reason",
        "queued",
        "paused",
        "backup",
        "master",
        "locked",
        "changed",
    ],
)
async def test_retry_respects_eligibility_and_vetoes(missed, monkeypatch, reason):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        job = await session.get(HevcArchive, rid)
        if reason == "protected":
            rec.protected = True
        elif reason == "ignored":
            rec.ignored = True
        elif reason == "event":
            rec.event_type = "collision"
        elif reason == "source":
            job.source_fingerprint = "different"
        elif reason == "size":
            job.source_bytes += 1
        elif reason == "path":
            job.evidence = {**job.evidence, "path": "different"}
        elif reason == "reason":
            job.detail = "quality"
        elif reason == "queued":
            session.add(ProcessingJob(recording_id=rid))
        elif reason == "paused":
            monkeypatch.setattr(archive.queue, "is_paused", lambda: True)
        elif reason == "backup":
            monkeypatch.setattr(archive, "_transfers_active", lambda: True)
        elif reason == "master":
            await get_settings_service().set("storage.hevc_enabled", False)
        elif reason == "locked":
            store.mark_locked(src)
        elif reason == "changed":
            src.write_bytes(b"updated")

    def unexpected(*args, **kwargs):
        pytest.fail("ineligible CPU attempt")

    monkeypatch.setattr(archive, "transcode", unexpected)
    await retry()
    assert src.read_bytes() == (b"updated" if reason == "changed" else BEFORE)
    assert not store.archiving(src) and store.archive_identity(src) is None


@pytest.mark.parametrize("interrupt", ["backup", "disabled", "protected", "analysis"])
async def test_interruption_restores_exact_primary_skip(missed, monkeypatch, interrupt):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        before = await session.get(HevcArchive, rid)
    inspect = archive.probe

    async def interrupt_probe(path):
        if interrupt == "backup":
            monkeypatch.setattr(archive, "_transfers_active", lambda: True)
        if interrupt == "disabled":
            await get_settings_service().set(KEY, False)
        if interrupt == "protected":
            async with session_scope() as session:
                (await session.get(Recording, rid)).protected = True
        if interrupt == "analysis":
            async with session_scope() as session:
                session.add(ProcessingJob(recording_id=rid))
        return await inspect(path)

    monkeypatch.setattr(archive, "probe", interrupt_probe)
    assert not await retry()
    async with session_scope() as session:
        after = await session.get(HevcArchive, rid)
        assert after.state == "skipped" and after.detail == "size_savings"
        assert after.evidence == before.evidence and after.updated_at == before.updated_at
    assert src.read_bytes() == BEFORE and not list(src.parent.glob("*.partial"))
    assert (await get_status())["cpu_retry"]["eta_samples"] == 0


@pytest.mark.parametrize("old_slot", [0, 1])
@pytest.mark.parametrize(
    "stage", ["encoding", "before_rename", "after_rename", "committed", "receipt_saved"]
)
async def test_recovers_either_old_slot_even_after_disable(missed, monkeypatch, stage, old_slot):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    publish, finish = store.Swap.publish, store.Swap.finish

    def crash_encoding(path, target, **kwargs):
        target.write_bytes(b"interrupted")
        raise PowerLoss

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
        if stage == "encoding":
            patch.setattr(archive, "transcode", crash_encoding)
        patch.setattr(store.Swap, "publish", crash_publish)
        patch.setattr(store.Swap, "finish", crash_finish)
        with pytest.raises(PowerLoss):
            await retry()
    # The stored slot is the only difference between two-worker intents.
    async with session_scope() as session:
        row = await session.get(HevcArchive, rid)
        row.evidence = {**row.evidence, "cpu_slot": old_slot}
    assert not await tick() and not await retry(1)
    status = await get_status()
    assert status["running"] == 0 and status["cpu_retry"]["running"] == 1
    await get_settings_service().set(KEY, False)
    assert await retry()
    committed = stage in ("committed", "receipt_saved")
    assert src.read_bytes() == (AFTER if committed else BEFORE)
    assert not store.archiving(src) and not list(src.parent.glob("*.partial"))
    async with session_scope() as session:
        row = await session.get(HevcArchive, rid)
        assert row.state == ("completed" if committed else "skipped")
    status = await get_status()
    assert status["cpu_retry"]["eligible"] == int(not committed)
    assert status["cpu_retry"]["eta_samples"] == 0


async def test_competing_claims_and_primary_history(pair, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("size_savings")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "transcode", reject)
        assert await tick()
    await get_settings_service().set(KEY, True)
    front, rid = pair[0]
    rear = pair[1][0]
    status = await get_status()
    assert status["cpu_retry"]["eligible"] == 1 and status["parallel_fallbacks"] == 2
    assert status["cpu_retry"]["arrivals"] == 1  # Rear size misses never enter this queue.
    ready = asyncio.Barrier(2)
    claim = archive._claim_retry

    async def synchronize(*args):
        await asyncio.wait_for(ready.wait(), 10)
        return await claim(*args)

    monkeypatch.setattr(archive, "_claim_retry", synchronize)
    calls = []
    original = archive.transcode

    def count(path, target, **kwargs):
        calls.append(path)
        assert kwargs["cpu_retry"] and not kwargs.get("vaapi_device")
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", count)
    await asyncio.gather(retry(), retry())
    assert calls == [front] and rear.read_bytes() == BEFORE
    status = await get_status()
    assert status["parallel_fallbacks"] == 2
    assert status["eta_samples"] == 2 and status["eta_parallel"]
    assert status["cpu_retry"]["eta_samples"] == 1
    assert status["cpu_retry"]["eligible"] == 0


def test_cpu_locks_are_independent_and_exclusive(app_config):
    with (
        store.publication_lock(),
        store.publication_lock(cpu_slot=0),
        store.publication_lock(cpu_slot=1),
    ):
        assert (app_config.data_dir / "run/publication-locks/cpu-retry-0").is_file()
        for slot in [None, 0, 1]:
            with pytest.raises(TimeoutError), store.publication_lock(cpu_slot=slot):
                pytest.fail("overlapping archive ownership")


async def test_lifespan_owns_both_old_cpu_locks_with_one_retry_worker(app_config, monkeypatch):
    running = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def observe(stop, *, cpu_slot=None):
        running.append(cpu_slot)
        if len(running) == 2:
            started.set()
        await release.wait()
        return False

    monkeypatch.setattr(archive, "process_one", observe)
    async with archive.lifespan():
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert running.count(None) == running.count(0) == 1 and len(running) == 2
            for slot in (None, 0, 1):
                with pytest.raises(TimeoutError), store.publication_lock(cpu_slot=slot):
                    pytest.fail("archive lock released before worker finished")
        finally:
            release.set()
    for slot in (0, 1):
        with store.publication_lock(cpu_slot=slot):
            assert (app_config.data_dir / f"run/publication-locks/cpu-retry-{slot}").is_file()


async def test_matching_stat_with_conflicting_full_hash_is_rejected(missed):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        job = await session.get(HevcArchive, rid)
        assert job.evidence["source_hash"] == store.digest(src)
        job.evidence = {**job.evidence, "source_hash": "0" * 64}
    assert await retry()
    assert (await get_status())["cpu_retry"]["last_reason"] == "source_hash_changed"
    assert src.read_bytes() == BEFORE


async def test_cpu_failure_rolls_back_without_requeue(missed, monkeypatch):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    publish = store.Swap.publish

    def fail_after_rename(swap, *args):
        publish(swap, *args)
        raise OSError("simulated storage failure")

    monkeypatch.setattr(store.Swap, "publish", fail_after_rename)
    with pytest.raises(OSError):
        await retry()
    assert src.read_bytes() == BEFORE and not store.archiving(src)
    assert not await retry()
    status = await get_status()
    assert status["cpu_retry"]["errors"] == 1
    assert status["cpu_retry"]["last_reason"] == "publication_failed"


async def test_cpu_retry_is_bound_to_the_verified_digest(missed, monkeypatch):
    await get_settings_service().set(KEY, True)
    src, _ = missed
    probe = archive.probe

    async def change(path):
        result = await probe(path)
        path.write_bytes(AFTER[::-1])
        return result

    monkeypatch.setattr(archive, "probe", change)
    assert not await retry()
    assert src.read_bytes() == BEFORE and not store.archiving(src)
    assert (await get_status())["cpu_retry"]["eligible"] == 1


async def test_single_cpu_slot_can_run_alongside_both_intel_encoders(
    missed, intel_worker, monkeypatch
):
    """The second CPU retry must stay queued while both main encoders work."""
    src, rid = missed
    monkeypatch.setattr(archive, "_pair_retry_at", 0)
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        job = await session.get(HevcArchive, rid)
        for i in (1, 2, 3):
            other = src.with_name(f"2026123010045{i}_camera_0.ts")
            other.write_bytes(BEFORE)
            size, mtime = store.identity(other)
            row = Recording(
                rel_path=other.name,
                filename=other.name,
                state=rec.state,
                metadata_state=rec.metadata_state,
                telemetry_state=rec.telemetry_state,
                detection_state=rec.detection_state,
                plate_state=rec.plate_state,
                video_codec=rec.video_codec,
                processed_at=rec.processed_at,
                fingerprint=rec.fingerprint,
                size_bytes=size,
                mtime_ns=mtime,
                fingerprint_size_bytes=size,
                fingerprint_mtime_ns=mtime,
            )
            session.add(row)
            await session.flush()
            if i == 1:
                session.add(
                    HevcArchive(
                        recording_id=row.id,
                        state="skipped",
                        detail="size_savings",
                        source_fingerprint=row.fingerprint,
                        source_bytes=size,
                        evidence={**job.evidence, "path": other.name},
                    )
                )
    # The initial size miss cached a count before the fixture copies existed.
    archive.forget_tree_measurements()
    original = archive.transcode
    calls = {}
    release = threading.Event()

    def blocked(path, target, **kwargs):
        calls[path] = "cpu" if kwargs.get("cpu_retry") else kwargs.get("vaapi_device")
        assert release.wait(15)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", blocked)
    tasks = []
    try:
        async with asyncio.timeout(12):
            for work, expected in [(retry, 1), (tick, 3)]:
                tasks.append(asyncio.create_task(work()))
                while len(calls) < expected and not tasks[-1].done():
                    await asyncio.sleep(0.03)
            assert sorted(calls.values()) == ["/dev/dri/renderD128", "/dev/dri/renderD128", "cpu"]
            assert not await retry(1)
            state = await get_status()
            assert state["running"] == 2 and state["parallel_active"]
            assert state["cpu_retry"]["running"] == state["cpu_retry"]["eligible"] == 1
            assert state["eligible"] == 0
    finally:
        release.set()
        await asyncio.gather(*tasks)
    state = await get_status()
    assert state["cpu_retry"]["completed"] == 1
    assert state["completed"] == 3 and state["intel_completed"] == 2
    assert await retry() and (await get_status())["cpu_retry"]["completed"] == 2
    assert all(path.read_bytes() == AFTER for path in calls)


async def test_cpu_reserves_room_for_inflight_primary(pair, monkeypatch):
    def reject(*args, **kwargs):
        raise CodecRejected("size_savings")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "transcode", reject)
        assert await tick()
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        rear = await session.get(HevcArchive, pair[1][1])
        rear.state = "encoding"
    usage = archive.shutil.disk_usage(pair[0][0])
    monkeypatch.setattr(
        archive.shutil, "disk_usage", lambda path: usage._replace(free=1024**3 + len(BEFORE) + 1)
    )
    assert not await retry()
    status = await get_status()
    assert status["cpu_retry"]["eligible"] == 1 and status["running"] == 1
    assert status["cpu_retry"]["errors"] == 0
    assert pair[0][0].read_bytes() == BEFORE
