"""Real archive transactions on a disposable share with independent CPU retry slots."""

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
    assert not await tick()
    await get_settings_service().set(KEY, True)
    original = archive.transcode
    calls = []

    def inspect(path, target, **kwargs):
        calls.append(kwargs)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", inspect)
    assert await retry(1)
    assert not await retry() and not await tick()
    assert len(calls) == 1 and calls[0]["cpu_retry"] and calls[0]["crf"] == 26.7
    assert calls[0]["min_ssim"] == 0.97 and calls[0]["min_savings"] == 0.1
    assert src.read_bytes() == AFTER
    status = await get_status()
    cpu = status["cpu_retry"]
    assert cpu["completed"] == status["completed"] == 1
    assert cpu["saved_bytes"] == status["saved_bytes"] == len(BEFORE) - len(AFTER)
    assert cpu["eta_samples"] == status["eta_samples"] == 1
    assert cpu["eligible"] == cpu["running"] == status["skipped"] == 0
    async with session_scope() as session:
        row = await session.get(HevcArchive, rid)
        assert row.evidence["cpu_slot"] == 1
        assert row.evidence["primary"]["crf"] == archive.CRF


@pytest.mark.parametrize("reason", ["size_savings", "quality", "frame_count", "audio_mismatch"])
async def test_second_miss_is_terminal(missed, reason, monkeypatch):
    await get_settings_service().set(KEY, True)

    def reject(*args, **kwargs):
        raise CodecRejected(reason)

    monkeypatch.setattr(archive, "transcode", reject)
    assert await retry()
    assert not await retry(1) and not await tick()
    status = await get_status()
    assert status["cpu_retry"]["skipped"] == status["skipped"] == 1
    assert status["cpu_retry"]["last_reason"] == reason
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


@pytest.mark.parametrize("stage", ["before_rename", "after_rename", "committed", "receipt_saved"])
async def test_only_own_slot_recovers_even_after_disable(missed, monkeypatch, stage):
    src, rid = missed
    await get_settings_service().set(KEY, True)
    publish, finish = store.Swap.publish, store.Swap.finish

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
            await retry(1)
    assert not await tick() and not await retry(0)
    status = await get_status()
    assert status["running"] == 0 and status["cpu_retry"]["running"] == 1
    await get_settings_service().set(KEY, False)
    assert await retry(1)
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
    await asyncio.gather(retry(0), retry(1))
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
    assert not await retry(1)
    status = await get_status()
    assert status["cpu_retry"]["errors"] == 1
    assert status["cpu_retry"]["last_reason"] == "publication_failed"


async def test_two_cpu_slots_can_run_alongside_primary(missed, monkeypatch):
    """A live candidate must never be discarded by another slot's recovery."""
    src, rid = missed
    await get_settings_service().set(KEY, True)
    async with session_scope() as session:
        rec = await session.get(Recording, rid)
        job = await session.get(HevcArchive, rid)
        for i in (1, 2):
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
    # The initial size miss cached a count before the two fixture copies existed.
    archive.forget_tree_measurements()
    original = archive.transcode
    calls = {}
    release = threading.Event()

    def blocked(path, target, **kwargs):
        calls[path] = bool(kwargs.get("cpu_retry"))
        assert release.wait(15)
        return original(path, target, **kwargs)

    monkeypatch.setattr(archive, "transcode", blocked)
    tasks = []
    try:
        async with asyncio.timeout(12):
            for work in [lambda: retry(0), lambda: retry(1), tick]:
                tasks.append(asyncio.create_task(work()))
                while len(calls) < len(tasks) and not tasks[-1].done():
                    await asyncio.sleep(0.03)
            assert sorted(calls.values()) == [False, True, True]
            state = await get_status()
            assert state["running"] == 1 and state["cpu_retry"]["running"] == 2
            assert state["cpu_retry"]["eligible"] == state["eligible"] == 0
    finally:
        release.set()
        await asyncio.gather(*tasks)
    state = await get_status()
    assert state["cpu_retry"]["completed"] == 2
    assert state["completed"] == 3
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
