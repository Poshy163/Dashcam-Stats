"""Which parts of the application this process runs.

Phase 2 of docs/platform-migration-plan-2026-11-30.md. One process used to do everything:
serve the UI, drive the head unit, run four analysis workers and ten scheduled jobs. On the
live server that cost the web API 76 event-loop stalls over 100 ms in eleven hours, and an
iGPU abort in a worker took the UI down with it.

``DASHCAM_ROLE`` splits that along the line with the least shared memory:

* ``all`` -- everything in one process, exactly as before. The default, and what the tests
  and a development run use.
* ``web`` -- the HTTP API, the SPA, the head-unit ingest and the map warm-up (its cache is
  this process's memory). Supervises a ``worker`` child unless ``DASHCAM_SPAWN_WORKER``
  is false.
* ``worker`` -- the analysis pool, the scheduler and everything that touches the models
  and the iGPU.

What the two still share goes through files beside the database (``app.core.shared_state``)
and, for everything else, the database itself.
"""

from __future__ import annotations

from app.config import get_config

ALL = "all"
WEB = "web"
WORKER = "worker"


def role() -> str:
    return get_config().role


def is_split() -> bool:
    """True when analysis and the web API live in different processes."""
    return role() != ALL


def runs_analysis() -> bool:
    """The worker pool, the scheduler's analysis tasks, models and the iGPU."""
    return role() in (ALL, WORKER)


def runs_web() -> bool:
    """The HTTP API, the head-unit ingest and the in-memory map cache."""
    return role() in (ALL, WEB)


MAIN = "main"
CPU_ASSIST = "cpu"


def worker_profile() -> str:
    """``main``, or ``cpu`` for the CPU assist worker. Always ``main`` outside a worker."""
    return get_config().worker_profile if role() == WORKER else MAIN


def is_cpu_assist() -> bool:
    """This process is the CPU assist worker: CPU inference, software decode, no scheduler."""
    return worker_profile() == CPU_ASSIST


def heartbeat_name(profile: str | None = None) -> str:
    """The shared-state name a worker of ``profile`` publishes and is commanded under."""
    return "worker" if (profile or worker_profile()) == MAIN else "worker-cpu"
