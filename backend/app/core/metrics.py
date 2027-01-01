"""Request latency, event-loop lag and database-lock counters, kept in memory.

Phase 0 of ``docs/platform-migration-plan-2026-11-30.md``: measure before changing the
engine or the process layout. Three things decide whether this app feels slow, and none of
them was visible without attaching a profiler to the container:

* how long each route takes, and how much of that is SQL;
* how late the event loop runs, which is what every request, heartbeat and worker on it
  waits behind when something holds the GIL or blocks the loop;
* how often a write found SQLite locked and had to retry.

Nothing here persists. A restart starts the counters again, and ``describe`` reports the
uptime they cover so a number is never read without its window.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import Pool
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Recent samples kept per route for percentiles. Counts, totals and maxima cover the
#: whole uptime; percentiles describe the most recent requests, which is what a regression
#: shows up in first.
RECENT_SAMPLES = 512

#: How often the loop watchdog wakes, and how many of its readings are kept (ten minutes).
LAG_INTERVAL_S = 0.5
LAG_SAMPLES = 1200
#: A loop that runs this late has visibly stalled every request that was waiting on it.
LAG_STALL_S = 0.1

#: Bucket for paths that matched no route (unknown /api paths, the asset mount). Keyed on
#: the route *template*, never the raw path, so ids cannot grow the table without bound.
UNMATCHED = "(unmatched)"

# Only fixed names are accepted. These also go into the worker heartbeat.
_DURATIONS = (
    "sqlite_writer",
    "footage_walk",
    "scan_full",
    "scan_targeted",
    "scan_maintenance",
    "archive_batch",
    "archive_retry",
    "radio_checkpoint",
    "commit_queue_wait",
    "publish_batch",
    "file_sync",
    "directory_sync",
    "rename",
    "card_reclaim",
    "receive_gap",
)


@dataclass
class DurationStats:
    count: int = 0
    total_s: float = 0.0
    max_s: float = 0.0
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=RECENT_SAMPLES))

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total_s += seconds
        self.max_s = max(self.max_s, seconds)
        self.recent.append(seconds)

    def describe(self) -> dict[str, Any]:
        samples = sorted(self.recent)
        return {
            "count": self.count,
            "total_ms": _ms(self.total_s),
            "max_ms": _ms(self.max_s),
            "p50_ms": _ms(_percentile(samples, 0.5)),
            "p95_ms": _ms(_percentile(samples, 0.95)),
            "p99_ms": _ms(_percentile(samples, 0.99)),
        }


@dataclass
class _RequestTiming:
    db_s: float = 0.0
    queries: int = 0
    before_checkout: float | None = None
    checkout_s: float = 0.0
    stream_fetch_s: float = 0.0
    shape_s: float = 0.0
    first_byte_s: float | None = None
    send_s: float = 0.0


SLOW_REQUEST_S = 1.0
_STAGE_NAMES = frozenset(
    {"scan_full", "scan_targeted", "scan_maintenance", "archive_batch", "archive_retry"}
)


_current: contextvars.ContextVar[_RequestTiming | None] = contextvars.ContextVar(
    "dashcam_request_timing", default=None
)


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, round(fraction * (len(sorted_values) - 1))))
    return sorted_values[index]


def _ms(seconds: float) -> float:
    return round(seconds * 1000.0, 1)


@dataclass
class RouteStats:
    count: int = 0
    server_errors: int = 0
    total_s: float = 0.0
    db_s: float = 0.0
    queries: int = 0
    max_s: float = 0.0
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=RECENT_SAMPLES))

    def add(self, elapsed_s: float, timing: _RequestTiming, status: int) -> None:
        self.count += 1
        self.total_s += elapsed_s
        self.db_s += timing.db_s
        self.queries += timing.queries
        self.max_s = max(self.max_s, elapsed_s)
        if status >= 500:
            self.server_errors += 1
        self.recent.append(elapsed_s)

    def describe(self) -> dict[str, Any]:
        recent = sorted(self.recent)
        count = max(1, self.count)
        return {
            "count": self.count,
            "server_errors": self.server_errors,
            "mean_ms": _ms(self.total_s / count),
            "p50_ms": _ms(_percentile(recent, 0.50)),
            "p95_ms": _ms(_percentile(recent, 0.95)),
            "p99_ms": _ms(_percentile(recent, 0.99)),
            "max_ms": _ms(self.max_s),
            "db_mean_ms": _ms(self.db_s / count),
            "queries_mean": round(self.queries / count, 1),
            "total_s": round(self.total_s, 2),
        }


class Metrics:
    def __init__(self) -> None:
        self._duration_lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.started_at = time.time()
        self.slow: deque[dict] = deque(maxlen=64)
        self.active: dict[str, int] = {}
        self.routes: dict[tuple[str, str], RouteStats] = {}
        self.lag: deque[float] = deque(maxlen=LAG_SAMPLES)
        self.lag_max_s = 0.0
        self.lag_stalls = 0
        self.lock_retries = 0
        self.lock_failures = 0
        self.lock_retries_by_operation: dict[str, int] = {}
        with self._duration_lock:
            self.durations = {name: DurationStats() for name in _DURATIONS}

    # -- recording -------------------------------------------------------------------

    def record_request(
        self, method: str, route: str, status: int, elapsed_s: float, timing: _RequestTiming
    ) -> None:
        stats = self.routes.get((method, route))
        if stats is None:
            stats = self.routes[(method, route)] = RouteStats()
        stats.add(elapsed_s, timing, status)
        if elapsed_s >= SLOW_REQUEST_S:
            # Bounded and template-only. Never retain URLs, IDs, bind values,
            # credentials or payloads. Checkout includes any connection setup.
            self.slow.appendleft(
                {
                    "ended_at": datetime.now(UTC).isoformat(),
                    "route": route,
                    "method": method
                    if method in {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"}
                    else "OTHER",
                    "status": status,
                    "total_ms": _ms(elapsed_s),
                    "first_byte_ms": _ms(timing.first_byte_s)
                    if timing.first_byte_s is not None
                    else None,
                    "checkout_ms": _ms(timing.checkout_s),
                    "sql_ms": _ms(timing.db_s),
                    "queries": timing.queries,
                    "stream_fetch_ms": _ms(timing.stream_fetch_s),
                    "sample_format_ms": _ms(timing.shape_s),
                    "send_ms": _ms(timing.send_s),
                    "worker_stages_at_end": _worker_stages(),
                }
            )

    def record_lag(self, lag_s: float) -> None:
        lag_s = max(0.0, lag_s)
        self.lag.append(lag_s)
        self.lag_max_s = max(self.lag_max_s, lag_s)
        if lag_s >= LAG_STALL_S:
            self.lag_stalls += 1

    def record_lock_retry(self, operation: str) -> None:
        self.lock_retries += 1
        self.lock_retries_by_operation[operation] = (
            self.lock_retries_by_operation.get(operation, 0) + 1
        )

    def record_lock_failure(self) -> None:
        self.lock_failures += 1

    def record_duration(self, name: str, seconds: float) -> None:
        # Publication runs in a thread, and sampling happens on the event loop.
        with self._duration_lock:
            if name in self.durations:
                self.durations[name].add(max(0.0, seconds))

    # -- reporting -------------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        routes = [
            {"method": method, "route": route, **stats.describe()}
            for (method, route), stats in self.routes.items()
        ]
        # Costliest first: total time is what the process actually spent on a route.
        routes.sort(key=lambda row: row["total_s"], reverse=True)
        lag = sorted(self.lag)
        with self._duration_lock:
            timings = {key: stat.describe() for key, stat in self.durations.items() if stat.count}
        return {
            "since": self.started_at,
            "uptime_s": round(time.time() - self.started_at, 1),
            "routes": routes,
            "slow_requests": list(self.slow),
            "active_stages": sorted(self.active),
            # Two windows, named, because they answer different questions: is the loop
            # stalling *now* (the last ten minutes of samples), and has it ever stalled
            # since start. One unlabelled block mixing them made an overnight worst case
            # read as current.
            "event_loop": {
                "interval_ms": _ms(LAG_INTERVAL_S),
                "recent": {
                    "window_s": round(len(lag) * LAG_INTERVAL_S),
                    "samples": len(lag),
                    "p50_ms": _ms(_percentile(lag, 0.50)),
                    "p95_ms": _ms(_percentile(lag, 0.95)),
                    "p99_ms": _ms(_percentile(lag, 0.99)),
                    "max_ms": _ms(lag[-1] if lag else 0.0),
                    "stalls_over_100ms": sum(1 for value in lag if value >= LAG_STALL_S),
                },
                "since_start": {
                    "max_ms": _ms(self.lag_max_s),
                    "stalls_over_100ms": self.lag_stalls,
                },
            },
            "database": {
                "operation_timings": timings,
                "lock_retries": self.lock_retries,
                "lock_failures": self.lock_failures,
                "lock_retries_by_operation": dict(
                    sorted(
                        self.lock_retries_by_operation.items(),
                        key=lambda item: item[1],
                        reverse=True,
                    )
                ),
            },
        }


_metrics = Metrics()


def get_metrics() -> Metrics:
    return _metrics


@contextmanager
def timed_operation(name: str):
    started = time.perf_counter()
    if name in _STAGE_NAMES:
        _metrics.active[name] = _metrics.active.get(name, 0) + 1
    try:
        yield
    finally:
        if name in _STAGE_NAMES:
            count = _metrics.active.get(name, 0)
            if count <= 1:
                _metrics.active.pop(name, None)
            else:
                _metrics.active[name] = count - 1
        _metrics.record_duration(name, time.perf_counter() - started)


def _worker_stages() -> list[str] | None:
    """Read only the last reported, fixed workload labels on a slow request."""
    from app.core import roles
    from app.workers.remote import heartbeat

    if roles.runs_analysis():
        return sorted(_metrics.active)
    try:
        stages = (heartbeat() or {}).get("metrics", {}).get("active_stages")
        return sorted(_STAGE_NAMES.intersection(stages)) if isinstance(stages, list) else None
    except (OSError, TypeError, ValueError, AttributeError):
        return None


async def timed_stream(rows):
    """Server-side cursors fetch after execute. Exclude work done by the consumer."""
    timing = _current.get()
    iterator = aiter(rows)
    while True:
        start = time.perf_counter()
        try:
            row = await anext(iterator)
        except StopAsyncIteration:
            break
        finally:
            if timing is not None:
                timing.stream_fetch_s += time.perf_counter() - start
        yield row


@contextmanager
def timed_sample_format():
    timing = _current.get()
    start = time.perf_counter()
    try:
        yield
    finally:
        if timing is not None:
            timing.shape_s += time.perf_counter() - start


# ------------------------------------------------------------------------------------
# SQL time
# ------------------------------------------------------------------------------------


def _before_orm_execute(state) -> None:
    timing = _current.get()
    if timing is not None:
        timing.before_checkout = time.perf_counter()


def _pool_checkout(connection, record, proxy) -> None:
    timing = _current.get()
    if timing is not None and timing.before_checkout is not None:
        timing.checkout_s += time.perf_counter() - timing.before_checkout
        timing.before_checkout = None


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany) -> None:
    if context is not None and _current.get() is not None:
        _current.get().before_checkout = None
        context._dashcam_started = time.perf_counter()


def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany) -> None:
    timing = _current.get()
    started = getattr(context, "_dashcam_started", None)
    if timing is None or started is None:
        return
    # Wall time around the driver call. For aiosqlite that includes fetching every row,
    # because SQLAlchemy's adapter prefetches results inside execute, and any time the
    # call spent waiting for the event loop to resume it -- which is the cost the request
    # actually paid.
    timing.db_s += time.perf_counter() - started
    timing.queries += 1


def install_sql_timing() -> None:
    """Attribute SQL time to the request that issued it. Idempotent."""
    if not event.contains(Engine, "before_cursor_execute", _before_cursor_execute):
        event.listen(Session, "do_orm_execute", _before_orm_execute)
        event.listen(Pool, "checkout", _pool_checkout)
        event.listen(Engine, "before_cursor_execute", _before_cursor_execute)
        event.listen(Engine, "after_cursor_execute", _after_cursor_execute)


# ------------------------------------------------------------------------------------
# Request timing
# ------------------------------------------------------------------------------------


def _route_template(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) and path else UNMATCHED


class RequestTimingMiddleware:
    """Time every HTTP request and add a ``Server-Timing`` header.

    Pure ASGI for the same reason as ``AuthGate``: ``BaseHTTPMiddleware`` runs the app in
    a separate task and buffers streaming responses, which would change what is measured.

    The header carries ``app`` (time to the first response byte) and ``db`` (SQL time in
    the same window), so the browser's network panel splits Python from SQLite with no
    access to the container. The recorded total runs to the end of the body.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        timing = _RequestTiming()
        token = _current.set(timing)
        started = time.perf_counter()
        status = 500

        async def send_with_timing(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                elapsed = time.perf_counter() - started
                timing.first_byte_s = elapsed
                MutableHeaders(scope=message).append(
                    "Server-Timing",
                    f"app;dur={elapsed * 1000:.1f}, "
                    f'db;dur={timing.db_s * 1000:.1f};desc="{timing.queries} queries"',
                )
            before = time.perf_counter()
            try:
                await send(message)
            finally:
                timing.send_s += time.perf_counter() - before

        try:
            await self.app(scope, receive, send_with_timing)
        finally:
            _current.reset(token)
            _metrics.record_request(
                scope.get("method", "GET"),
                _route_template(scope),
                status,
                time.perf_counter() - started,
                timing,
            )


# ------------------------------------------------------------------------------------
# Event-loop lag
# ------------------------------------------------------------------------------------


async def watch_event_loop(interval_s: float = LAG_INTERVAL_S) -> None:
    """Record how late the loop wakes a sleeper. Runs until cancelled.

    A sleep that returns 300 ms late means every coroutine on the loop -- API requests,
    the ingest heartbeats, the workers' bookkeeping -- was held up for those 300 ms.
    """
    loop = asyncio.get_running_loop()
    while True:
        before = loop.time()
        await asyncio.sleep(interval_s)
        _metrics.record_lag(loop.time() - before - interval_s)
