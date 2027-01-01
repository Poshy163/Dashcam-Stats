"""Live indicators must remain readable when library stats are cold or out of date."""

import asyncio

from app.api.routes import system


async def test_shared_refresh_runs_after_request_and_retains_last_good_snapshot(
    client, monkeypatch
):
    started, release = asyncio.Event(), asyncio.Event()
    original = system._recording_rollup
    calls = 0

    async def slow(session):
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return await original(session)

    monkeypatch.setattr(system, "_volume_space", lambda _: (120, 200))
    monkeypatch.setattr(system, "_recording_rollup", slow)
    try:
        cold = (await client.get("/api/overview")).json()
        assert cold["volume_free_bytes"] == 120 and cold["worker_available"] in (True, False)
        assert cold["refreshing"] and cold["snapshot"] is None and not cold["as_of"]
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.gather(*(client.get("/api/overview") for _ in range(4)))
        cache = system._overview
        assert calls == 1 and cache.task
        release.set()
        await cache.task
        warm = (await client.get("/api/overview")).json()
        assert not warm["refreshing"] and warm["as_of"]
        assert warm["snapshot"]["totals"] == (await client.get("/api/status")).json()["totals"]
        assert {"recordings", "telemetry_points", "tracked_objects", "plates"} <= warm[
            "timings_ms"
        ].keys()
        assert calls == 2  # explicit /status remains synchronous

        started.clear()
        release.clear()
        cache.next_refresh = 0
        monkeypatch.setattr(system, "_volume_space", lambda _: (0, 200))
        stale = (await client.get("/api/overview")).json()
        assert stale["refreshing"] and stale["as_of"] == warm["as_of"]
        assert stale["snapshot"]["storage"]["volume_free_bytes"] == 0
        assert stale["snapshot"]["totals"] == warm["snapshot"]["totals"]
        await asyncio.wait_for(started.wait(), 5)
        release.set()
        await cache.task

        async def broken(*args, **kwargs):
            raise RuntimeError("private detail")

        monkeypatch.setattr(system, "_library_status", broken)
        cache.next_refresh = 0
        previous_stamp = cache.as_of
        await client.get("/api/overview")
        if cache.task:
            await cache.task
        result = await client.get("/api/overview")
        failure = result.json()
        assert failure["refresh_failed"] and not failure["refreshing"]
        assert failure["snapshot"] and cache.as_of == previous_stamp
        assert "private detail" not in result.text
    finally:
        await system.stop_overview()


async def test_shutdown_cancels_pending_overview(client, monkeypatch):
    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(system, "_library_status", blocked)
    await client.get("/api/overview")
    task = system._overview.task
    await system.stop_overview()
    assert task.cancelled() and system._overview is None
