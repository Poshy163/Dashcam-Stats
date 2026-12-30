"""Simulate power loss and protection changes during a two-clip archive pass."""

import os
from dataclasses import replace

import pytest
from test_hevc_archive import AFTER, BEFORE, PowerLoss, get_status, tick
from test_hevc_archive import intel_worker as intel_worker
from test_hevc_archive import pair as pair
from test_hevc_archive import source as source

from app.db.models import HevcArchive, Recording
from app.db.session import session_scope
from app.media import hevc_archive as archive
from app.media import hevc_store as store
from app.scanner.fingerprint import fingerprint_file


@pytest.fixture
def ordered(pair, monkeypatch):
    """Give each output distinct bytes and return the clips in publication order."""
    front, rear = pair
    encode = archive.transcode

    def distinguish(path, target, **kwargs):
        report = encode(path, target, **kwargs)
        if path == rear[0]:
            target.write_bytes(AFTER[::-1])
        return replace(report, verified_digest=store.digest(target))

    monkeypatch.setattr(archive, "transcode", distinguish)
    return [(*rear, AFTER[::-1]), (*front, AFTER)]


async def _interrupt(monkeypatch, path, stage):
    publish, finish = store.Swap.publish, store.Swap.finish

    def interrupt_publish(swap, *args):
        if swap.path == path and stage == "before_rename":
            raise PowerLoss
        publish(swap, *args)
        if swap.path == path and stage == "after_rename":
            raise PowerLoss

    def interrupt_finish(swap, *args):
        if swap.path == path and stage == "committed":
            raise PowerLoss
        finish(swap, *args)
        if swap.path == path and stage == "receipt_saved":
            raise PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(store.Swap, "publish", interrupt_publish)
        patch.setattr(store.Swap, "finish", interrupt_finish)
        with pytest.raises(PowerLoss):
            await tick()


@pytest.mark.parametrize("position", [0, 1], ids=["first", "second"])
@pytest.mark.parametrize("stage", ["before_rename", "after_rename", "committed", "receipt_saved"])
async def test_recover_only_unfinished_members_before_claiming_more(
    ordered, monkeypatch, position, stage
):
    path, _, _ = ordered[position]
    await _interrupt(monkeypatch, path, stage)
    committed = stage in ("committed", "receipt_saved")
    async with session_scope() as session:
        jobs = [await session.get(HevcArchive, rid) for _, rid, _ in ordered]
        assert jobs[position].state == ("finalizing" if committed else "publishing")
        assert jobs[1 - position].state == ("encoding" if position == 0 else "completed")
        assert jobs[0].evidence["batch_id"] == jobs[1].evidence["batch_id"]

    # Each restart tick recovers one durable intent. No candidate should be
    # encoded again until both intents have been accounted for.
    def no_retry(*args, **kwargs):
        pytest.fail("new encode while an interrupted pair is pending")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "transcode", no_retry)
        for _ in range(2 - position):
            assert await tick()

    status = await get_status()
    assert status["running"] == status["errors"] == 0
    assert status["completed"] == position + int(committed)
    assert status["eligible"] == 2 - status["completed"]
    assert status["eta_batches"] == 0  # Never time offline recovery as a full pair.
    assert not list(path.parent.glob("*.partial"))
    async with session_scope() as session:
        for index, (src, rid, encoded) in enumerate(ordered):
            kept = index < position or (index == position and committed)
            assert src.read_bytes() == (encoded if kept else BEFORE)
            assert not store.archiving(src)
            assert store.archive_identity(src) == (
                (len(BEFORE), *store.identity(src)) if kept else None
            )
            rec = await session.get(Recording, rid)
            assert rec.video_codec == ("hevc" if kept else "h264")
            assert rec.fingerprint == await fingerprint_file(src)
            assert (rec.size_bytes, rec.mtime_ns) == store.identity(src)
            job = await session.get(HevcArchive, rid)
            assert job.state == "completed" if kept else job is None
    if status["eligible"]:
        assert await tick()
    assert not await tick()
    assert all(src.read_bytes() == encoded for src, _, encoded in ordered)


@pytest.mark.parametrize("change", ["protected", "event", "camera_lock", "rewritten", "tampered"])
async def test_second_clip_is_rechecked_after_peer_finishes(ordered, monkeypatch, change):
    (peer, _, output), (src, rid, _) = ordered
    finish = archive._finish

    async def change_second(swap, job):
        await finish(swap, job)
        if swap.path != peer:
            return
        if change == "camera_lock":
            store.mark_locked(src)
        elif change in ("rewritten", "tampered"):
            # Preserve the size and mtime to exercise the final content check.
            path = src if change == "rewritten" else next(src.parent.glob("*.partial"))
            metadata = path.stat()
            path.write_bytes(path.read_bytes()[::-1])
            os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        else:
            async with session_scope() as session:
                rec = await session.get(Recording, rid)
                if change == "event":
                    rec.event_type = "collision"
                else:
                    rec.protected = True

    monkeypatch.setattr(archive, "_finish", change_second)
    assert await tick()
    assert peer.read_bytes() == output and store.archive_identity(peer)
    assert src.read_bytes() == (BEFORE[::-1] if change == "rewritten" else BEFORE)
    assert not store.archiving(src) and store.archive_identity(src) is None
    assert not list(src.parent.glob("*.partial"))
    async with session_scope() as session:
        assert (await session.get(Recording, rid)).video_codec == "h264"
    status = await get_status()
    assert status["completed"] == 1 and status["running"] == status["errors"] == 0


async def test_camera_lock_after_final_validation_still_blocks_rename(ordered, monkeypatch):
    (peer, _, output), (src, rid, _) = ordered
    set_state = archive._set_state

    async def lock_before_rename(job, state, detail=None):
        await set_state(job, state, detail)
        if job.recording_id == rid and state == "publishing":
            store.mark_locked(src)

    monkeypatch.setattr(archive, "_set_state", lock_before_rename)
    assert await tick()
    assert store.locked(src) and src.read_bytes() == BEFORE
    assert not store.archiving(src) and store.archive_identity(src) is None
    assert peer.read_bytes() == output and store.archive_identity(peer)
    assert not list(src.parent.glob("*.partial"))
    assert (await get_status())["errors"] == 0


@pytest.mark.parametrize("stage", ["after_rename", "committed"])
async def test_conflict_during_outage_never_releases_second_original(ordered, monkeypatch, stage):
    (peer, _, peer_output), (src, rid, encoded) = ordered
    await _interrupt(monkeypatch, src, stage)
    if stage == "after_rename":
        # A third party took the destination. Recovery may not overwrite it.
        src.write_bytes(b"unrelated content")
    else:
        async with session_scope() as session:
            (await session.get(Recording, rid)).protected = True
    assert await tick()
    assert not await tick()
    assert peer.read_bytes() == peer_output and store.archive_identity(peer)
    assert src.read_bytes() == (encoded if stage == "committed" else b"unrelated content")
    assert store.archive_identity(src) is None and store.archiving(src)
    async with session_scope() as session:
        job = await session.get(HevcArchive, rid)
        assert job.state == "error" and job.detail == "original_retained"
        assert store.Swap(src, job.evidence["token"]).backup.read_bytes() == BEFORE
