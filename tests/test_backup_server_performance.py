"""Regression checks for priority handoff, publication and measured writer time."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from test_radio_checkpoint_contention import persisted
from test_radio_checkpoint_contention import transition as transition
from test_scanner_transactions import _clips
from test_scheduler_settling import scheduled as scheduled

from app.core.metrics import Metrics, get_metrics
from app.db.session import _instrument_sqlite_writers
from app.ingest import puller
from app.scanner import discovery
from app.scanner.discovery import Scanner, ScanSummary
from app.workers import scheduler as jobs


@pytest.mark.sqlite_only
async def test_radio_renewals_commit_while_scanner_is_waiting_for_the_share(
    app_config, transition, monkeypatch
):
    """Real radio checkpoint SQL and WAL, only the camera and slow share are simulated."""
    _clips(app_config.footage_dir, 200)
    original = discovery.fingerprint_file
    waits = asyncio.Queue()
    release = asyncio.Event()
    reads = 0

    async def delayed(path, sample_bytes):
        nonlocal reads
        reads += 1
        if reads in (3, 18, 199):
            release.clear()
            await waits.put(reads)
            await release.wait()
        return await original(path, sample_bytes)

    monkeypatch.setattr(discovery, "fingerprint_file", delayed)
    scan = asyncio.create_task(Scanner(app_config.footage_dir).scan())
    try:
        for index in (3, 18, 199):
            assert await asyncio.wait_for(waits.get(), timeout=8) == index
            before = await persisted(transition)
            await asyncio.wait_for(transition.checkpoint(), timeout=2)
            after = await persisted(transition)
            assert after.heartbeat_at > before.heartbeat_at
            assert after.active and after.lease_owner == before.lease_owner
            assert not transition.lease_lost
            release.set()
        summary = await asyncio.wait_for(scan, timeout=8)
        assert summary.new == 200 and not summary.errors
    finally:
        if not scan.done():
            scan.cancel()
            await asyncio.gather(scan, return_exceptions=True)


async def test_deferred_ingest_keeps_newest_generation_and_settle_budget(scheduled, monkeypatch):
    s = scheduled.scheduler
    s._running = True
    active = True
    monkeypatch.setattr(jobs, "backup_priority_active", lambda: active)
    await s.scan_now()
    s.request_ingest_scan()
    scheduled.clock.now = 200
    assert not await s._run_due_ingest_scan()
    assert not await s._run_due_settling_scan()
    assert s._settling_scan_remaining == 3
    assert s._ingest_scan_due_at == 102
    s.request_ingest_scan()
    assert s._ingest_scan_due_at == 102
    active = False

    async def new_arrival(**kwargs):
        s.request_ingest_scan()
        return ScanSummary()

    scheduled.scan.side_effect = new_arrival
    assert await s._run_due_ingest_scan()
    assert not await s._run_due_settling_scan()
    assert s._ingest_scan_due_at == 202
    assert scheduled.scan.await_count == 2


async def test_continuous_backup_cannot_starve_one_deferred_scan(scheduled, monkeypatch):
    s = scheduled.scheduler
    s._running = True
    monkeypatch.setattr(jobs, "backup_priority_active", lambda: True)
    s.request_ingest_scan()
    assert not await s._run_due_ingest_scan(now=102)
    assert not await s._run_due_ingest_scan(now=101 + jobs._MAX_BACKUP_DEFERRAL_S)
    assert await s._run_due_ingest_scan(now=102 + jobs._MAX_BACKUP_DEFERRAL_S)
    assert not await s._run_due_ingest_scan(now=103 + jobs._MAX_BACKUP_DEFERRAL_S)
    scheduled.scan.assert_awaited_once_with(trigger="ingest")


@pytest.mark.parametrize("manual", [False, True])
async def test_background_yields_but_retention_reclaim_and_manual_run(
    scheduled, monkeypatch, manual
):
    s = scheduled.scheduler
    s._running = True
    scheduled.scan.return_value = ScanSummary()
    active = True
    monkeypatch.setattr(jobs, "backup_priority_active", lambda: active)
    for name in ["scan", "telemetry-ocr-review", "db-maintenance", "retention", "reclaim"]:
        s._tasks.append(
            jobs.TaskState(
                name,
                AsyncMock(return_value=180),
                s._run_scan if name == "scan" else AsyncMock(),
                AsyncMock(return_value=True),
            )
        )
    s.request_ingest_scan()
    scheduled.clock.now = 110
    ticks = 0

    async def next_tick(_delay):
        nonlocal ticks, active
        ticks += 1
        if ticks == 1:
            assert [t.runs for t in s._tasks] == [0, 0, 0, 1, 1]
            assert s.describe()[0]["deferred_for_backup"]
            scheduled.scan.assert_not_awaited()
            if manual:
                await s.scan_now()
            active = False
        else:
            s._running = False
        scheduled.clock.now += 1

    monkeypatch.setattr(jobs, "asyncio", SimpleNamespace(sleep=next_tick))
    await s._loop()
    scheduled.scan.assert_awaited_once_with(trigger="manual" if manual else "scheduled")
    assert [t.runs for t in s._tasks] == [int(not manual), 1, 1, 1, 1]
    assert not s._backup_deferred


async def test_writer_samples_once_per_transaction_even_on_rollback(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'timings.db'}")
    _instrument_sqlite_writers(engine.sync_engine)
    stats = get_metrics().durations["sqlite_writer"]
    initial = stats.count
    try:
        async with engine.begin() as c:
            await c.exec_driver_sql("CREATE TABLE probe (id INTEGER)")
            await c.exec_driver_sql("SELECT 1")
        assert stats.count == initial
        async with engine.begin() as c:
            await c.exec_driver_sql("INSERT INTO probe VALUES (1)")
            await c.exec_driver_sql("UPDATE probe SET id = 2")
        assert stats.count == initial + 1
        async with engine.connect() as c:
            await c.exec_driver_sql("BEGIN IMMEDIATE")
            await c.rollback()
            await c.exec_driver_sql("SELECT 1")
        assert stats.count == initial + 2
    finally:
        await engine.dispose()


def test_fixed_cardinality_and_percentiles():
    m = Metrics()
    m.record_duration("some/private/file", 5)
    m.record_duration("radio_checkpoint", 0.125)
    m.record_duration("radio_checkpoint", 0.250)
    times = m.describe()["database"]["operation_timings"]
    assert list(times) == ["radio_checkpoint"]
    assert times["radio_checkpoint"]["count"] == 2
    assert times["radio_checkpoint"]["p95_ms"] == 250
    assert times["radio_checkpoint"]["total_ms"] == 375


@pytest.mark.usefixtures("app_config")
def test_publication_uses_only_expected_files_and_refuses_path_escape(tmp_path, monkeypatch):
    staging, dest = tmp_path / "stage", tmp_path / "published"
    staging.mkdir()
    dest.mkdir()
    other = tmp_path / "outside.ts"
    other.write_bytes(b"keep")
    (staging / "other.ts").write_bytes(b"busy")
    (staging / "clip.ts").write_bytes(b"save")
    monkeypatch.setattr(type(staging), "iterdir", lambda self: pytest.fail("unexpected walk"))
    names = {"../outside.ts": 4, str(other): 4, "clip.ts": 4, "absent.ts": 5}
    assert puller.commit(staging, dest, names) == ["clip.ts"]
    assert (dest / "clip.ts").read_bytes() == b"save"
    assert (staging / "other.ts").read_bytes() == b"busy"
    assert other.read_bytes() == b"keep"


def test_publication_refuses_links(tmp_path):
    stage, dest = tmp_path / "stage", tmp_path / "dest"
    stage.mkdir()
    dest.mkdir()
    (stage / "real.ts").write_bytes(b"save")
    try:
        (stage / "link.ts").symlink_to(stage / "real.ts")
        (dest / "real.ts").symlink_to(stage / "real.ts")
    except OSError:
        pytest.skip("symbolic links unavailable")
    assert puller.commit(stage, dest, {"link.ts": 4, "real.ts": 4}) == []
    assert (stage / "real.ts").read_bytes() == b"save"
