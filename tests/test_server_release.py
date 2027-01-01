"""Server release checks for durable downloads, bounded timings and shared NAS walks."""

import asyncio
import hashlib
import threading

import pytest

from app.core import metrics, paths
from app.db import backup


@pytest.mark.sqlite_only
async def test_backup_is_downloaded_by_content_identity_and_resumes(client, monkeypatch):
    from app.api.routes import system

    original = backup._publish_download
    joined = asyncio.Event()

    async def create():
        if backup._creating:
            joined.set()
        return await backup.create_download()

    monkeypatch.setattr(system, "create_download", create)
    started = threading.Event()
    resume = threading.Event()
    calls = []

    def blocked():
        calls.append(1)
        started.set()
        assert resume.wait(15)
        return original()

    monkeypatch.setattr(backup, "_publish_download", blocked)
    url = "/api/system/database/backup"
    first = asyncio.create_task(client.post(url))
    assert await asyncio.to_thread(started.wait, 10)
    second = asyncio.create_task(client.post(url))
    try:
        await asyncio.wait_for(joined.wait(), 10)
        assert not backup.recent_downloads()
    finally:
        resume.set()
    a, b = await asyncio.gather(first, second)
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json() and len(calls) == 1
    data = a.json()
    assert (await client.get("/api/system/database")).json()["downloads"][0] == data
    path = url + "/" + data["id"]
    result = await client.get(path)
    assert result.status_code == 200 and len(result.content) == data["size_bytes"]
    assert (
        hashlib.sha256(result.content).hexdigest()
        == result.headers["x-checksum-sha256"]
        == data["sha256"]
    )
    head = await client.head(path)
    assert not head.content and head.headers["accept-ranges"] == "bytes"
    chunk = await client.get(
        path, headers={"Range": "bytes=16-31", "If-Range": head.headers["etag"]}
    )
    assert chunk.status_code == 206 and chunk.content == result.content[16:32]
    wrong = await client.get(path, headers={"Range": "bytes=16-31", "If-Range": '"other"'})
    assert wrong.status_code == 200 and wrong.content == result.content
    assert (await client.get(path, headers={"Range": "bytes=99999999999-"})).status_code == 416
    assert (await client.get(url + "/restore.pending.db")).status_code == 404
    assert len(calls) == 1
    local = backup.download_snapshot(data["id"])[0]
    local.write_bytes(b"x" * len(result.content))
    assert (await client.get(path)).status_code == 404
    assert backup.recent_downloads() == []


@pytest.mark.sqlite_only
async def test_download_disconnect_can_rejoin_pending_creation(client, monkeypatch):
    started = threading.Event()
    done = threading.Event()

    def prepare():
        started.set()
        assert done.wait(10)
        return {"ok": True}

    monkeypatch.setattr(backup, "_publish_download", prepare)
    pending = asyncio.create_task(backup.create_download())
    assert await asyncio.to_thread(started.wait, 5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert len(backup._creating) == 1
    done.set()
    assert await backup.create_download() == {"ok": True}


async def test_slow_trace_uses_route_templates_and_bounded_timings(client, monkeypatch):
    m = metrics.get_metrics()
    m.reset()
    monkeypatch.setattr(metrics, "SLOW_REQUEST_S", 0)
    with metrics.timed_operation("archive_batch"):
        await client.get("/api/journeys/370516?private=never-show-this")
    row = m.describe()["slow_requests"][0]
    assert row["route"] == "/api/journeys/{journey_id}"
    assert "370516" not in str(row) and "never-show" not in str(row)
    assert row["worker_stages_at_end"] == ["archive_batch"]
    assert row["total_ms"] >= row["first_byte_ms"] >= row["sql_ms"] >= 0
    assert row["checkout_ms"] >= 0 and row["queries"] > 0
    for _ in range(70):
        m.record_request("GET", "/known", 200, 1.5, metrics._RequestTiming())
    assert len(m.describe()["slow_requests"]) == 64
    m.reset()


async def test_measurement_sharing_and_expiry(tmp_path, monkeypatch):
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def measure(*args):
        calls.append(args)
        entered.set()
        assert release.wait(10)
        return (100 * len(calls), 30)

    monkeypatch.setattr(paths, "directory_size", measure)

    def count():
        return paths.measure_archive_count(tmp_path, [".ts"], max_age_s=60)

    first = asyncio.create_task(count())
    assert await asyncio.to_thread(entered.wait, 5)
    other = asyncio.create_task(count())
    await asyncio.sleep(0.03)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await other == 30 and len(calls) == 1
    paths.forget_tree_measurements(preserved_root=tmp_path)
    assert await count() == 30 and len(calls) == 1
    assert await paths.measure_tree(tmp_path, [".ts"], max_age_s=60) == (200, 30)
    # Each destructive check still measures independently.
    assert await paths.measure_tree(tmp_path, [".ts"]) == (300, 30)
    assert await paths.measure_tree(tmp_path, [".ts"]) == (400, 30)
    await count()
    paths.forget_tree_measurements()
    await count()
    assert len(calls) == 6
    stamp, n, dev, ino = paths._archive_counts[(str(tmp_path), (".ts",))]
    paths._archive_counts[(str(tmp_path), (".ts",))] = (stamp - 61, n, dev, ino)
    await count()
    assert len(calls) == 7
    paths._archive_counts[(str(tmp_path), (".ts",))] = (stamp, n, dev, ino + 1)
    await count()
    assert len(calls) == 8
    assert metrics.get_metrics().durations["footage_walk"].count >= 8


async def test_tree_cache_discards_results_after_mid_walk_invalidation(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def walk(*args):
        calls.append(args)
        entered.set()
        assert release.wait(10)
        return 200, 20

    monkeypatch.setattr(paths, "directory_size", walk)
    one = asyncio.create_task(paths.measure_tree(tmp_path, max_age_s=60))
    assert await asyncio.to_thread(entered.wait, 5)
    two = asyncio.create_task(paths.measure_tree(tmp_path, max_age_s=60))
    await asyncio.sleep(0)
    paths.forget_tree_measurements()
    release.set()
    await asyncio.gather(one, two)
    assert len(calls) == 1
    await paths.measure_tree(tmp_path, max_age_s=60)
    assert len(calls) == 2
