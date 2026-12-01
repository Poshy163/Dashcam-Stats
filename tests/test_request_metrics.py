"""Phase 0 instrumentation: request timing, SQL attribution, loop lag and lock retries."""

from __future__ import annotations

import asyncio
import re
import sqlite3

import pytest
from sqlalchemy.exc import OperationalError

from app.core.metrics import UNMATCHED, get_metrics
from app.db.retry import retry_on_locked


@pytest.fixture(autouse=True)
def _fresh_metrics():
    get_metrics().reset()
    yield
    get_metrics().reset()


def _route(rows, method, route):
    return next(row for row in rows if row["method"] == method and row["route"] == route)


async def test_server_timing_header_splits_app_and_sql_time(client):
    response = await client.get("/api/journeys")

    assert response.status_code == 200
    header = response.headers["server-timing"]
    match = re.fullmatch(r'app;dur=([\d.]+), db;dur=([\d.]+);desc="(\d+) queries"', header)
    assert match, header
    app_ms, db_ms, queries = float(match[1]), float(match[2]), int(match[3])
    # The route reads the database, so a header that reported no queries would mean the
    # SQL hooks are not attributing work to the request -- a zero masquerading as a
    # measurement.
    assert queries > 0
    assert 0 < db_ms <= app_ms


async def test_requests_are_aggregated_by_route_template_not_raw_path(client):
    for journey_id in (101, 202, 303):
        await client.get(f"/api/journeys/{journey_id}")
    await client.get("/api/definitely-not-a-route")

    body = (await client.get("/api/system/metrics")).json()
    routes = body["routes"]

    templated = _route(routes, "GET", "/api/journeys/{journey_id}")
    assert templated["count"] == 3
    assert not any("101" in row["route"] for row in routes)
    # Unmatched, or the SPA's catch-all when a built frontend is present (as in the image):
    # a template either way, never the raw path.
    stray = [row for row in routes if row["route"] in (UNMATCHED, "/{full_path:path}")]
    assert sum(row["count"] for row in stray) == 1
    assert not any("definitely-not-a-route" in row["route"] for row in routes)
    for key in ("p50_ms", "p95_ms", "max_ms", "db_mean_ms", "queries_mean"):
        assert key in templated
    assert body["uptime_s"] >= 0
    assert response_has_no_store(await client.get("/api/system/metrics"))


def response_has_no_store(response) -> bool:
    return "no-store" in response.headers.get("cache-control", "")


async def test_lock_retries_and_failures_are_counted():
    locked = OperationalError("UPDATE x", {}, sqlite3.OperationalError("database is locked"))
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls < 3:
            raise locked
        return "written"

    assert await retry_on_locked(flaky, what="test write", base_delay_s=0) == "written"

    async def always_locked():
        raise locked

    with pytest.raises(OperationalError):
        await retry_on_locked(always_locked, what="doomed write", attempts=2, base_delay_s=0)

    database = get_metrics().describe()["database"]
    assert database["lock_retries"] == 3
    assert database["lock_failures"] == 1
    assert database["lock_retries_by_operation"] == {"test write": 2, "doomed write": 1}


async def test_unrelated_errors_are_not_counted_as_lock_failures():
    async def broken():
        raise ValueError("not a lock")

    with pytest.raises(ValueError):
        await retry_on_locked(broken, what="other", base_delay_s=0)

    database = get_metrics().describe()["database"]
    assert database["lock_retries"] == 0
    assert database["lock_failures"] == 0


async def test_event_loop_watch_records_a_blocked_loop():
    from app.core.metrics import watch_event_loop

    watcher = asyncio.create_task(watch_event_loop(interval_s=0.01))
    try:
        await asyncio.sleep(0.03)
        # Hold the loop the way a synchronous call on it would.
        import time

        time.sleep(0.15)
        await asyncio.sleep(0.03)
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher

    loop = get_metrics().describe()["event_loop"]
    assert loop["recent"]["samples"] >= 2
    assert loop["recent"]["max_ms"] >= 100
    assert loop["recent"]["stalls_over_100ms"] >= 1
    assert loop["since_start"]["max_ms"] == loop["recent"]["max_ms"]
    assert loop["since_start"]["stalls_over_100ms"] == loop["recent"]["stalls_over_100ms"]


def test_recent_loop_lag_forgets_what_the_window_has_dropped():
    """An old stall must leave the recent window while staying in the since-start totals."""
    from app.core.metrics import LAG_SAMPLES

    metrics = get_metrics()
    metrics.record_lag(2.5)
    for _ in range(LAG_SAMPLES):
        metrics.record_lag(0.001)

    loop = metrics.describe()["event_loop"]
    assert loop["recent"]["max_ms"] < 100
    assert loop["recent"]["stalls_over_100ms"] == 0
    assert loop["since_start"]["max_ms"] == 2500.0
    assert loop["since_start"]["stalls_over_100ms"] == 1
