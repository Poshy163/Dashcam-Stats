"""What the web and worker processes share besides the database: small files in /data/run.

Files rather than tables, on purpose. The worker's heartbeat is rewritten every two seconds,
which as a SQLite row would be another writer queueing on the one write lock this split is
meant to relieve. And the codebase already keeps cross-restart operator state this way: the
queue's pause and reset markers and the iGPU failure marker live beside the database.
``/data`` is one volume, so the same files work for a child process and for a worker in a
container of its own.

Two things live here:

* **Snapshots** -- a JSON document one process publishes and others read, each stamped with
  the wall-clock time it was written, so a reader can tell a live heartbeat from a dead one.
* **Commands** -- a request one process files for another, and the reply. The web process
  uses these for the operations that need the worker's own memory: a manual scan, queueing
  new footage, a full reset (which stops the runs in flight) and restarting the worker.

Every write is atomic: a temporary file in the same directory, then ``os.replace``. A
reader therefore sees the previous document or the next one, never half of either.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.config import get_config
from app.core.logging import get_logger

log = get_logger(__name__)

#: How often the worker looks for new commands, and how often a caller looks for a reply.
COMMAND_POLL_S = 0.25
REPLY_POLL_S = 0.1
#: A command nobody picked up within this long was filed for a worker that is not coming
#: back (a crash before the pickup); acting on it minutes later would surprise its sender.
COMMAND_MAX_AGE_S = 120.0
#: Replies nobody collected (the caller timed out) are swept after this long.
REPLY_MAX_AGE_S = 600.0


class RemoteCommandError(Exception):
    """The other process ran the command and it raised. ``error_type`` names the class."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


class RemoteUnavailableError(Exception):
    """No reply in time: the other process is down, restarting or wedged."""


def run_dir() -> Path:
    path = get_config().data_dir / "run"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _atomic_write(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ------------------------------------------------------------------------------------
# Snapshots
# ------------------------------------------------------------------------------------


def publish(name: str, payload: dict[str, Any]) -> None:
    """Replace snapshot ``name`` with ``payload``, stamped with the time and this pid."""
    document = {**payload, "written_at": time.time(), "pid": os.getpid()}
    _atomic_write(run_dir() / f"{name}.json", json.dumps(document, default=str))


def read(name: str, *, max_age_s: float | None = None) -> dict[str, Any] | None:
    """Snapshot ``name``, or None when it is missing, unreadable or older than ``max_age_s``."""
    data = _read(run_dir() / f"{name}.json")
    if data is None:
        return None
    if max_age_s is not None:
        written = data.get("written_at")
        if not isinstance(written, (int, float)) or time.time() - written > max_age_s:
            return None
    return data


def withdraw(name: str) -> None:
    with contextlib.suppress(OSError):
        (run_dir() / f"{name}.json").unlink(missing_ok=True)


# ------------------------------------------------------------------------------------
# Commands
# ------------------------------------------------------------------------------------


#: The process commands go to unless a caller names another: the main analysis worker.
DEFAULT_TARGET = "worker"


def _commands(target: str = DEFAULT_TARGET) -> Path:
    # The main worker keeps the original directory; any other worker (the CPU assist
    # worker) has its own, so a scan or reset can never be picked up by the wrong one.
    path = run_dir() / ("commands" if target == DEFAULT_TARGET else f"commands-{target}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _replies() -> Path:
    path = run_dir() / "replies"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _file_command(
    name: str, args: dict[str, Any] | None, *, reply: bool, target: str = DEFAULT_TARGET
) -> str:
    command_id = uuid.uuid4().hex
    created = time.time()
    document = {
        "id": command_id,
        "name": name,
        "args": args or {},
        "reply": reply,
        "created_at": created,
        "sender": os.getpid(),
    }
    # The time prefix keeps a directory listing in filing order.
    _atomic_write(_commands(target) / f"{created:017.6f}-{command_id}.json", json.dumps(document))
    return command_id


def notify(name: str, args: dict[str, Any] | None = None, *, target: str = DEFAULT_TARGET) -> None:
    """File a command that wants no reply."""
    _file_command(name, args, reply=False, target=target)


async def call(
    name: str,
    args: dict[str, Any] | None = None,
    *,
    timeout_s: float = 30.0,
    target: str = DEFAULT_TARGET,
) -> Any:
    """File a command and wait for the reply.

    Raises :class:`RemoteCommandError` when the command ran and raised, and
    :class:`RemoteUnavailableError` when no reply arrived within ``timeout_s``. A command
    that times out may still run later, if its handler was merely slow; the ones filed here
    are all safe to run late or twice.
    """
    command_id = _file_command(name, args, reply=True, target=target)
    reply_path = _replies() / f"{command_id}.json"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        reply = _read(reply_path)
        if reply is not None:
            with contextlib.suppress(OSError):
                reply_path.unlink(missing_ok=True)
            if reply.get("ok"):
                return reply.get("value")
            raise RemoteCommandError(
                str(reply.get("error_type") or "Exception"), str(reply.get("message") or "")
            )
        await asyncio.sleep(REPLY_POLL_S)
    # Withdraw it if it was never picked up, so a worker coming back much later does not run
    # an operation its sender has already reported as failed.
    for path in _commands(target).glob(f"*-{command_id}.json"):
        with contextlib.suppress(OSError):
            path.unlink()
    raise RemoteUnavailableError(f"no reply to {name!r} within {timeout_s:.0f} s")


Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class CommandServer:
    """Runs commands filed for this process, each in its own task, and files the replies."""

    def __init__(self, handlers: dict[str, Handler], *, target: str = DEFAULT_TARGET) -> None:
        self._handlers = handlers
        self._target = target
        self._running: set[asyncio.Task[None]] = set()
        self.handled = 0

    def sweep(self) -> None:
        """Drop stale commands and uncollected replies, e.g. at startup."""
        now = time.time()
        for path in _commands(self._target).glob("*.json"):
            data = _read(path)
            if data is None or now - float(data.get("created_at", 0)) > COMMAND_MAX_AGE_S:
                with contextlib.suppress(OSError):
                    path.unlink()
        for path in _replies().glob("*.json"):
            with contextlib.suppress(OSError):
                if now - path.stat().st_mtime > REPLY_MAX_AGE_S:
                    path.unlink()

    async def serve(self) -> None:
        self.sweep()
        try:
            while True:
                for path in sorted(_commands(self._target).glob("*.json")):
                    data = _read(path)
                    with contextlib.suppress(OSError):
                        path.unlink()
                    if data is None:
                        continue
                    if time.time() - float(data.get("created_at", 0)) > COMMAND_MAX_AGE_S:
                        log.warning("dropped a stale command", command=data.get("name"))
                        continue
                    task = asyncio.create_task(self._handle(data))
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)
                await asyncio.sleep(COMMAND_POLL_S)
        finally:
            for task in list(self._running):
                task.cancel()

    async def _handle(self, command: dict[str, Any]) -> None:
        name = str(command.get("name"))
        handler = self._handlers.get(name)
        reply: dict[str, Any]
        try:
            if handler is None:
                raise LookupError(f"unknown command {name!r}")
            value = await handler(dict(command.get("args") or {}))
            reply = {"ok": True, "value": value}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not isinstance(exc, LookupError):
                log.warning("command failed", command=name, error=str(exc))
            reply = {"ok": False, "error_type": type(exc).__name__, "message": str(exc)}
        self.handled += 1
        if command.get("reply"):
            with contextlib.suppress(OSError):
                _atomic_write(_replies() / f"{command['id']}.json", json.dumps(reply, default=str))
