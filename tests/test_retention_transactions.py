"""Slow footage storage must not monopolise SQLite's writer during cleanup."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from app.core.settings_service import get_settings_service
from app.db.models import JobState, ProcessingJob, Recording, RecordingState
from app.retention.planner import RetentionCandidate, RetentionPlan, bind_sources, execute
from app.retention.safety import SafetyReport
from app.scanner import fingerprint

pytestmark = pytest.mark.sqlite_only  # SQLite's own behaviour; see conftest's PostgreSQL mode


async def test_retention_releases_writer_before_unlink_and_between_passes(
    db_session, app_config, temp_dirs, monkeypatch
):
    _, footage = temp_dirs
    await get_settings_service().set("general.footage_dir", str(footage))
    target = footage / "old.ts"
    target.write_bytes(b"recording")
    recording = Recording(
        rel_path=target.name,
        filename=target.name,
        size_bytes=target.stat().st_size,
        state=RecordingState.COMPLETED,
    )
    db_session.add(recording)
    await db_session.commit()
    recording_id = recording.id
    safety = SafetyReport(ok=True, writable=True)

    # Scheduled/manual cleanup uses this same session for several consecutive passes.
    await execute(db_session, RetentionPlan(safety=safety), trigger="report-first")
    candidate = RetentionCandidate(recording_id, target.name, target.name, 9, None)
    plan = RetentionPlan(candidates=[candidate], deletion_enabled=True, safety=safety)
    original_unlink = Path.unlink
    observed_intents = []

    def unlink_with_another_writer(path, *args, **kwargs):
        if path == target:
            # Real independent SQLite connection, as used by a backup heartbeat.
            with sqlite3.connect(app_config.db_path, timeout=0.05) as other:
                other.execute(
                    "UPDATE recordings SET size_bytes = size_bytes WHERE id = ?",
                    (recording_id,),
                )
                observed_intents.extend(
                    other.execute(
                        "SELECT id, finished_at FROM retention_runs WHERE trigger = ?",
                        ("slow-unlink",),
                    ).fetchall()
                )
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink_with_another_writer)
    await bind_sources(plan)
    run = await execute(db_session, plan, dry_run=False, trigger="slow-unlink")

    assert run.deleted_count == 1
    assert not target.exists()
    assert observed_intents == [(run.id, None)], "persist intent before irreversible IO"
    # Final bookkeeping also releases its writer before the next pass starts planning.
    with sqlite3.connect(app_config.db_path, timeout=0.05) as other:
        other.execute("UPDATE recordings SET size_bytes = size_bytes WHERE id = ?", (recording_id,))
        assert (
            other.execute(
                "SELECT deleted_count, finished_at FROM retention_runs WHERE id = ?", (run.id,)
            ).fetchone()[0]
            == 1
        )


async def test_failed_unlink_keeps_a_durable_unfinished_audit(
    db_session, app_config, temp_dirs, monkeypatch
):
    _, footage = temp_dirs
    await get_settings_service().set("general.footage_dir", str(footage))
    target = footage / "old.ts"
    target.write_bytes(b"recording")
    recording = Recording(
        rel_path=target.name, filename=target.name, size_bytes=9, state=RecordingState.COMPLETED
    )
    db_session.add(recording)
    await db_session.commit()
    plan = RetentionPlan(
        candidates=[RetentionCandidate(recording.id, target.name, target.name, 9, None)],
        deletion_enabled=True,
        safety=SafetyReport(ok=True, writable=True),
    )

    def unexpected_failure(*_args, **_kwargs):
        raise RuntimeError("storage worker interrupted")

    monkeypatch.setattr(Path, "unlink", unexpected_failure)
    await bind_sources(plan)
    with pytest.raises(RuntimeError, match="storage worker interrupted"):
        await execute(db_session, plan, dry_run=False, trigger="interrupted-unlink")
    await db_session.rollback()
    with sqlite3.connect(app_config.db_path) as other:
        assert other.execute(
            "SELECT finished_at FROM retention_runs WHERE trigger = ?",
            ("interrupted-unlink",),
        ).fetchall() == [(None,)]
    assert target.exists()


@pytest.mark.parametrize("change", ["protect", "queue"])
async def test_later_candidate_is_rechecked_after_slow_storage(
    db_session, app_config, temp_dirs, monkeypatch, change
):
    _, footage = temp_dirs
    await get_settings_service().set("general.footage_dir", str(footage))
    recordings = []
    for name in ("first.ts", "second.ts"):
        (footage / name).write_bytes(b"recording")
        recording = Recording(
            rel_path=name, filename=name, size_bytes=9, state=RecordingState.COMPLETED
        )
        db_session.add(recording)
        recordings.append(recording)
    await db_session.flush()
    second_id = recordings[1].id
    db_session.add(ProcessingJob(recording_id=second_id, state=JobState.COMPLETED))
    await db_session.commit()
    plan = RetentionPlan(
        candidates=[RetentionCandidate(r.id, r.rel_path, r.filename, 9, None) for r in recordings],
        deletion_enabled=True,
        exclude_from_stats=True,
        safety=SafetyReport(ok=True, writable=True),
    )
    original_unlink = Path.unlink

    def change_later_candidate(path, *args, **kwargs):
        if path == footage / "first.ts":
            with sqlite3.connect(app_config.db_path, timeout=0.05) as other:
                if change == "protect":
                    other.execute("UPDATE recordings SET protected = 1 WHERE id = ?", (second_id,))
                else:
                    other.execute(
                        "UPDATE processing_jobs SET state = ? WHERE recording_id = ?",
                        (JobState.QUEUED.name, second_id),
                    )
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", change_later_candidate)
    await bind_sources(plan)
    run = await execute(db_session, plan, dry_run=False, trigger="recheck-test")
    assert run.deleted_count == 1
    assert not (footage / "first.ts").exists()
    assert (footage / "second.ts").exists()


async def _bound_plan(session, root, *, indexed=True):
    """A candidate whose source must stay unchanged between review and execution."""
    await get_settings_service().set("general.footage_dir", str(root))
    target = root / "clip.ts"
    target.write_bytes(b"original")
    metadata = {}
    if indexed:
        metadata = {
            "mtime_ns": target.stat().st_mtime_ns,
            "fingerprint": await fingerprint.fingerprint_file(target),
            "fingerprint_size_bytes": 8,
            "fingerprint_mtime_ns": target.stat().st_mtime_ns,
        }
    row = Recording(
        rel_path=target.name,
        filename=target.name,
        size_bytes=8,
        state=RecordingState.COMPLETED,
        **metadata,
    )
    session.add(row)
    await session.commit()
    plan = RetentionPlan(
        candidates=[RetentionCandidate(row.id, target.name, target.name, 8, None, **metadata)],
        deletion_enabled=True,
        safety=SafetyReport(ok=True, writable=True),
    )
    await bind_sources(plan)
    return target, row, plan


@pytest.mark.parametrize("indexed", [True, False], ids=["scanner", "legacy"])
@pytest.mark.parametrize("same_mtime", [False, True], ids=["new_mtime", "preserved_mtime"])
async def test_retention_rejects_same_length_replacement(
    db_session, temp_dirs, indexed, same_mtime
):
    target, row, plan = await _bound_plan(db_session, temp_dirs[1], indexed=indexed)
    mtime = target.stat().st_mtime_ns
    if not same_mtime:
        mtime -= 60_000_000_000
    target.write_bytes(b"new file")
    os.utime(target, ns=(mtime, mtime))
    run = await execute(db_session, plan, dry_run=False)
    assert run.deleted_count == 0
    assert target.read_bytes() == b"new file"
    await db_session.refresh(row)
    assert row.state == RecordingState.COMPLETED and not row.file_missing


async def test_retention_rechecks_protection_after_hash_even_with_keep_events_off(
    db_session, temp_dirs, app_config, monkeypatch
):
    await get_settings_service().set("storage.keep_events", False)
    target, row, plan = await _bound_plan(db_session, temp_dirs[1])
    original = fingerprint.fingerprint_file

    async def protect_after_read(path, sample_bytes):
        digest = await original(path, sample_bytes)
        with sqlite3.connect(app_config.db_path, timeout=0.05) as other:
            other.execute("UPDATE recordings SET protected = 1 WHERE id = ?", (row.id,))
        return digest

    monkeypatch.setattr(fingerprint, "fingerprint_file", protect_after_read)
    run = await execute(db_session, plan, dry_run=False)
    await db_session.refresh(row)
    assert row.protected and not row.file_missing
    assert run.deleted_count == 0 and target.exists()


async def test_retention_rejects_swap_during_final_read(db_session, temp_dirs, monkeypatch):
    target, row, plan = await _bound_plan(db_session, temp_dirs[1])
    original = fingerprint.fingerprint_file

    async def swap_after_read(path, sample_bytes):
        digest = await original(path, sample_bytes)
        replacement = path.with_suffix(".new")
        replacement.write_bytes(b"new file")
        os.utime(replacement, ns=(row.mtime_ns, row.mtime_ns))
        replacement.replace(path)
        return digest

    monkeypatch.setattr(fingerprint, "fingerprint_file", swap_after_read)
    run = await execute(db_session, plan, dry_run=False)
    assert target.read_bytes() == b"new file"
    assert run.deleted_count == 0 and not row.file_missing


@pytest.mark.parametrize("enabled", [True, False], ids=["unlink_failed", "disabled"])
async def test_failed_or_disabled_cleanup_keeps_source_and_index(
    db_session, temp_dirs, monkeypatch, enabled
):
    target, row, plan = await _bound_plan(db_session, temp_dirs[1])
    plan.deletion_enabled = enabled
    original = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == target:
            assert enabled, "disabled deletion must skip the unlink entirely"
            raise PermissionError("simulated read-only share")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    run = await execute(db_session, plan, dry_run=False)
    assert run.blocked == (not enabled) and run.dry_run == (not enabled)
    assert plan.failed_count == int(enabled)
    assert run.deleted_count == run.deleted_bytes == 0 and run.finished_at is not None
    await db_session.refresh(row)
    assert target.exists() and not row.file_missing and row.deleted_at is None


async def test_hard_link_to_another_source_is_never_reclaimed(db_session, temp_dirs):
    target, row, plan = await _bound_plan(db_session, temp_dirs[1])
    alias = target.with_name("alias.ts")
    alias.hardlink_to(target)
    run = await execute(db_session, plan, dry_run=False)
    assert run.deleted_count == 0 and not row.file_missing
    assert alias.samefile(target)


async def test_cancellation_waits_for_unlink_and_publishes_deleted_row(
    db_session, temp_dirs, app_config, monkeypatch
):
    target, row, plan = await _bound_plan(db_session, temp_dirs[1])
    entered = threading.Event()
    release = threading.Event()
    original = Path.unlink

    def slow_unlink(path, *args, **kwargs):
        if path == target:
            entered.set()
            assert release.wait(timeout=5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", slow_unlink)
    task = asyncio.create_task(execute(db_session, plan, dry_run=False))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "the publication lock must outlast the filesystem thread"
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not target.exists()
    with sqlite3.connect(app_config.db_path) as other:
        assert other.execute(
            "SELECT state, file_missing FROM recordings WHERE id = ?", (row.id,)
        ).fetchone() == (RecordingState.DELETED.name, 1)
