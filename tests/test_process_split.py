"""Phase 2: the web API and the analysis worker as separate processes.

``DASHCAM_ROLE=web`` serves the API and supervises a ``worker`` child; what they used to
share in memory now goes through files in ``/data/run`` (``app.core.shared_state``). These
tests pin each thing that crossed the boundary -- the worker's state, its commands, the
queue's pause, footage-backup priority, settings changes, the ffmpeg launch slot -- and,
at the end, run a real worker process against a real database.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from app.config import get_config
from app.core import shared_state

BACKEND = Path(__file__).resolve().parents[1] / "backend"


@pytest.fixture
def as_role(monkeypatch):
    """Switch this process's role; restored when the test ends."""

    def switch(role: str) -> None:
        monkeypatch.setenv("DASHCAM_ROLE", role)
        get_config.cache_clear()

    yield switch
    monkeypatch.delenv("DASHCAM_ROLE", raising=False)
    get_config.cache_clear()


@pytest.fixture
async def command_server():
    """Serve commands in this process, standing in for the worker."""
    tasks: list[asyncio.Task] = []

    def serve(handlers) -> shared_state.CommandServer:
        server = shared_state.CommandServer(handlers)
        tasks.append(asyncio.create_task(server.serve()))
        return server

    yield serve
    for task in tasks:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _heartbeat(**overrides):
    payload = {
        "role": "worker",
        "started_at": time.time(),
        "pool": {
            "healthy": True,
            "worker_count": 4,
            "active": [{"job_id": 7, "recording_id": 11, "stage": "detection"}],
        },
        "scheduler": {
            "healthy": True,
            "tasks": [{"name": "scan", "runs": 3, "failures": 0, "last_error": None}],
        },
        "media": {
            "health": {"status": "healthy", "reason": None, "live_children": []},
            "policy": {"decode": "software", "decode_reason": "inference holds the iGPU"},
        },
        "hardware": None,
        "runtime": {"using": "OpenVINO", "device": "GPU"},
        "metrics": {"uptime_s": 12.0, "event_loop": {}, "database": {}},
    }
    payload.update(overrides)
    return payload


# -- shared state -------------------------------------------------------------------------


def test_a_snapshot_is_read_back_until_it_goes_stale(app_config):
    shared_state.publish("probe", {"value": 1})
    assert shared_state.read("probe", max_age_s=5)["value"] == 1
    assert shared_state.read("probe")["pid"] == os.getpid()

    stale = shared_state.read("probe")
    stale["written_at"] -= 60
    (shared_state.run_dir() / "probe.json").write_text(__import__("json").dumps(stale))
    assert shared_state.read("probe", max_age_s=5) is None
    assert shared_state.read("probe") is not None

    shared_state.withdraw("probe")
    assert shared_state.read("probe") is None


async def test_a_command_is_answered_and_its_errors_keep_their_type(app_config, command_server):
    class AlreadyScanning(Exception):
        pass

    async def echo(args):
        return {"got": args["x"]}

    async def busy(_args):
        raise AlreadyScanning("a scan is running")

    command_server({"echo": echo, "busy": busy})

    assert await shared_state.call("echo", {"x": 3}, timeout_s=5) == {"got": 3}
    with pytest.raises(shared_state.RemoteCommandError) as raised:
        await shared_state.call("busy", timeout_s=5)
    assert raised.value.error_type == "AlreadyScanning"
    with pytest.raises(shared_state.RemoteCommandError) as unknown:
        await shared_state.call("nonexistent", timeout_s=5)
    assert unknown.value.error_type == "LookupError"


async def test_a_command_nobody_answers_times_out_and_is_withdrawn(app_config):
    with pytest.raises(shared_state.RemoteUnavailableError):
        await shared_state.call("scan_now", timeout_s=0.3)
    # A worker coming back later must not run what its sender already reported as failed.
    assert list((shared_state.run_dir() / "commands").glob("*.json")) == []


async def test_a_stale_command_is_dropped_rather_than_run_late(app_config):
    ran: list[str] = []

    async def record(_args):
        ran.append("ran")

    shared_state.notify("record")
    path = next((shared_state.run_dir() / "commands").glob("*.json"))
    document = __import__("json").loads(path.read_text())
    document["created_at"] -= shared_state.COMMAND_MAX_AGE_S + 1
    path.write_text(__import__("json").dumps(document))

    server = shared_state.CommandServer({"record": record})
    task = asyncio.create_task(server.serve())
    await asyncio.sleep(0.4)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ran == []


# -- the web role's view of the worker ------------------------------------------------------


async def test_the_web_role_reports_the_workers_state_from_its_heartbeat(client, as_role):
    as_role("web")
    shared_state.publish("worker", _heartbeat())

    info = (await client.get("/api/system/info")).json()
    assert info["role"] == "web"
    assert info["workers"]["count"] == 4
    assert info["workers"]["active"][0]["job_id"] == 7
    assert any(task["name"] == "scan" for task in info["scheduler"])
    assert info["worker_process"]["reporting"] is True

    health = (await client.get("/health")).json()
    assert health["worker"] == "healthy"
    assert health["scanner"] == "healthy"


async def test_a_silent_worker_reads_as_unhealthy_not_as_its_last_report(client, as_role):
    as_role("web")
    beat = _heartbeat()
    shared_state.publish("worker", beat)
    document = shared_state.read("worker")
    document["written_at"] -= 60
    (shared_state.run_dir() / "worker.json").write_text(__import__("json").dumps(document))

    health = (await client.get("/health")).json()
    info = (await client.get("/api/system/info")).json()
    assert health["worker"] == "unhealthy"
    # Degraded, not a 503: Docker must not restart the container while the supervisor is
    # already restarting the worker.
    assert health["status"] == "degraded"
    assert info["workers"]["active"] == []


async def test_a_crashed_workers_last_heartbeat_does_not_vouch_for_its_replacement(
    client, as_role, monkeypatch
):
    as_role("web")
    shared_state.publish("worker", _heartbeat())

    class Restarted:
        running = True
        started_at = time.time() + 1  # the replacement started after that heartbeat

        def describe(self) -> dict:
            return {"running": True}

    monkeypatch.setattr("app.core.supervisor._supervisor", Restarted())
    health = (await client.get("/health")).json()
    assert health["worker"] == "unhealthy"
    assert (await client.get("/api/system/info")).json()["worker_process"]["reporting"] is False

    shared_state.publish("worker", _heartbeat())  # the replacement's first beat
    Restarted.started_at = time.time() - 1
    assert (await client.get("/health")).json()["worker"] == "healthy"


async def test_status_shows_the_workers_hardware_without_probing_it_here(
    client, as_role, monkeypatch
):
    as_role("web")

    async def must_not_probe():
        raise AssertionError("the web role probed the iGPU itself")

    monkeypatch.setattr("app.hardware.detect.detect_hardware_async", must_not_probe)
    shared_state.publish(
        "worker", _heartbeat(hardware={"gpu": {"name": "Iris Xe"}, "inference": {}, "notes": []})
    )
    body = (await client.get("/api/status")).json()
    assert body["hardware"]["gpu"]["name"] == "Iris Xe"
    assert body["hardware"]["inference"]["backend_name"] == "OpenVINO"
    assert body["hardware"]["policy"]["decode"] == "software"

    shared_state.withdraw("worker")
    pending = (await client.get("/api/status")).json()["hardware"]
    assert "has not reported" in " ".join(pending["notes"])


async def test_scan_and_process_go_to_the_worker(client, as_role, command_server):
    as_role("web")
    calls: list[str] = []

    async def scan_now(_args):
        calls.append("scan")
        return {"scan_id": 9, "seen": 3, "new": 1}

    async def process_new(_args):
        calls.append("process")
        return 5

    command_server({"scan_now": scan_now, "process_new": process_new})
    assert (await client.post("/api/scan")).json()["scan_id"] == 9
    assert (await client.post("/api/process")).json() == {"queued": 5}
    assert calls == ["scan", "process"]


async def test_a_scan_already_running_in_the_worker_is_still_a_409(client, as_role, command_server):
    as_role("web")
    from app.scanner.discovery import Scanner

    async def scan_now(_args):
        raise Scanner.AlreadyScanning()

    command_server({"scan_now": scan_now})
    assert (await client.post("/api/scan")).status_code == 409


async def test_a_full_reset_runs_in_the_worker_and_reports_like_before(
    client, as_role, command_server
):
    as_role("web")
    from app.workers.worker import ProcessingStillRunningError

    replies = [
        {"queued": 2, "recordings": 2, "stages": ["detect"], "aborted": 1, "cleared": {}},
        ProcessingStillRunningError("a run would not stop"),
    ]

    async def reset_and_rebuild(args):
        assert args == {"stages": ["detect"]}
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    command_server({"reset_and_rebuild": reset_and_rebuild})
    body = (await client.post("/api/reprocess", json={"stages": ["detect"]})).json()
    assert body["reset"] is True and body["queued"] == 2 and body["aborted"] == 1
    assert body["stages"]

    refused = await client.post("/api/reprocess", json={"stages": ["detect"]})
    assert refused.status_code == 409


async def test_a_gpu_retry_restarts_the_worker_instead_of_asking_for_a_container_restart(
    client, as_role, monkeypatch
):
    as_role("web")
    restarted: list[bool] = []

    class FakeSupervisor:
        def restart(self) -> None:
            restarted.append(True)

        def describe(self) -> dict:
            return {}

    monkeypatch.setattr("app.core.supervisor._supervisor", FakeSupervisor())
    body = (await client.post("/api/system/gpu/retry")).json()
    assert restarted == [True]
    assert body["restart_required"] is False


# -- state the two processes share --------------------------------------------------------


def test_a_pause_in_the_web_process_stops_the_workers_claims(app_config, as_role):
    from app.workers import queue

    as_role("web")
    queue.pause()
    as_role("worker")
    queue._pause_seen = (float("-inf"), False)
    assert queue.is_paused() is True

    as_role("web")
    queue.resume()
    as_role("worker")
    queue._pause_seen = (float("-inf"), True)
    assert queue.is_paused() is False


def test_a_reset_recorded_by_the_worker_reaches_the_web_processs_counts(app_config, as_role):
    from datetime import UTC, datetime

    from app.workers import queue

    as_role("worker")
    moment = datetime(2026, 12, 1, 3, 4, 5, tzinfo=UTC)
    queue.record_reset(moment)
    as_role("web")
    queue._reset_at = None
    queue._reset_marker_seen = None
    assert queue.reset_epoch() == moment


async def test_footage_backup_priority_reaches_the_worker(db_session, as_role):
    from app.core import backup_priority

    as_role("web")
    async with backup_priority.prioritize_footage_transfer():
        await asyncio.sleep(0.05)
        as_role("worker")
        backup_priority._beacon_seen = (float("-inf"), False)
        assert backup_priority.backup_priority_active() is True
        as_role("web")
    as_role("worker")
    backup_priority._beacon_seen = (float("-inf"), True)
    assert backup_priority.backup_priority_active() is False


async def test_a_settings_change_in_one_process_is_reloaded_by_the_other(db_session, as_role):
    from app.core.settings_service import get_settings_service
    from app.core.settings_sync import TOKEN, SettingsSync

    as_role("web")
    settings = get_settings_service()
    sync = SettingsSync(settings)
    try:
        # Our own change is announced, and is not news to us.
        await settings.set("scanner.interval_minutes", 7)
        announced = shared_state.read(TOKEN)
        assert announced["keys"] == ["scanner.interval_minutes"]
        assert await sync.check() is False

        # The other process changes the table and announces it.
        from sqlalchemy import update

        from app.db.models import AppSetting
        from app.db.session import session_scope

        async with session_scope() as session:
            await session.execute(
                update(AppSetting)
                .where(AppSetting.key == "scanner.interval_minutes")
                .values(value=9)
            )
        document = {**announced, "pid": os.getpid() + 1, "written_at": time.time()}
        (shared_state.run_dir() / f"{TOKEN}.json").write_text(__import__("json").dumps(document))

        assert await sync.check() is True
        assert settings.get_nowait("scanner.interval_minutes") == 9
        # Reloading does not echo the change back as if it were ours.
        assert shared_state.read(TOKEN)["pid"] == os.getpid() + 1
    finally:
        sync.close()


async def test_the_scheduler_splits_its_tasks_by_role(db_session, as_role):
    from app.workers.scheduler import Scheduler

    for role, expected in (
        ("web", {"map-snapshots"}),
        ("worker", None),
    ):
        as_role(role)
        scheduler = Scheduler()
        await scheduler.start()
        try:
            names = {task["name"] for task in scheduler.describe()}
        finally:
            await scheduler.stop()
        if expected is not None:
            assert names == expected
        else:
            assert "map-snapshots" not in names
            assert {"scan", "reclaim", "map-heat-cells"} <= names


def test_an_ingest_scan_request_from_the_web_process_is_filed_for_the_worker(app_config, as_role):
    from app.workers import scheduler

    as_role("web")
    assert scheduler.request_ingest_scan() is True
    filed = list((shared_state.run_dir() / "commands").glob("*.json"))
    assert len(filed) == 1 and "request_ingest_scan" in filed[0].read_text()


def test_the_web_process_never_decodes_on_the_igpu(app_config, as_role):
    from app.hardware.ffmpeg import software_decode_reason

    as_role("web")
    assert "analysis worker" in software_decode_reason()


async def test_media_launches_take_turns_across_processes(app_config, as_role):
    from app.core.process_lock import try_acquire
    from app.hardware import ffmpeg

    as_role("web")
    held = try_acquire(shared_state.run_dir() / "media-launch.lock")
    assert held is not None
    # Windows byte-range locks are per handle, so a second handle in this process stands
    # in for the other process on both platforms.
    entered = asyncio.Event()

    async def launch():
        async with ffmpeg._shared_launch_slot():
            entered.set()

    task = asyncio.create_task(launch())
    await asyncio.sleep(0.2)
    assert not entered.is_set()
    held.release()
    await asyncio.wait_for(entered.wait(), timeout=5)
    await task


# -- the supervisor -----------------------------------------------------------------------


async def test_the_supervisor_restarts_a_worker_that_dies(app_config):
    from app.core.supervisor import WorkerSupervisor

    supervisor = WorkerSupervisor(
        (sys.executable, "-c", "import time; time.sleep(60)"),
        min_backoff_s=0.05,
        max_backoff_s=0.1,
    )
    supervisor.start()
    try:
        await _until(lambda: supervisor.running)
        first = supervisor.pid
        supervisor._process.kill()
        await _until(lambda: supervisor.running and supervisor.pid != first)
        assert supervisor.unexpected_exits == 1

        # A requested restart is not counted as a crash and does not wait out a backoff.
        second = supervisor.pid
        supervisor.restart()
        await _until(lambda: supervisor.running and supervisor.pid != second)
        assert supervisor.unexpected_exits == 1
        assert supervisor.starts == 3
    finally:
        await supervisor.stop(timeout_s=5)
    assert not supervisor.running


async def _until(condition, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


# -- a real worker process ----------------------------------------------------------------


@pytest.mark.slow
async def test_a_real_worker_process_heartbeats_answers_and_restarts(db_session, as_role):
    """The worker as it really runs: its own interpreter, the migrated database, the files.

    Detection, plates and scanning are switched off so it loads no models and touches no
    footage; what is under test is the process and its protocol, not analysis.
    """
    from app.core.settings_service import get_settings_service
    from app.core.supervisor import WorkerSupervisor
    from app.workers import remote

    settings = get_settings_service()
    await settings.set_many(
        {"processing.detection_enabled": False, "plates.enabled": False, "scanner.enabled": False}
    )
    as_role("web")
    environment = {
        "PYTHONPATH": str(BACKEND),
        "DASHCAM_DATA_DIR": str(get_config().data_dir),
        "DASHCAM_FOOTAGE_DIR": str(get_config().footage_dir),
        "DASHCAM_LOG_LEVEL": "WARNING",
    }
    previous = {key: os.environ.get(key) for key in environment}
    os.environ.update(environment)
    supervisor = WorkerSupervisor(min_backoff_s=0.2)
    supervisor.start()
    try:
        await _until(lambda: remote.heartbeat() is not None, timeout_s=90)
        beat = remote.heartbeat()
        # Not compared with supervisor.pid: a Windows venv's python.exe is a launcher that
        # runs the interpreter as its own child. In the container they are one process.
        assert beat["pid"] != os.getpid()
        assert beat["pool"]["healthy"] is True
        assert "map-snapshots" not in {task["name"] for task in beat["scheduler"]["tasks"]}

        assert await shared_state.call("process_new", timeout_s=30) == 0

        first = beat["pid"]
        assert await shared_state.call("restart", timeout_s=30) is True
        await _until(
            lambda: (remote.heartbeat() or {}).get("pid") not in (None, first), timeout_s=90
        )
        # The worker stopped itself cleanly on request: restarted at once, not as a crash.
        assert supervisor.starts == 2
        assert supervisor.unexpected_exits == 0
        assert supervisor.last_exit_code == 0
    finally:
        await supervisor.stop(timeout_s=15)
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    # A worker that stopped cleanly withdraws its heartbeat rather than leaving a ghost.
    assert shared_state.read("worker") is None or not supervisor.running
