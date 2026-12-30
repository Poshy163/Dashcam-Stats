"""Start and stop everything that analyses footage: the worker pool, the scheduler, the models.

This is the slice of the application's startup that belongs to analysis. With
``DASHCAM_ROLE=all`` the web process enters it as part of its lifespan, exactly as before
the split; with ``worker`` it is most of what the worker process does (``app.workers.process``).
Its internal order is the one the single-process startup always had, and the comments there
explain each constraint.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from app.ai.openvino_session import restore_gpu_failure_state
from app.core import roles
from app.core.logging import get_logger
from app.hardware.detect import detect_hardware_async
from app.media import hevc_archive
from app.pipeline.stages import warm_models
from app.workers import queue
from app.workers.scheduler import get_scheduler
from app.workers.worker import get_worker_pool

log = get_logger(__name__)

_hardware: asyncio.Task | None = None


def hardware_snapshot() -> dict | None:
    """The probed hardware, once the background probe has finished; None until then."""
    task = _hardware
    if task is None or not task.done() or task.cancelled() or task.exception() is not None:
        return None
    return task.result().as_dict()


@contextlib.asynccontextmanager
async def analysis_runtime() -> AsyncIterator[None]:
    global _hardware
    # Warmed in the background, not awaited.
    #
    # `detect_hardware()` encodes and decodes a test clip through each render node with
    # blocking `subprocess.run`, bounded only by a 20-second timeout per probe, and memoises
    # the answer for the life of the process. Nothing warmed it, so the first caller paid --
    # normally `worker._run_job_inner`, which asks for it synchronously on the loop, freezing
    # /health, the SPA and every other job for the duration; and that moment is also when
    # `warm_models()` is compiling an OpenVINO graph in a thread, putting a VAAPI child on
    # the iGPU beside it.
    #
    # Awaiting it here would trade that for something worse. Uvicorn does not serve until
    # lifespan startup returns, and the pathological case for those probes is *hanging* --
    # up to four bounded subprocesses per render node, which on a two-node host is minutes
    # before /health answers at all, against a HEALTHCHECK whose start period is 45 seconds.
    # A container that cannot start because its GPU probe is slow is a worse failure than
    # the one this fixes.
    # The CPU assist worker never probes: the probe encodes and decodes through the iGPU,
    # which belongs to the main worker's inference.
    cpu_assist = roles.is_cpu_assist()
    _hardware = (
        None if cpu_assist else asyncio.create_task(detect_hardware_async(), name="detect-hardware")
    )

    pool = get_worker_pool()
    scheduler = get_scheduler()
    # An explicit pause is an operator decision. Restore it before any worker can claim.
    queue.restore_pause_state()
    # The Queue page's counters are scoped to the last reset's epoch.
    queue.restore_reset_epoch()
    # Before anything can compile a model on the iGPU: an abort that killed the previous
    # process must not be walked into again.
    restore_gpu_failure_state()
    await pool.start()
    # One scheduler: the main worker's. The CPU assist worker only takes jobs.
    if not cpu_assist:
        await scheduler.start()
    # Not awaited: compiling the models takes about a minute on the iGPU. The first job
    # waits on the same shared cache this fills.
    warm = asyncio.create_task(warm_models(), name="warm-models")
    try:
        async with (
            contextlib.nullcontext() if cpu_assist else hevc_archive.lifespan(_hardware, warm)
        ):
            yield
    finally:
        for task in (_hardware, warm):
            if task is None:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if not cpu_assist:
            await scheduler.stop()
        await pool.stop()
