"""The analysis worker process: ``DASHCAM_ROLE=worker python -m app.workers.process``.

Normally started and supervised by the web process (``app.core.supervisor``); it can also run
as a container of its own sharing ``/data``. It runs the analysis slice of the application
(``app.workers.runtime``) and three small loops that stand in for the memory it no longer
shares with the web process:

* a **heartbeat** every two seconds -- what the pool and scheduler are doing, the media
  policy, the probed hardware and this process's own event-loop lag -- which the web
  process serves from ``/api/system/info``, ``/api/status`` and ``/health``;
* a **command server** for the operations that need this process's memory: a manual scan,
  queueing new footage, a full reset and a restart;
* a **settings follower**, so a change made in the UI reaches the pool and scheduler here.

It never migrates the database. The web process does that before it starts the worker; a
worker started on its own waits until the schema is current.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from typing import Any

from app.ai.models import describe_models
from app.ai.runtime import describe_media_policy, describe_runtime
from app.config import get_config
from app.core import roles, shared_state
from app.core.log_level import follow_log_level
from app.core.logging import configure_logging, get_logger, install_db_sink, shutdown_db_sink
from app.core.metrics import get_metrics, watch_event_loop
from app.core.settings_service import get_settings_service, init_settings_service
from app.core.settings_sync import SettingsSync
from app.db.session import (
    current_revision,
    dispose_engine,
    get_session_factory,
    init_db,
    session_scope,
)
from app.hardware.ffmpeg import media_health
from app.media import hevc_archive, hevc_thermal
from app.workers.runtime import analysis_runtime, hardware_snapshot
from app.workers.scheduler import get_scheduler
from app.workers.worker import get_worker_pool

log = get_logger(__name__)

#: The main worker's heartbeat name; the CPU assist worker's is ``roles.heartbeat_name("cpu")``.
HEARTBEAT = roles.heartbeat_name(roles.MAIN)
CPU_HEARTBEAT = roles.heartbeat_name(roles.CPU_ASSIST)
HEARTBEAT_INTERVAL_S = 2.0
#: The runtime and model descriptions query OpenVINO and the model directory; they change
#: rarely (a GPU disable, a model download), so they are refreshed less often.
SLOW_FIELDS_INTERVAL_S = 30.0
SCHEMA_WAIT_S = 5.0


def scan_summary(summary: Any) -> dict[str, Any]:
    """What ``POST /api/scan`` reports, from either process."""
    return {
        "scan_id": summary.scan_run_id,
        "seen": summary.seen,
        "new": summary.new,
        "changed": summary.changed,
        "unsettled": summary.unsettled,
        "invalid": summary.invalid,
        "damaged_hidden": summary.damaged_hidden,
        "damaged_deleted": summary.damaged_deleted,
        "damaged_delete_blocked": summary.damaged_delete_blocked,
        "damaged_restored": summary.damaged_restored,
        "missing": summary.missing,
        "queued": summary.queued,
        "errors": summary.errors,
        "error_message": summary.error_message,
    }


class Heartbeat:
    def __init__(self) -> None:
        self.started_at = time.time()
        self._slow: dict[str, Any] = {}
        self._slow_at = float("-inf")

    def payload(self) -> dict[str, Any]:
        now = time.monotonic()
        if now - self._slow_at >= SLOW_FIELDS_INTERVAL_S:
            self._slow = {"runtime": describe_runtime(), "models": describe_models()}
            self._slow_at = now
        pool = get_worker_pool()
        scheduler = get_scheduler()
        metrics = get_metrics().describe()
        return {
            "role": roles.WORKER,
            "profile": roles.worker_profile(),
            "started_at": self.started_at,
            "version": get_config().version,
            "source_revision": get_config().source_revision,
            "pool": {
                "healthy": pool.healthy,
                "worker_count": pool.worker_count,
                "active": pool.current_jobs(),
            },
            "scheduler": {
                "healthy": scheduler.healthy,
                "tasks": [] if roles.is_cpu_assist() else scheduler.describe(),
            },
            "media": {"health": media_health(), "policy": describe_media_policy()},
            "hardware": hardware_snapshot(),
            "hevc_thermal": hevc_thermal.snapshot(),
            "hevc_windows": hevc_thermal.history.windows(now),
            "hevc_waiting": hevc_archive.main_waiting(),
            **self._slow,
            "metrics": {
                "uptime_s": metrics["uptime_s"],
                "active_stages": metrics["active_stages"],
                "event_loop": metrics["event_loop"],
                "database": metrics["database"],
            },
        }

    async def run(self) -> None:
        while True:
            try:
                shared_state.publish(roles.heartbeat_name(), self.payload())
            except Exception as exc:
                log.warning("could not publish the worker heartbeat", error=str(exc))
            await asyncio.sleep(HEARTBEAT_INTERVAL_S)


def command_handlers(stop: asyncio.Event) -> dict[str, Any]:
    async def scan_now(_: dict[str, Any]) -> dict[str, Any]:
        return scan_summary(await get_scheduler().scan_now())

    async def process_new(_: dict[str, Any]) -> int:
        return await get_scheduler().process_new()

    async def reset_and_rebuild(args: dict[str, Any]) -> dict[str, Any]:
        from app.workers.reset import reset_and_rebuild as rebuild

        async with session_scope() as session:
            summary = await rebuild(session, stages=args.get("stages") or None)
        # The wipe is durable by now, so a CPU assist worker's runs would decline to write
        # their outcomes anyway; stopping them saves the work they would throw away.
        with contextlib.suppress(OSError):
            shared_state.notify("abort_active", target=CPU_HEARTBEAT)
        return summary.as_dict()

    async def abort_active(_: dict[str, Any]) -> int:
        return await get_worker_pool().abort_active()

    async def request_ingest_scan(args: dict[str, Any]) -> bool:
        paths = args.get("paths")
        return get_scheduler().request_ingest_scan(paths if isinstance(paths, list) else None)

    async def request_plate_check(args: dict[str, Any]) -> None:
        get_scheduler().request_plate_check(int(args["recording_id"]))

    async def restart(_: dict[str, Any]) -> bool:
        log.info("restart requested; the worker is stopping so its supervisor starts it again")
        # After this reply is filed, not before: the caller is waiting for it.
        asyncio.get_running_loop().call_later(0.5, stop.set)
        return True

    if roles.is_cpu_assist():
        # Only what concerns its own pool: the scanner, the queue and resets are the main
        # worker's.
        return {"restart": restart, "abort_active": abort_active}
    return {
        "scan_now": scan_now,
        "process_new": process_new,
        "reset_and_rebuild": reset_and_rebuild,
        "request_ingest_scan": request_ingest_scan,
        "request_plate_check": request_plate_check,
        "restart": restart,
    }


async def _wait_for_current_schema() -> None:
    from alembic.script import ScriptDirectory

    from app.db.session import alembic_config

    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    while True:
        try:
            revision = await asyncio.to_thread(current_revision)
        except Exception as exc:
            revision = None
            log.warning("could not read the database revision", error=str(exc))
        if revision == head:
            return
        log.info("waiting for the web process to migrate the database", at=revision, head=head)
        await asyncio.sleep(SCHEMA_WAIT_S)


def _stop_on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            loop.add_signal_handler(number, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows: no loop signal handlers
            signal.signal(number, lambda *_: loop.call_soon_threadsafe(stop.set))


async def run() -> None:
    config = get_config()
    if config.role != roles.WORKER:
        raise SystemExit("the analysis worker runs with DASHCAM_ROLE=worker")
    config.ensure_dirs()
    configure_logging(config.log_level)
    log.info(
        "starting the analysis worker",
        pid=os.getpid(),
        profile=config.worker_profile,
        version=config.version,
    )

    stop = asyncio.Event()
    _stop_on_signals(stop)

    await _wait_for_current_schema()
    await init_db(run_migrations=False, seed=False)
    await init_settings_service(get_session_factory())
    settings = get_settings_service()
    install_db_sink(get_session_factory(), min_level=await settings.log_level())
    unfollow_log_level = follow_log_level(settings)
    sync = SettingsSync(settings)

    server = shared_state.CommandServer(command_handlers(stop), target=roles.heartbeat_name())
    heartbeat = Heartbeat()
    try:
        async with analysis_runtime():
            loops = [
                asyncio.create_task(server.serve(), name="worker-commands"),
                asyncio.create_task(heartbeat.run(), name="worker-heartbeat"),
                asyncio.create_task(sync.run(), name="worker-settings"),
                asyncio.create_task(watch_event_loop(), name="event-loop-watch"),
            ]
            log.info("analysis worker ready", pid=os.getpid())
            try:
                await stop.wait()
            finally:
                for task in loops:
                    task.cancel()
                for task in loops:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
    finally:
        shared_state.withdraw(roles.heartbeat_name())
        sync.close()
        unfollow_log_level()
        log.info("analysis worker stopped", pid=os.getpid())
        await shutdown_db_sink()
        await dispose_engine()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
