"""The archive encoder must relinquish Intel media before analysis can use it."""

import asyncio
import sys
import time
from contextlib import asynccontextmanager
from itertools import pairwise

import pytest

from app.core import roles
from app.hardware import ffmpeg
from app.media import hevc_codec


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
    with pytest.raises(ffmpeg.ArchiveEncoderFailure, match=r"^ffmpeg_failed$") as exc:
        await ffmpeg.run_archive_encoder([sys.executable, "-c", script], output, lambda: False)
    assert not exc.value.driver_fault
    assert not ffmpeg.intel_media_lock().live_children()


@pytest.mark.parametrize(
    "message,driver",
    [
        (b"Input/output error", False),
        (b"Resource temporarily unavailable", False),
        (b"Error while opening encoder: cannot allocate memory", False),
        (b"Error while decoding stream #0:0", False),
        (b"[hevc_vaapi] No usable encoding profile found.", True),
        (b"Failed to initialise VAAPI connection", True),
    ],
)
def test_only_known_encoder_diagnostics_can_disable_hardware(message, driver):
    error = ffmpeg.ArchiveEncoderFailure(message + b" /private/clip.ts")
    assert error.driver_fault is driver
    assert "private" not in repr(error) + repr(vars(error))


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
    async def shared_launch(cancel=None):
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


async def test_pair_owns_one_slot_and_reaps_siblings_before_probe(output, monkeypatch):
    gate = ffmpeg.intel_media_lock()
    children = []

    class Child(StuckChild):
        def kill(self):
            super().kill()
            self.released.set()

    async def spawn(*args, **kwargs):
        assert gate.locked()
        child = Child()
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    async with ffmpeg.archive_pair_slot() as run:
        assert not gate.locked()
        tasks = [asyncio.create_task(run(["ffmpeg"], output, lambda: False)) for _ in range(2)]
        async with asyncio.timeout(2):
            while len(gate.live_children()) < 2:
                await asyncio.sleep(0)
        assert len(children) == 2
        with pytest.raises(RuntimeError, match="gpu_unavailable"):
            await run(["ffmpeg"], output, lambda: False)
        with pytest.raises(RuntimeError, match="gpu_unavailable"):
            async with ffmpeg.archive_pair_slot():
                pytest.fail("a second owner acquired the same gate")
        assert len(children) == 2
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert gate.locked() and len(gate.live_children()) == 1
    await asyncio.gather(*tasks, return_exceptions=True)
    assert all(child.killed_under_gate and child.returncode == -9 for child in children)
    assert not gate.live_children() and not gate.locked()
    with pytest.raises(RuntimeError, match="gpu_unavailable"):
        await run(["ffmpeg"], output, lambda: False)

    async def probe(*args, **kwargs):
        assert gate.locked() and kwargs["gated"]
        return 0, b"result", b""

    monkeypatch.setattr(ffmpeg, "_run_process", probe)
    assert await asyncio.wait_for(ffmpeg._run(["ffprobe"], 1), 2) == (0, b"result", b"")


async def test_pair_borrows_and_returns_the_gate_only_during_encodes(output):
    gate = ffmpeg.intel_media_lock()
    cmd = [sys.executable, "-c", "pass"]
    async with ffmpeg.archive_pair_slot() as run:
        for _ in range(2):
            assert not gate.locked()
            async with gate:
                with pytest.raises(RuntimeError, match="gpu_unavailable"):
                    await asyncio.wait_for(run(cmd, output, lambda: False), 1)
            await run(cmd, output, lambda: False)
            assert not gate.locked() and not gate.live_children()


@pytest.mark.parametrize("split", [False, True])
async def test_sync_and_pair_launches_are_staggered(output, monkeypatch, tmp_path, split):
    from app.core import shared_state

    monkeypatch.setattr(roles, "is_split", lambda: split)
    monkeypatch.setattr(shared_state, "run_dir", lambda: tmp_path)
    monkeypatch.setattr(ffmpeg, "MEDIA_LAUNCH_SETTLE_S", 0.05)
    starts = []

    class Process:
        returncode = 0

        def __init__(self, *args, **kwargs):
            starts.append(time.monotonic())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return self.returncode

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(hevc_codec.subprocess, "Popen", Process)
    async with ffmpeg.archive_pair_slot() as run:
        await asyncio.wait_for(
            asyncio.gather(
                run(["ffmpeg"], output, lambda: False),
                asyncio.to_thread(hevc_codec._run, ["ffprobe"], 1, None),
                run(["ffmpeg"], output, lambda: False),
                asyncio.to_thread(hevc_codec._run, ["ffmpeg"], 1, None),
            ),
            5,
        )
    assert len(starts) == 4
    assert all(b - a >= 0.045 for a, b in pairwise(starts))


async def test_waiting_launches_preempt_without_starting_a_child(output, monkeypatch):
    cancel = asyncio.Event()

    async def never(*args, **kwargs):
        pytest.fail("cancelled archive work started a child")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    async with ffmpeg._shared_launch_slot():
        gpu = asyncio.create_task(ffmpeg.run_archive_encoder(["ffmpeg"], output, cancel.is_set))
        cpu = asyncio.create_task(asyncio.to_thread(hevc_codec._run, ["ffprobe"], 1, cancel.is_set))
        await asyncio.sleep(0.08)
        assert not gpu.done() and not cpu.done()
        cancel.set()
        for pending in (gpu, cpu):
            with pytest.raises(RuntimeError, match=r"^cancelled$"):
                await asyncio.wait_for(pending, 1)
        assert not ffmpeg.intel_media_lock().locked()

    cancel.clear()
    async with ffmpeg._media_launch_lock():
        gpu = asyncio.create_task(ffmpeg.run_archive_encoder(["ffmpeg"], output, cancel.is_set))
        await asyncio.sleep(0.08)
        assert not gpu.done()
        cancel.set()
        with pytest.raises(RuntimeError, match=r"^cancelled$"):
            await asyncio.wait_for(gpu, 1)
        assert not ffmpeg.intel_media_lock().locked()
