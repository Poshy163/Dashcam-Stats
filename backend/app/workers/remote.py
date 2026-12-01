"""What the web API knows about analysis, whichever process runs it.

With ``DASHCAM_ROLE=all`` every function here asks the worker pool, the scheduler and the
media stack in this process, exactly as the routes used to directly. With ``web`` the
analysis lives in the worker process: state comes from its heartbeat
(``app.workers.process``) and operations that need its memory go to it as commands
(``app.core.shared_state``). Routes call these and stay the same in both layouts.

A heartbeat older than ``STALE_S`` is treated as absent: the worker is starting, restarting
or wedged, and the API says so rather than presenting the last thing it heard as current.
"""

from __future__ import annotations

from typing import Any

from app.core import roles, shared_state
from app.core.shared_state import RemoteCommandError, RemoteUnavailableError
from app.workers.process import CPU_HEARTBEAT, HEARTBEAT, scan_summary
from app.workers.scheduler import get_scheduler

__all__ = [
    "STALE_S",
    "RemoteCommandError",
    "RemoteUnavailableError",
    "cpu_heartbeat",
    "hardware",
    "heartbeat",
    "media_health",
    "media_policy",
    "pool_status",
    "process_new",
    "reset_and_rebuild",
    "restart_worker",
    "runtime",
    "scan_now",
    "scheduler_healthy",
    "scheduler_tasks",
    "worker_process",
]

#: Several missed beats (they come every two seconds) before the worker counts as gone.
STALE_S = 15.0

#: Scans walk the share and can regroup journeys afterwards; a full reset waits for the
#: runs in flight to stop. Both used to hold the request open for as long as they took.
SCAN_TIMEOUT_S = 900.0
RESET_TIMEOUT_S = 600.0
COMMAND_TIMEOUT_S = 60.0

_NOT_REPORTING = "the analysis worker is not reporting"


def _local() -> bool:
    return roles.runs_analysis()


def _fresh(name: str, supervisor: Any) -> dict[str, Any] | None:
    beat = shared_state.read(name, max_age_s=STALE_S)
    if beat is None:
        return None
    if supervisor is not None:
        # A worker killed outright cannot withdraw its heartbeat, and for STALE_S its last
        # one still looks fresh. Anything written before the current worker started belongs
        # to a process that no longer exists, so a crash reads as one at once.
        if not getattr(supervisor, "running", True):
            return None
        started = getattr(supervisor, "started_at", None)
        if started is not None and float(beat.get("written_at", 0)) < started:
            return None
    return beat


def heartbeat() -> dict[str, Any] | None:
    """The main analysis worker's heartbeat, if it is current."""
    if _local():
        return None
    from app.core.supervisor import get_supervisor

    return _fresh(HEARTBEAT, get_supervisor())


def cpu_heartbeat() -> dict[str, Any] | None:
    """The CPU assist worker's heartbeat, while it is running and current."""
    if _local():
        return None
    from app.core.supervisor import get_cpu_supervisor

    supervisor = get_cpu_supervisor()
    return None if supervisor is None else _fresh(CPU_HEARTBEAT, supervisor)


def pool_status() -> dict[str, Any]:
    if _local():
        from app.workers.worker import get_worker_pool

        pool = get_worker_pool()
        return {
            "healthy": pool.healthy,
            "worker_count": pool.worker_count,
            "active": pool.current_jobs(),
        }
    beat = heartbeat()
    pool = (
        dict(beat["pool"])
        if beat is not None
        else {"healthy": False, "worker_count": 0, "active": []}
    )
    # The CPU assist worker's jobs are the queue's too. Its health is its own business:
    # it is optional, and the main worker is the one /health answers for.
    assist = cpu_heartbeat()
    if assist is not None:
        pool["worker_count"] = pool["worker_count"] + assist["pool"]["worker_count"]
        pool["active"] = [
            *pool["active"],
            *({**job, "worker": "cpu"} for job in assist["pool"]["active"]),
        ]
    return pool


def scheduler_tasks() -> list[dict[str, Any]]:
    local = get_scheduler().describe()
    if _local():
        return local
    beat = heartbeat()
    return [*(beat["scheduler"]["tasks"] if beat else []), *local]


def scheduler_healthy() -> bool:
    if _local():
        return get_scheduler().healthy
    # The scanning scheduler is the worker's. The web process's own (the map warm-up) is not
    # what /health's "scanner" has ever meant.
    beat = heartbeat()
    return bool(beat and beat["scheduler"]["healthy"])


def media_health() -> dict[str, Any]:
    if _local():
        from app.hardware.ffmpeg import media_health as local

        return local()
    beat = heartbeat()
    if beat is None:
        return {"status": "unknown", "reason": _NOT_REPORTING, "live_children": []}
    return dict(beat["media"]["health"])


def media_policy() -> dict[str, Any]:
    if _local():
        from app.ai.runtime import describe_media_policy

        return describe_media_policy()
    beat = heartbeat()
    return dict(beat["media"]["policy"]) if beat else {"reason": _NOT_REPORTING}


def runtime() -> dict[str, Any]:
    if _local():
        from app.ai.runtime import describe_runtime

        return describe_runtime()
    beat = heartbeat()
    return dict(beat.get("runtime") or {}) if beat else {}


async def hardware() -> dict[str, Any]:
    """The probed hardware. In the web role, never probed here: the worker owns the iGPU."""
    from app.hardware.detect import HardwareInfo, detect_hardware_async

    if _local():
        return (await detect_hardware_async()).as_dict()
    beat = heartbeat()
    if beat and beat.get("hardware"):
        return dict(beat["hardware"])
    pending = HardwareInfo(notes=["The analysis worker has not reported its hardware probe yet."])
    return pending.as_dict()


def worker_process() -> dict[str, Any] | None:
    """The worker process as the web process sees it: supervisor state and heartbeat age."""
    if _local():
        return None
    from app.core.supervisor import get_cpu_supervisor, get_supervisor

    supervisor = get_supervisor()
    beat = shared_state.read(HEARTBEAT)
    cpu_supervisor = get_cpu_supervisor()
    assist = cpu_heartbeat()
    return {
        "supervised": supervisor is not None,
        **(supervisor.describe() if supervisor is not None else {}),
        "heartbeat_pid": beat.get("pid") if beat else None,
        "heartbeat_at": beat.get("written_at") if beat else None,
        "reporting": heartbeat() is not None,
        "metrics": (heartbeat() or {}).get("metrics"),
        "cpu_assist": None
        if cpu_supervisor is None
        else {
            **cpu_supervisor.describe(),
            "reporting": assist is not None,
            "workers": assist["pool"]["worker_count"] if assist else 0,
            "metrics": assist.get("metrics") if assist else None,
        },
    }


# -- operations --------------------------------------------------------------------------


async def scan_now() -> dict[str, Any]:
    if _local():
        return scan_summary(await get_scheduler().scan_now())
    return await shared_state.call("scan_now", timeout_s=SCAN_TIMEOUT_S)


async def process_new() -> int:
    if _local():
        return await get_scheduler().process_new()
    return int(await shared_state.call("process_new", timeout_s=COMMAND_TIMEOUT_S))


async def reset_and_rebuild(session, stages: list[str] | None) -> dict[str, Any]:
    if _local():
        from app.workers.reset import reset_and_rebuild as rebuild

        return (await rebuild(session, stages=stages)).as_dict()
    return await shared_state.call(
        "reset_and_rebuild", {"stages": stages}, timeout_s=RESET_TIMEOUT_S
    )


async def restart_worker() -> bool:
    """Restart the worker process. False when analysis runs in this process."""
    if _local():
        return False
    from app.core.supervisor import get_supervisor

    supervisor = get_supervisor()
    if supervisor is not None:
        supervisor.restart()
        return True
    # A worker in a container of its own exits; its restart policy starts it again.
    return bool(await shared_state.call("restart", timeout_s=COMMAND_TIMEOUT_S))
