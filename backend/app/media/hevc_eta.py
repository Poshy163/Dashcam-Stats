"""Wall-clock estimates for the single-worker HEVC archive schedule."""

import math
from collections import defaultdict

BETWEEN_CLIPS_S = 1
ETA_WINDOW = 64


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
        isinstance(elapsed, (float, int)) and not isinstance(elapsed, bool) and 0 < elapsed <= 7200
    )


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
