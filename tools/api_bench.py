"""Time the dashboard's read endpoints: first hit, warm repeats, and a parallel burst.

Phase 0 of docs/platform-migration-plan-2026-11-30.md. Run it before and after each phase
so every claimed speed-up has a number on both sides. Only GET requests are sent.

    python tools/api_bench.py http://192.168.1.16:8199 --api-key <key>

The key can also come from DASHCAM_API_KEY. Results print as a Markdown table; --json
writes the raw numbers too. The "first" column is only a cold measurement when the server
has just restarted -- otherwise it is the first request of this run.

Standard library only, so it runs from any Python 3.10+ without the backend installed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

#: What the overview, library, map, plates, OBD and queue pages fetch. `{journey}` is the
#: most recent journey, read from /api/status, so the list works on any library.
ENDPOINTS = (
    "/api/status",
    "/api/system/database",
    "/api/jobs/stats",
    "/api/jobs?page_size=50",
    "/api/journeys",
    "/api/journeys/{journey}",
    "/api/recordings",
    "/api/plates",
    "/api/plates/quality",
    "/api/vehicles",
    "/api/vehicles?page=40",
    # The Map page's own parameters. Without min_speed_kmh=5 this is the "dwell" view,
    # which is not pre-warmed and is not what a visitor's first paint waits on.
    "/api/map/heatmap?precision=3&min_speed_kmh=5",
    "/api/map/routes",
    "/api/map/coverage",
    "/api/logs",
    "/api/unit-logs",
    "/api/unit-logs/temperature",
    "/api/obd/drives",
    "/api/obd/drives/summary",
    "/api/ingest/status",
    "/api/ingest/history",
    "/api/search?q=S9",
    "/api/telemetry/quality",
    "/api/journeys/motion-quality",
    "/api/settings",
)

#: Endpoints fired in parallel bursts: one SQL-bound and two that build many objects.
BURST_ENDPOINTS = ("/api/status", "/api/journeys", "/api/plates")

_SERVER_TIMING = re.compile(r"(\w+);dur=([\d.]+)")


@dataclass
class Sample:
    status: int
    ms: float
    bytes: int
    app_ms: float | None = None
    db_ms: float | None = None


@dataclass
class Result:
    path: str
    first: Sample
    warm: list[Sample] = field(default_factory=list)

    @property
    def warm_median_ms(self) -> float:
        return statistics.median(s.ms for s in self.warm) if self.warm else self.first.ms

    def warm_median(self, attr: str) -> float | None:
        values = [getattr(s, attr) for s in self.warm if getattr(s, attr) is not None]
        return statistics.median(values) if values else None


@dataclass
class Burst:
    path: str
    requests: int
    concurrency: int
    single_ms: float
    wall_ms: float
    p50_ms: float
    max_ms: float


class Client:
    def __init__(self, base: str, api_key: str | None, timeout: float) -> None:
        self.base = base.rstrip("/")
        self.headers = {"Accept": "application/json", "Cache-Control": "no-store"}
        if api_key:
            self.headers["X-API-Key"] = api_key
        self.timeout = timeout

    def get(self, path: str) -> tuple[Sample, bytes]:
        request = urllib.request.Request(self.base + path, headers=self.headers)
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                status, timing = response.status, response.headers.get("Server-Timing", "")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            status, timing = exc.code, exc.headers.get("Server-Timing", "")
        elapsed = (time.perf_counter() - started) * 1000
        parts = {name: float(value) for name, value in _SERVER_TIMING.findall(timing or "")}
        return Sample(status, elapsed, len(body), parts.get("app"), parts.get("db")), body


def measure(client: Client, path: str, warm_runs: int) -> Result:
    first, _ = client.get(path)
    result = Result(path, first)
    for _ in range(warm_runs):
        sample, _ = client.get(path)
        result.warm.append(sample)
    return result


def burst(client: Client, path: str, requests: int, concurrency: int) -> Burst:
    single, _ = client.get(path)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        samples = list(pool.map(lambda _: client.get(path)[0], range(requests)))
    wall = (time.perf_counter() - started) * 1000
    latencies = sorted(s.ms for s in samples)
    return Burst(
        path,
        requests,
        concurrency,
        round(single.ms, 1),
        round(wall, 1),
        round(latencies[len(latencies) // 2], 1),
        round(latencies[-1], 1),
    )


def latest_journey(client: Client) -> int | None:
    sample, body = client.get("/api/status")
    if sample.status != 200:
        return None
    try:
        return int((json.loads(body).get("latest_journey") or {})["id"])
    except (KeyError, TypeError, ValueError):
        return None


def _fmt(value: float | None) -> str:
    return "" if value is None else f"{value:,.0f}"


def report(results: list[Result], bursts: list[Burst], metrics: dict | None) -> str:
    lines = [
        "| Endpoint | Status | Bytes | First (ms) | Warm median (ms) | Server app (ms) | SQL (ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in sorted(results, key=lambda r: r.warm_median_ms, reverse=True):
        lines.append(
            f"| `{r.path}` | {r.first.status} | {r.first.bytes:,} | {_fmt(r.first.ms)} "
            f"| {_fmt(r.warm_median_ms)} | {_fmt(r.warm_median('app_ms'))} "
            f"| {_fmt(r.warm_median('db_ms'))} |"
        )
    if bursts:
        lines += [
            "",
            "| Burst | One request (ms) | Requests x concurrency | Wall (ms) | p50 (ms) | Max (ms) |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for b in bursts:
            lines.append(
                f"| `{b.path}` | {_fmt(b.single_ms)} | {b.requests} x {b.concurrency} "
                f"| {_fmt(b.wall_ms)} | {_fmt(b.p50_ms)} | {_fmt(b.max_ms)} |"
            )
    if metrics:
        loop, database = metrics.get("event_loop", {}), metrics.get("database", {})
        recent, overall = loop.get("recent", {}), loop.get("since_start", {})
        # No samples means the watchdog is not running (a server started without its
        # lifespan), not a loop that never lags -- say so rather than print a zero.
        lag = (
            f"event-loop lag over the last {recent.get('window_s')} s: "
            f"p95 {recent.get('p95_ms')} ms, max {recent.get('max_ms')} ms, "
            f"{recent.get('stalls_over_100ms')} stalls over 100 ms "
            f"(since start: max {overall.get('max_ms')} ms, "
            f"{overall.get('stalls_over_100ms')} stalls)"
            if recent.get("samples")
            else "event-loop lag not sampled (watchdog not running)"
        )
        lines += [
            "",
            f"Server up {metrics.get('uptime_s', 0):,.0f} s. {lag}. Since start: "
            f"database lock retries {database.get('lock_retries')}, "
            f"failures {database.get('lock_failures')}.",
        ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="e.g. http://192.168.1.16:8199")
    parser.add_argument("--api-key", default=os.environ.get("DASHCAM_API_KEY"))
    parser.add_argument("--warm", type=int, default=3, help="warm repeats per endpoint")
    parser.add_argument("--burst", type=int, default=20, help="requests per burst (0 skips)")
    parser.add_argument(
        "--concurrency", type=int, default=6, help="parallel connections (a browser uses 6)"
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--only", action="append", help="time only these paths (repeatable)")
    parser.add_argument("--json", dest="json_path", help="also write raw results here")
    args = parser.parse_args(argv)

    client = Client(args.base, args.api_key, args.timeout)
    probe, _ = client.get("/api/system/info")
    if probe.status == 401:
        print("401 from /api/system/info: pass --api-key or set DASHCAM_API_KEY", file=sys.stderr)
        return 2

    journey = latest_journey(client)
    paths = args.only or [
        p.replace("{journey}", str(journey)) for p in ENDPOINTS if journey or "{" not in p
    ]

    results = []
    for path in paths:
        results.append(measure(client, path, args.warm))
        print(f"  {path}: {results[-1].first.ms:,.0f} ms first", file=sys.stderr)

    bursts = (
        [burst(client, p, args.burst, args.concurrency) for p in BURST_ENDPOINTS]
        if args.burst > 0 and not args.only
        else []
    )

    sample, body = client.get("/api/system/metrics")
    metrics = json.loads(body) if sample.status == 200 else None

    print(report(results, bursts, metrics))
    if args.json_path:
        with open(args.json_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "base": client.base,
                    "taken_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "results": [asdict(r) for r in results],
                    "bursts": [asdict(b) for b in bursts],
                    "server_metrics": metrics,
                },
                handle,
                indent=2,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
