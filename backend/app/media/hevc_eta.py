"""Wall-clock estimates for the primary HEVC archive and independent CPU retries."""

import math
from collections import defaultdict

BETWEEN_CLIPS_S = 1
CPU_SLOTS = 1
CPU_WINDOW_HOURS = 2
ETA_WINDOW = 64
_MAX_SAMPLE_S = 7200


def _batch_id(row: dict) -> str | None:
    key = row.get("batch_id")
    return key if isinstance(key, str) and key and row.get("batch_size") == 2 else None


def _mode(row: dict) -> tuple[str, bool] | None:
    if _batch_id(row):
        # Software retries still occupy the same two-clip scheduling slot.
        return "hevc_vaapi", True
    if row.get("batch_id") or row.get("batch_size", 1) != 1:
        return None
    if row.get("encoder") in ("libx265", "hevc_vaapi"):
        return row["encoder"], False
    return None


def _timed(row: dict) -> bool:
    elapsed = row.get("elapsed_s")
    return (
        isinstance(elapsed, (float, int))
        and not isinstance(elapsed, bool)
        and 0 < elapsed <= _MAX_SAMPLE_S
    )


def _cpu_start(row: dict, now_s: float) -> float | None:
    start = row.get("started_unix_s")
    if isinstance(start, (int, float)) and not isinstance(start, bool) and 0 <= start <= now_s:
        return start
    return None


def _cpu_timings(recent: list[dict], now_s: float) -> tuple[list[float], float]:
    """Measure time in each clip and the wait between adjacent decisions, newest first.

    Elapsed time already includes mid-clip holds. The gap between an older finish
    and the next start includes cooling, interruptions and the scheduler delay.
    Skip gaps across bad data, legacy parallel work and multi-hour outages.
    """
    timings = []
    waits = []
    newer_start = None
    for row in recent[:ETA_WINDOW]:
        if not isinstance(row, dict) or _mode(row) != ("libx265", False) or not _timed(row):
            newer_start = None
            continue
        elapsed = row["elapsed_s"]
        timings.append(elapsed)
        start = _cpu_start(row, now_s)
        if start is None or start + elapsed > now_s or row.get("cpu_slot", 0) != 0:
            newer_start = None
            continue
        if newer_start is not None:
            wait = newer_start - (start + elapsed)
            if BETWEEN_CLIPS_S <= wait <= _MAX_SAMPLE_S:
                waits.append(wait)
        newer_start = start
    # Require at least three decisions before extrapolating their waits.
    return timings, sum(waits) / len(waits) if len(waits) >= 2 else BETWEEN_CLIPS_S


def cpu_flow(arrivals: int, decisions: int, outstanding: int, *, running: bool) -> dict:
    """Use wall time, including holds and interruptions, for the net queue trend.

    Arrivals count original front size misses and decisions count terminal
    retries. The live eligibility check can exclude a subsequently locked clip.
    """
    growth = (arrivals - decisions) / CPU_WINDOW_HOURS
    seconds = None
    if running and decisions >= 3 and growth < 0:
        seconds = math.ceil(outstanding * 3600 / -growth)
    return {
        "window_hours": CPU_WINDOW_HOURS,
        "arrivals": arrivals,
        "decisions": decisions,
        "net_per_hour": growth,
        "drain_eta_seconds": seconds,
    }


def cpu_eta(recent: list[dict], active: list[dict], remaining: int, now_s: float) -> dict:
    """Time to drain the current CPU backlog, excluding future skips from the primary queue.

    The caller scopes evidence to retries and excludes active recordings from remaining.
    Prior two-slot releases can leave two interrupted jobs awaiting recovery.
    """
    timings, wait = _cpu_timings(recent, now_s)
    seconds = None
    rate = None
    if len(timings) >= 3 and len(active) <= CPU_SLOTS:
        mean = sum(timings) / len(timings)
        pace = mean + wait
        rate = 3600 / pace
        pending = remaining * pace
        if active:
            start = _cpu_start(active[0], now_s)
            spent = now_s - start if start is not None else 0.0
            pending += max(1, mean - spent)
        seconds = math.ceil(pending)
    elif not remaining and not active:
        seconds = 0
    return {"eta_seconds": seconds, "eta_samples": len(timings), "clips_per_hour": rate}


def eta(recent: list[dict], active: list[dict] | dict | None, remaining: int, now_s: float) -> dict:
    """Use the running schedule, or the newest timed evidence between jobs.

    The eligible count excludes all active clips. A pair shares a start time and
    one pacing delay, even when its first clip has already finished.
    """
    running = [active] if isinstance(active, dict) else active or []
    current = running[0] if running else {}
    rows = [row for row in recent[:ETA_WINDOW] if isinstance(row, dict)]
    mode = _mode(current)
    if not mode:
        for row in rows:
            if _timed(row) and (mode := _mode(row)):
                break
    encoder, parallel = mode or (None, False)
    timings: list[float] = []
    if parallel:
        batches: dict[str, list[dict]] = defaultdict(list)
        active_ids = {_batch_id(row) for row in running}
        for row in rows:
            key = _batch_id(row)
            if key and key not in active_ids:
                batches[key].append(row)
        for pair in batches.values():
            if len(pair) != 2 or not all(map(_timed, pair)):
                continue
            if pair[0].get("started_unix_s") != pair[1].get("started_unix_s"):
                continue
            timings.append(max(row["elapsed_s"] for row in pair))
    elif encoder:
        timings = [row["elapsed_s"] for row in rows if _mode(row) == mode and _timed(row)]

    width = 2 if parallel else 1
    seconds = None
    rate = None
    if len(timings) >= 3:
        mean = sum(timings) / len(timings)
        pace = mean + BETWEEN_CLIPS_S
        rate = 3600 * width / pace
        pending = math.ceil(remaining / width) * pace
        if running:
            started = current.get("started_unix_s")
            spent = max(0, now_s - started) if isinstance(started, (float, int)) else 0
            pending += max(1, mean - spent)
        seconds = math.ceil(pending)
    elif not remaining and not running:
        seconds = 0

    result = {"eta_seconds": seconds, "eta_samples": len(timings) * width, "eta_encoder": encoder}
    # Preserve the legacy single-job call's three-field result. Status uses a list.
    if isinstance(active, dict) and not parallel:
        return result
    return {
        **result,
        "eta_batches": len(timings) if parallel else 0,
        "eta_parallel": parallel,
        "clips_per_hour": rate,
    }
