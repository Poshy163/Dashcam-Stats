"""The archive encoder must relinquish Intel media before analysis can use it."""

import asyncio
import sys
from contextlib import asynccontextmanager

import pytest

from app.core import roles
from app.hardware import ffmpeg


@pytest.fixture
def output(tmp_path, monkeypatch):
    monkeypatch.setattr(roles, "is_split", lambda: False)
    monkeypatch.setattr(ffmpeg, "MEDIA_LAUNCH_SETTLE_S", 0)
    with (tmp_path / "archive.partial").open("x+b") as stream:
        yield stream


async def test_real_child_writes_to_exclusive_descriptor(output):
    cmd = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'payload')"]
    await ffmpeg.run_archive_encoder(cmd, output, lambda: False, timeout=10)
    output.seek(0)
    assert output.read() == b"payload"
    assert not ffmpeg.intel_media_lock().live_children()


@pytest.mark.parametrize("script", ["raise SystemExit(4)", "import sys; sys.stderr.write('bad')"])
async def test_nonzero_exit_or_any_diagnostics_reject_the_candidate(output, script):
    with pytest.raises(RuntimeError, match=r"^ffmpeg_failed$"):
        await ffmpeg.run_archive_encoder([sys.executable, "-c", script], output, lambda: False)
    assert not ffmpeg.intel_media_lock().live_children()


async def test_idle_only_and_rechecks_cancellation_inside_launch_slot(output, monkeypatch):
    async def never_launch(*args, **kwargs):
        pytest.fail("the archive must yield before opening the device")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never_launch)
    gate = ffmpeg.intel_media_lock()
    async with gate:
        with pytest.raises(RuntimeError, match=r"^gpu_unavailable$"):
            await ffmpeg.run_archive_encoder(["ffmpeg"], output, lambda: False)
    with pytest.raises(RuntimeError, match=r"^cancelled$"):
        await ffmpeg.run_archive_encoder(["ffmpeg"], output, lambda: True)
    with monkeypatch.context() as patch:
        patch.setattr(ffmpeg.MediaGate, "gpu_safe", lambda self: False)
        with pytest.raises(RuntimeError, match=r"^gpu_unavailable$"):
            await ffmpeg.run_archive_encoder(["ffmpeg"], output, lambda: False)
    pending = asyncio.Event()

    @asynccontextmanager
    async def shared_launch():
        assert gate.locked()
        pending.set()
        yield

    monkeypatch.setattr(ffmpeg, "_shared_launch_slot", shared_launch)
    with pytest.raises(RuntimeError, match=r"^cancelled$"):
        await ffmpeg.run_archive_encoder(["ffmpeg"], output, pending.is_set)
    assert not gate.locked()


class StuckChild:
    """Simulate a kernel write that does not return immediately on SIGKILL."""

    pid = 420
    returncode = None

    def __init__(self):
        self.killed_under_gate = False
        self.released = asyncio.Event()

    def kill(self):
        self.killed_under_gate = ffmpeg.intel_media_lock().locked()

    async def wait(self):
        await self.released.wait()
        self.returncode = -9
        return self.returncode


@pytest.mark.parametrize("reason", ["cancelled", "ffmpeg_timeout", "task", "startup"])
async def test_preemption_tracks_child_until_real_exit(output, monkeypatch, reason):
    gate = ffmpeg.intel_media_lock()
    child = StuckChild()
    started = asyncio.Event()
    cancel = asyncio.Event()

    async def spawn(*args, **kwargs):
        assert gate.locked()
        assert kwargs["stdout"] is output
        started.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(ffmpeg, "PROCESS_EXIT_GRACE_S", 0.01)
    if reason == "startup":
        monkeypatch.setattr(ffmpeg, "MEDIA_LAUNCH_SETTLE_S", 10)
    timeout = 0.05 if reason == "ffmpeg_timeout" else 10
    task = asyncio.create_task(
        ffmpeg.run_archive_encoder(["ffmpeg"], output, cancel.is_set, timeout)
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        if reason != "startup":
            async with asyncio.timeout(2):
                while not gate.live_children():
                    await asyncio.sleep(0)
            assert gate.live_children() == [{"pid": 420, "what": "HEVC archive", "gated": True}]
        if reason in {"task", "startup"}:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            if reason == "cancelled":
                cancel.set()
            with pytest.raises(RuntimeError, match=rf"^{reason}$"):
                await asyncio.wait_for(task, 2)
        assert child.killed_under_gate
        assert not gate.locked()
        assert [c["pid"] for c in gate.live_children() if c["gated"]] == [child.pid]
        with pytest.raises(RuntimeError, match=r"^gpu_unavailable$"):
            await ffmpeg.run_archive_encoder(["ffmpeg"], output, lambda: False)
    finally:
        child.released.set()
    async with gate:
        assert not gate.live_children()
