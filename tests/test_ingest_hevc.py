"""Archive receipts must never confer authority to reclaim a camera original."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import contextmanager
from dataclasses import replace

import pytest

from app.ingest import adb, duplicate_cleanup, puller
from app.ingest.models import RemoteFile, UnitInfo
from app.media import hevc_store

pytestmark = pytest.mark.usefixtures("app_config")
SOURCE = RemoteFile("20261230123456_camera_0.ts", 100, 5, "/card/DCIM/Video")


def plan(root, item=SOURCE):
    return puller.delta([item], root, skip_active_s=15, camera="both", now=100)


@pytest.fixture
def archived(tmp_path, monkeypatch):
    path = tmp_path / SOURCE.name
    path.write_bytes(b"h" * 40)
    identity = (SOURCE.size, 40, path.stat().st_mtime_ns)
    monkeypatch.setattr(hevc_store, "archive_identity", lambda p: identity if p == path else None)
    return path


def test_receipt_avoids_refetch_and_never_makes_original_a_duplicate(tmp_path, archived):
    result = plan(tmp_path)
    assert result.files == result.duplicate_candidates == result.already_local == []
    assert (result.backlog_files, result.backlog_bytes) == (0, 0)
    # A different camera file coincidentally the size of the derivative is
    # unresolved even though the old duplicate test would consider it a match.
    conflict = plan(tmp_path, replace(SOURCE, size=archived.stat().st_size))
    assert not conflict.files and not conflict.duplicate_candidates
    assert (conflict.backlog_files, conflict.backlog_bytes) == (1, 40)


def test_same_path_swap_vetoes_a_racing_transfer_and_future_reclaim(tmp_path):
    original = tmp_path / SOURCE.name
    original.write_bytes(b"O" * SOURCE.size)
    assert plan(tmp_path).duplicate_candidates == [SOURCE]
    staging = tmp_path / ".ingest_staging"
    staging.mkdir()
    (staging / SOURCE.name).write_bytes(original.read_bytes())
    swap = hevc_store.Swap(original, uuid.uuid4().hex)
    swap.target.write_bytes(b"compressed")
    encoded = hevc_store.identity(swap.target)
    with hevc_store.publication_lock(original):
        swap.publish(hevc_store.identity(original), encoded)
        assert not puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size})
    assert hevc_store.archiving(original)
    assert not puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size})
    assert plan(tmp_path).backlog_files == 1
    with hevc_store.publication_lock(original):
        swap.finish((SOURCE.size, *encoded))
    assert not puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size})
    assert original.read_bytes() == b"compressed"
    result = plan(tmp_path)
    assert not result.backlog_files and not result.files and not result.duplicate_candidates


@pytest.mark.parametrize("change", ["missing", "size", "mtime"])
def test_stale_receipt_is_still_pending_and_cannot_authorise_deletion(tmp_path, archived, change):
    if change == "missing":
        archived.unlink()
    elif change == "size":
        archived.write_bytes(b"different")
    else:
        os.utime(archived, (100, 100))
    result = plan(tmp_path)
    assert result.files == result.duplicate_candidates == []
    assert (result.backlog_files, result.backlog_bytes) == (1, SOURCE.size)


@pytest.mark.parametrize("status", ["complete", "pending", "damaged", "busy"])
def test_receipt_or_inflight_publication_prevents_commit(tmp_path, monkeypatch, archived, status):
    staging = tmp_path / ".ingest_staging"
    staging.mkdir()
    staged = staging / SOURCE.name
    staged.write_bytes(b"o" * SOURCE.size)

    def failed(_path):
        raise OSError("unavailable")

    if status != "complete":
        monkeypatch.setattr(hevc_store, "archive_identity", lambda _: None)
    if status == "pending":
        monkeypatch.setattr(hevc_store, "archiving", lambda _: True)
    elif status == "damaged":
        monkeypatch.setattr(hevc_store, "archive_identity", failed)
    elif status == "busy":
        monkeypatch.setattr(hevc_store, "publication_lock", failed)
    if status in ("pending", "damaged"):
        result = plan(tmp_path)
        assert not result.files and not result.duplicate_candidates and result.backlog_files == 1
    assert puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size}) == []
    assert archived.read_bytes() == b"h" * 40
    assert staged.read_bytes() == b"o" * SOURCE.size


def test_publication_competing_during_file_sync_is_never_overwritten(tmp_path, monkeypatch):
    staging = tmp_path / ".ingest_staging"
    staging.mkdir()
    staged = staging / SOURCE.name
    staged.write_bytes(b"o" * SOURCE.size)
    target = tmp_path / SOURCE.name
    target.write_bytes(b"h" * 40)

    @contextmanager
    def competing(path):
        assert path == target
        path.write_bytes(b"concurrent writer")
        yield

    monkeypatch.setattr(hevc_store, "publication_lock", competing)
    assert puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size}) == []
    assert target.read_bytes() == b"concurrent writer"
    assert staged.read_bytes() == b"o" * SOURCE.size


async def test_locked_inventory_writes_only_safe_incident_provenance(tmp_path, monkeypatch):
    observed = []
    monkeypatch.setattr(hevc_store, "mark_locked", observed.append)
    locked = replace(SOURCE, directory="/card/DCIM/LockVideo/")
    inventory = [
        locked,
        replace(SOURCE, name="another.ts", directory="/card/DCIM/NotLockVideo"),
        replace(locked, name="../outside.ts"),
        replace(SOURCE, name="normal.ts"),
        replace(SOURCE, name="collision.ts", also_locked=True),
    ]
    safety = asyncio.create_task(asyncio.sleep(0, result=(False, "missing mount")))
    await puller._remember_locked_sources(tmp_path, inventory, safety)
    assert observed == []
    safety = asyncio.create_task(asyncio.sleep(0, result=(True, None)))
    await puller._remember_locked_sources(tmp_path, inventory, safety)
    assert observed == [tmp_path / SOURCE.name, tmp_path / "collision.ts"]


async def test_flattened_camera_incident_keeps_protection_on_repeated_visits(tmp_path):
    locked = replace(SOURCE, directory="/card/DCIM/LockVideo")
    safe = asyncio.create_task(asyncio.sleep(0, result=(True, None)))
    staging = tmp_path / ".ingest_staging"
    staging.mkdir()
    (staging / SOURCE.name).write_bytes(b"o" * SOURCE.size)
    await puller._remember_locked_sources(tmp_path, [locked], safe)
    assert puller.commit(staging, tmp_path, {SOURCE.name: SOURCE.size}) == [SOURCE.name]
    await puller._remember_locked_sources(tmp_path, [locked], safe)
    assert hevc_store.locked(tmp_path / SOURCE.name)


@pytest.mark.parametrize("during_verification", [False, True])
async def test_duplicate_cleanup_rechecks_archive_before_deleting_card_original(
    tmp_path, monkeypatch, during_verification
):
    (tmp_path / SOURCE.name).write_bytes(b"o" * SOURCE.size)
    info = UnitInfo(address="192.0.2.1:5555", source=SOURCE.directory)
    pending = not during_verification
    monkeypatch.setattr(hevc_store, "archiving", lambda _: pending)

    async def ignition(*args, **kwargs):
        return "off"

    async def verify(*args, **kwargs):
        nonlocal pending
        pending = True
        return object()

    async def delete(*args, **kwargs):
        pytest.fail("an in-flight archive cannot authorise deleting a camera file")

    monkeypatch.setattr(adb, "ignition_state", ignition)
    monkeypatch.setattr(adb, "verify_remote_file", verify)
    monkeypatch.setattr(adb, "delete_verified_remote_file", delete)
    result = await duplicate_cleanup.cleanup_verified_duplicates(
        info, tmp_path, [SOURCE], native_remaining=lambda: 120
    )
    assert result.deleted_files == 0
    assert result.stop_reason == "archive_not_original"
