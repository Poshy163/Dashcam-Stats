"""The scanner must leave the database writable while waiting for the footage share."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.db.models import Recording, RecordingState
from app.db.session import session_scope
from app.scanner import discovery
from app.scanner.discovery import Scanner


def _clips(root: Path, count: int) -> list[Path]:
    old = time.time() - 3600
    clips = []
    for index in range(count):
        start = datetime(2026, 1, 1) + timedelta(minutes=index)
        path = root / f"{start:%Y%m%d%H%M%S}_camera_0.ts"
        path.write_bytes(b"settled clip")
        os.utime(path, (old, old))
        clips.append(path)
    return clips


async def _rows() -> dict[str, Recording]:
    async with session_scope() as session:
        return {row.rel_path: row for row in await session.scalars(select(Recording))}


async def test_arrival_only_scan_never_walks_or_reconciles_other_files(
    db_session, app_config, monkeypatch
):
    root = app_config.footage_dir
    scanner = Scanner(root)
    first, second, third = _clips(root, 3)
    await scanner.scan()
    first.unlink()
    hidden = root / ".protected-originals"
    hidden.mkdir()
    (hidden / "copy.ts").write_bytes(b"protected")
    fourth = root / "incoming.ts"
    fourth.write_bytes(b"new")
    old = time.time() - 3600
    os.utime(fourth, (old, old))
    with monkeypatch.context() as local:
        local.setattr(scanner, "_walk", lambda *_: pytest.fail("partial scan enumerated the share"))
        local.setattr(scanner, "_mark_missing", lambda *_: pytest.fail("partial deletion verdict"))
        local.setattr(discovery, "apply_known_damaged_policy", lambda *_: pytest.fail("policy ran"))
        calls = []
        local.setattr(discovery, "forget_tree_measurements", lambda: calls.append(True))
        result = await scanner.scan(
            trigger="ingest",
            arrivals=frozenset(
                [
                    second.name,
                    third.name,
                    fourth.name,
                    "../foreign.ts",
                    ".protected-originals/copy.ts",
                    str(fourth),
                ]
            ),
        )
        assert (result.seen, result.new, result.missing, result.errors) == (3, 1, 0, 0)
        assert calls
        rows = await _rows()
        assert len(rows) == 4 and not rows[first.name].file_missing
        assert (await scanner.scan(trigger="ingest", arrivals=frozenset())).missing == 0
    assert (await scanner.scan()).missing == 1
    rows = await _rows()
    assert rows[first.name].file_missing and len(rows) == 4


async def test_initial_scanner_probe_omits_wide_fields(db_session, app_config):
    from sqlalchemy import event

    from app.db.session import get_engine

    root = app_config.footage_dir
    _clips(root, 2)
    scanner = Scanner(root)
    await scanner.scan()
    queries = []

    def capture(_conn, _cursor, statement, *_):
        if "recordings.rel_path IN (" in statement:
            queries.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = await scanner.scan()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert result.seen == 2 and not result.errors
    assert len(queries) == 1 and "recordings.probe_json" not in queries[0]


@pytest.mark.sqlite_only
async def test_slow_share_leaves_sqlite_writer_free_between_publications(
    db_session, app_config, monkeypatch
):
    # Use an independent, zero-wait writer against the migrated WAL database. The
    # second camera lookup used to flush the first insert and hold the writer until
    # every remaining fingerprint in this 200-file walk batch completed.
    root = app_config.footage_dir
    _clips(root, 200)
    scanner = Scanner(root)
    original = discovery.fingerprint_file
    blocked = asyncio.Event()
    release = asyncio.Event()
    reads = 0

    async def delayed(path, sample_bytes):
        nonlocal reads
        reads += 1
        if reads in (2, discovery._PUBLISH_SIZE + 2):
            blocked.set()
            await release.wait()
            release.clear()
        return await original(path, sample_bytes)

    monkeypatch.setattr(discovery, "fingerprint_file", delayed)
    with closing(sqlite3.connect(app_config.db_path, timeout=0)) as other:
        assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        other.execute("CREATE TABLE writer_probe (renewal INTEGER)")
        task = asyncio.create_task(scanner.scan(trigger="test"))
        try:
            for committed in (0, discovery._PUBLISH_SIZE):
                await asyncio.wait_for(blocked.wait(), timeout=5)
                blocked.clear()
                with other:
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO writer_probe VALUES (?)", (reads,))
                    assert other.execute("SELECT COUNT(*) FROM recordings").fetchone() == (
                        committed,
                    )
                release.set()
            summary = await asyncio.wait_for(task, timeout=15)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert other.execute("SELECT COUNT(*) FROM writer_probe").fetchone() == (2,)
    assert (summary.new, summary.errors, reads) == (200, 0, 200)
    again = await scanner.scan(trigger="test")
    assert (again.new, again.changed, again.errors, reads) == (0, 0, 0, 200)


async def test_cancelled_scan_only_publishes_finished_groups_and_never_marks_missing(
    db_session, app_config, monkeypatch
):
    root = app_config.footage_dir
    absent = _clips(root, 1)[0]
    scanner = Scanner(root)
    await scanner.scan(trigger="test")
    _clips(root, discovery._PUBLISH_SIZE + 4)
    absent.unlink()
    original = discovery.fingerprint_file
    blocked = asyncio.Event()
    reads = 0

    async def delayed(path, sample_bytes):
        nonlocal reads
        reads += 1
        if reads == discovery._PUBLISH_SIZE + 2:
            blocked.set()
            await asyncio.Event().wait()
        return await original(path, sample_bytes)

    monkeypatch.setattr(discovery, "fingerprint_file", delayed)
    task = asyncio.create_task(scanner.scan(trigger="test"))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    rows = await _rows()
    assert len(rows) == discovery._PUBLISH_SIZE + 1
    assert not rows[absent.name].file_missing
    replay = await scanner.scan(trigger="test")
    assert (replay.new, replay.missing, replay.errors) == (3, 1, 0)


async def test_concurrent_arrival_wins_over_an_old_observation_and_missing_pass(
    db_session, app_config, monkeypatch
):
    root = app_config.footage_dir
    target = _clips(root, 8)[0]
    original = discovery.fingerprint_file

    async def concurrent_arrival(path, sample_bytes):
        digest = await original(path, sample_bytes)
        if path == target:
            async with session_scope() as session:
                for name in (path.name, "arrived-after-directory-walk.ts"):
                    session.add(
                        Recording(
                            rel_path=name,
                            filename=name,
                            fingerprint="newer",
                            state=RecordingState.COMPLETED,
                        )
                    )
        return digest

    monkeypatch.setattr(discovery, "fingerprint_file", concurrent_arrival)
    summary = await Scanner(root).scan(trigger="test")
    assert summary.error_message is None
    assert (summary.new, summary.unsettled, summary.missing, summary.errors) == (7, 1, 0, 0)
    rows = await _rows()
    assert rows[target.name].fingerprint == "newer"
    assert rows[target.name].state is RecordingState.COMPLETED
    assert not rows["arrived-after-directory-walk.ts"].file_missing


async def test_concurrent_retention_wins_over_a_refingerprint(db_session, app_config, monkeypatch):
    root = app_config.footage_dir
    target = _clips(root, 1)[0]
    scanner = Scanner(root)
    await scanner.scan(trigger="test")
    async with session_scope() as session:
        row = (await session.scalars(select(Recording))).one()
        row.fingerprint_mtime_ns = None  # Force a fresh sample of an existing file.
    original = discovery.fingerprint_file

    async def removed(path, sample_bytes):
        digest = await original(path, sample_bytes)
        async with session_scope() as session:
            row = (await session.scalars(select(Recording))).one()
            row.file_missing = True
            row.deleted_at = datetime.now(UTC)
        return digest

    monkeypatch.setattr(discovery, "fingerprint_file", removed)
    summary = await scanner.scan(trigger="test")
    assert (summary.unsettled, summary.changed, summary.errors) == (1, 0, 0)
    row = (await _rows())[target.name]
    assert row.file_missing and row.deleted_at is not None
    assert row.fingerprint_mtime_ns is None


async def test_failed_post_read_stat_preserves_other_commits_and_blocks_missing(
    db_session, app_config, monkeypatch
):
    root = app_config.footage_dir
    scanner = Scanner(root)
    absent = _clips(root, 1)[0]
    await scanner.scan(trigger="test")
    target = _clips(root, 5)[1]
    absent.unlink()
    original = discovery.fingerprint_file

    async def disappeared(path, sample_bytes):
        digest = await original(path, sample_bytes)
        if path == target:
            path.unlink()
        return digest

    monkeypatch.setattr(discovery, "fingerprint_file", disappeared)
    summary = await scanner.scan(trigger="test")
    assert (summary.errors, summary.new, summary.missing) == (1, 3, 0)
    rows = await _rows()
    assert target.name not in rows
    assert not rows[absent.name].file_missing
