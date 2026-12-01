"""The CPU assist worker: a second analysis process inferring on the CPU beside the iGPU.

Detection waits on the iGPU's single inference lane (app.ai.openvino_session), and inside
one process OpenVINO's CPU and GPU calls exclude each other, so the only way to use the
idle CPU is another process with its own runtime. These tests pin what makes two worker
processes safe to run together: each reclaims only its own jobs, commands reach the worker
they are meant for, the CPU worker never touches the iGPU, and the status pages count both.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from app.config import get_config
from app.core import roles, shared_state
from app.db.models import JobState, ProcessingJob, Recording, RecordingState
from app.db.session import session_scope

BACKEND = Path(__file__).resolve().parents[1] / "backend"


@pytest.fixture
def as_worker(monkeypatch):
    def switch(role: str, profile: str = "main") -> None:
        monkeypatch.setenv("DASHCAM_ROLE", role)
        monkeypatch.setenv("DASHCAM_WORKER_PROFILE", profile)
        get_config.cache_clear()

    yield switch
    monkeypatch.delenv("DASHCAM_ROLE", raising=False)
    monkeypatch.delenv("DASHCAM_WORKER_PROFILE", raising=False)
    get_config.cache_clear()


async def _running_jobs(*worker_ids: str | None) -> list[int]:
    ids = []
    async with session_scope() as session:
        for index, worker_id in enumerate(worker_ids):
            recording = Recording(
                rel_path=f"r{index}.ts",
                filename=f"r{index}.ts",
                size_bytes=1,
                state=RecordingState.PROCESSING,
            )
            session.add(recording)
            await session.flush()
            job = ProcessingJob(
                recording_id=recording.id,
                state=JobState.RUNNING,
                worker_id=worker_id,
                started_at=datetime.now(UTC),
                heartbeat_at=datetime.now(UTC),
            )
            session.add(job)
            await session.flush()
            ids.append(job.id)
    return ids


async def _states(ids: list[int]) -> list[JobState]:
    async with session_scope() as session:
        rows = (
            await session.execute(select(ProcessingJob).where(ProcessingJob.id.in_(ids)))
        ).scalars()
        by_id = {job.id: job.state for job in rows}
    return [by_id[i] for i in ids]


async def test_each_pool_reclaims_only_its_own_interrupted_jobs(db_session):
    from app.workers import queue

    main, legacy, cpu = await _running_jobs("main:aaaa-1-0", "bbbb-2-0", "cpu:cccc-3-0")

    # The CPU worker restarting must not hand the main worker's live jobs to anyone else.
    async with session_scope() as session:
        assert await queue.reclaim_interrupted(session, roles.CPU_ASSIST) == 1
    assert await _states([main, legacy, cpu]) == [
        JobState.RUNNING,
        JobState.RUNNING,
        JobState.QUEUED,
    ]

    # Ids from before the prefix belong to the main pool, the only one there was.
    async with session_scope() as session:
        assert await queue.reclaim_interrupted(session) == 2
    assert await _states([main, legacy, cpu]) == [JobState.QUEUED] * 3


async def test_a_pool_tags_its_jobs_with_its_profile(app_config, as_worker):
    from app.workers.worker import WorkerPool

    as_worker("worker", "cpu")
    pool = WorkerPool()
    # The id is built per worker task; the prefix is what reclaim matches on.
    assert roles.worker_profile() == "cpu"
    assert f"{roles.worker_profile()}:{pool._pool_id}".startswith("cpu:")


def test_the_cpu_worker_never_selects_the_igpu(app_config, as_worker, monkeypatch):
    from app.ai import openvino_session

    monkeypatch.setattr(openvino_session, "available_devices", lambda: ["CPU", "GPU"])
    monkeypatch.setattr(openvino_session, "_device_cache", None)

    class Settings:
        def get_nowait(self, key):
            return {"processing.inference_device": "GPU"}[key]

    monkeypatch.setattr("app.core.settings_service.get_settings_service", lambda: Settings())
    as_worker("worker", "main")
    assert openvino_session.selected_device() == "GPU"
    monkeypatch.setattr(openvino_session, "_device_cache", None)
    as_worker("worker", "cpu")
    assert openvino_session.selected_device() == "CPU"


def test_the_cpu_worker_decodes_in_software(app_config, as_worker):
    from app.hardware.ffmpeg import software_decode_reason

    as_worker("worker", "cpu")
    assert "CPU assist" in software_decode_reason()


def test_the_cpu_worker_answers_only_for_its_own_pool(app_config, as_worker):
    from app.workers.process import command_handlers

    as_worker("worker", "cpu")
    assert set(command_handlers(asyncio.Event())) == {"restart", "abort_active"}
    as_worker("worker", "main")
    assert {"scan_now", "reset_and_rebuild", "restart"} <= set(command_handlers(asyncio.Event()))


async def test_commands_reach_only_the_worker_they_are_addressed_to(app_config):
    seen: list[str] = []

    async def note(name):
        async def handler(_args):
            seen.append(name)
            return name

        return handler

    main = shared_state.CommandServer({"restart": await note("main")})
    cpu = shared_state.CommandServer({"restart": await note("cpu")}, target="worker-cpu")
    tasks = [asyncio.create_task(main.serve()), asyncio.create_task(cpu.serve())]
    try:
        assert await shared_state.call("restart", target="worker-cpu", timeout_s=5) == "cpu"
        assert await shared_state.call("restart", timeout_s=5) == "main"
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with pytest.raises(asyncio.CancelledError):
                await task
    assert seen == ["cpu", "main"]


async def test_status_counts_both_pools_but_health_answers_for_the_main_one(
    client, as_worker, monkeypatch
):
    as_worker("web")

    def beat(count, jobs, profile):
        return {
            "profile": profile,
            "pool": {"healthy": True, "worker_count": count, "active": jobs},
            "scheduler": {"healthy": True, "tasks": [] if profile == "cpu" else [{"name": "scan"}]},
            "media": {"health": {"status": "healthy"}, "policy": {}},
            "metrics": {},
        }

    class Running:
        running = True
        started_at = time.time() - 60
        profile = "cpu"

        def describe(self):
            return {"profile": "cpu", "running": True}

    shared_state.publish("worker", beat(4, [{"job_id": 1}], "main"))
    shared_state.publish("worker-cpu", beat(2, [{"job_id": 2}], "cpu"))
    monkeypatch.setattr("app.core.supervisor._cpu_supervisor", Running())

    info = (await client.get("/api/system/info")).json()
    assert info["workers"]["count"] == 6
    assert [job["job_id"] for job in info["workers"]["active"]] == [1, 2]
    assert info["workers"]["active"][1]["worker"] == "cpu"
    assert info["worker_process"]["cpu_assist"]["reporting"] is True

    # A CPU worker that stops reporting does not make the app unhealthy: it is optional.
    shared_state.withdraw("worker-cpu")
    assert (await client.get("/health")).json()["worker"] == "healthy"


async def test_the_setting_starts_and_stops_the_cpu_worker(app_config):
    from app.core import supervisor as module

    controller = module.CpuAssistController(
        (sys.executable, "-c", "import time; time.sleep(60)"), min_backoff_s=0.05
    )
    try:
        await controller.apply(2)
        child = module.get_cpu_supervisor()
        assert child is not None and child.profile == "cpu"
        await _until(lambda: child.running)
        await controller.apply(3)  # a resize is the worker's own business
        assert module.get_cpu_supervisor() is child
        await controller.apply(0)
        assert module.get_cpu_supervisor() is None
        assert not child.running
    finally:
        await controller.close()


async def _until(condition, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.05)


@pytest.mark.slow
async def test_a_real_cpu_worker_reports_under_its_own_name_without_a_scheduler(
    db_session, as_worker
):
    from app.core.settings_service import get_settings_service
    from app.core.supervisor import WorkerSupervisor

    await get_settings_service().set_many(
        {
            "processing.detection_enabled": False,
            "plates.enabled": False,
            "scanner.enabled": False,
            "processing.cpu_assist_workers": 1,
        }
    )
    as_worker("web")
    environment = {
        "PYTHONPATH": str(BACKEND),
        "DASHCAM_DATA_DIR": str(get_config().data_dir),
        "DASHCAM_FOOTAGE_DIR": str(get_config().footage_dir),
        "DASHCAM_LOG_LEVEL": "WARNING",
    }
    if get_config().database_url:
        environment["DASHCAM_DATABASE_URL"] = get_config().database_url
    previous = {key: os.environ.get(key) for key in environment}
    os.environ.update(environment)
    child = WorkerSupervisor(profile="cpu", min_backoff_s=0.2)
    child.start()
    try:
        await _until(lambda: shared_state.read("worker-cpu", max_age_s=15) is not None, 90)
        beat = shared_state.read("worker-cpu")
        assert beat["profile"] == "cpu"
        assert beat["scheduler"]["tasks"] == []
        assert beat["pool"]["worker_count"] == 1
        assert beat["hardware"] is None  # it never probes the iGPU
        assert shared_state.read("worker") is None
    finally:
        await child.stop(timeout_s=15)
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# -- model downloads shared by the processes ------------------------------------------------


async def test_model_downloads_take_turns_across_processes(tmp_path):
    from app.ai import models
    from app.core.process_lock import try_acquire

    held = try_acquire(tmp_path / ".download.lock")
    assert held is not None
    entered = asyncio.Event()

    async def download():
        async with models._download_slot(tmp_path):
            entered.set()

    task = asyncio.create_task(download())
    await asyncio.sleep(0.8)
    assert not entered.is_set()  # the "other process" is still downloading
    held.release()
    await asyncio.wait_for(entered.wait(), timeout=5)
    await task


async def test_a_short_model_download_is_discarded(tmp_path, monkeypatch):
    import httpx

    from app.ai import models

    def handler(request):
        # Claims more bytes than it sends, as a dropped connection would.
        return httpx.Response(200, headers={"content-length": "100"}, content=b"x" * 40)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs),
    )
    target = tmp_path / "model.onnx"
    assert await models._download("https://example.invalid/model.onnx", target, None) is False
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []  # its own partial file is gone too
