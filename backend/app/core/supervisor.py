"""Start the analysis worker as a child of the web process, and keep it running.

The point of the split is that the worker can fail without taking the UI with it -- the
iGPU's ``CL_OUT_OF_RESOURCES`` abort kills its process outright -- so the web process
restarts it, with a growing delay while it keeps dying straight away (a crash loop should
not spin a core) that resets once a run has lasted.

On shutdown the worker gets SIGTERM and a few seconds to hand its jobs back to the queue
before it is killed. tini only signals the web process, and Docker's own grace period is
ten seconds, so this has to happen here and promptly.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from collections.abc import Sequence

from app.core.logging import get_logger

log = get_logger(__name__)

DEFAULT_COMMAND = (sys.executable, "-m", "app.workers.process")


class WorkerSupervisor:
    def __init__(
        self,
        command: Sequence[str] = DEFAULT_COMMAND,
        *,
        min_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        stable_after_s: float = 60.0,
        profile: str = "main",
    ) -> None:
        self._command = tuple(command)
        self.profile = profile
        self._min_backoff = min_backoff_s
        self._max_backoff = max_backoff_s
        self._stable_after = stable_after_s
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._restart_requested = False
        self._wake = asyncio.Event()
        self.starts = 0
        self.unexpected_exits = 0
        self.started_at: float | None = None
        self.last_exit_code: int | None = None
        self.last_exit_at: float | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="worker-supervisor")

    async def _run(self) -> None:
        backoff = self._min_backoff
        while not self._stopping:
            environment = {
                **os.environ,
                "DASHCAM_ROLE": "worker",
                "DASHCAM_WORKER_PROFILE": self.profile,
            }
            began = time.monotonic()
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *self._command, env=environment
                )
            except OSError as exc:
                log.error("could not start the analysis worker", error=str(exc))
                await self._pause(backoff)
                backoff = min(backoff * 2, self._max_backoff)
                continue
            self.starts += 1
            self.started_at = time.time()
            log.info("started the analysis worker", pid=self._process.pid, profile=self.profile)

            code = await self._process.wait()
            self.last_exit_code = code
            self.last_exit_at = time.time()
            if self._stopping:
                break
            lasted = time.monotonic() - began
            # A clean exit is the worker stopping on request -- this supervisor's, or its own
            # `restart` command -- and is started again at once rather than as a crash.
            if self._restart_requested or code == 0:
                self._restart_requested = False
                backoff = self._min_backoff
                delay = 0.0
                log.info("restarting the analysis worker on request", code=code)
            else:
                self.unexpected_exits += 1
                if lasted >= self._stable_after:
                    backoff = self._min_backoff
                delay = backoff
                backoff = min(backoff * 2, self._max_backoff)
                log.warning(
                    "the analysis worker exited; starting it again",
                    code=code,
                    ran_s=round(lasted, 1),
                    restart_in_s=delay,
                )
            await self._pause(delay)

    async def _pause(self, seconds: float) -> None:
        self._wake.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)

    def _terminate(self) -> None:
        if self.running:
            with contextlib.suppress(ProcessLookupError):
                self._process.terminate()

    def restart(self) -> None:
        """Stop the worker so it starts again straight away, e.g. to re-arm the iGPU."""
        self._restart_requested = True
        self._terminate()
        self._wake.set()

    async def stop(self, timeout_s: float = 7.0) -> None:
        self._stopping = True
        self._wake.set()
        process = self._process
        if process is not None and process.returncode is None:
            self._terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=timeout_s)
            except TimeoutError:
                log.warning("the analysis worker did not stop in time; killing it")
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def describe(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "pid": self.pid,
            "running": self.running,
            "started_at": self.started_at,
            "starts": self.starts,
            "unexpected_exits": self.unexpected_exits,
            "last_exit_code": self.last_exit_code,
            "last_exit_at": self.last_exit_at,
        }


_supervisor: WorkerSupervisor | None = None
_cpu_supervisor: WorkerSupervisor | None = None


def get_supervisor() -> WorkerSupervisor | None:
    """The web process's supervisor, or None when the worker is not its child."""
    return _supervisor


def set_supervisor(supervisor: WorkerSupervisor | None) -> None:
    global _supervisor
    _supervisor = supervisor


def get_cpu_supervisor() -> WorkerSupervisor | None:
    """The CPU assist worker's supervisor while ``processing.cpu_assist_workers`` > 0."""
    return _cpu_supervisor


class CpuAssistController:
    """Run the CPU assist worker while ``processing.cpu_assist_workers`` is above zero.

    Started and stopped as the setting crosses zero. A change between two positive values
    needs nothing from here: the worker follows settings changes and resizes its own pool.
    """

    def __init__(self, command: Sequence[str] = DEFAULT_COMMAND, **supervisor_options) -> None:
        self._command = command
        self._options = supervisor_options
        self._lock = asyncio.Lock()
        self._pending: set[asyncio.Task[None]] = set()

    async def apply(self, workers: int) -> None:
        global _cpu_supervisor
        async with self._lock:
            if workers > 0 and _cpu_supervisor is None:
                _cpu_supervisor = WorkerSupervisor(self._command, profile="cpu", **self._options)
                _cpu_supervisor.start()
                log.info("started CPU assist", workers=workers)
            elif workers <= 0 and _cpu_supervisor is not None:
                supervisor, _cpu_supervisor = _cpu_supervisor, None
                await supervisor.stop()
                log.info("stopped CPU assist")

    def on_setting(self, change) -> None:
        workers = int(change.values.get("processing.cpu_assist_workers", 0) or 0)
        task = asyncio.get_running_loop().create_task(self.apply(workers))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def close(self) -> None:
        for task in list(self._pending):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await self.apply(0)
