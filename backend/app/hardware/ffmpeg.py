"""All FFmpeg interaction.

Two things here exist specifically because of what the real footage turned out to be:

* **Frame rate is recovered, not read.** The corpus reports ``r_frame_rate`` values like
  ``90000/1`` and ``299/12`` on short or damaged segments, because ffprobe is estimating
  from PTS deltas. Anything implausible is rejected and the rate is counted instead.
* **PTS wraparound is clamped.** MPEG-TS timestamps are 33 bits at 90 kHz, so they wrap
  every ~95443 s. Two files in the corpus report ~95377 s durations for 9 MB of data.
  Taking that at face value would corrupt every downstream duration and seek.

``iter_frames`` applies crop and scale *inside* the filter graph. That matters: the
telemetry pass needs a 1920x50 strip at 1 fps, and pulling full 1080p frames across the
pipe to crop them in Python would be roughly forty times the data for no benefit.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import shutil
import tempfile
import threading
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import numpy as np

from app.core.logging import get_logger
from app.core.resources import native_thread_budget
from app.hardware.detect import detect_hardware

log = get_logger(__name__)

#: 2**33 / 90000 — the period of a 33-bit PTS counter at 90 kHz.
PTS_WRAP_SECONDS = 95443.717

#: Above this a reported duration is a wrapped timestamp rather than a real recording.
#:
#: Deliberately *below* the wrap period. A wrap makes the last timestamp smaller than the
#: first, so the container reports ``wrap - elapsed`` — a minute-long clip comes back as
#: 95,376 s. Testing for a duration at or beyond the wrap point therefore never fires, and
#: on a real library it never did: both affected files sat a minute under it and their
#: durations went straight into the dashboard's footage total.
#:
#: The margin is one hour, which no dashcam segment approaches and every wrapped one clears.
PTS_WRAP_THRESHOLD_S = PTS_WRAP_SECONDS - 3600.0

#: Floor on a bitrate before it is trusted to reconstruct a duration.
#:
#: ffprobe computes the bitrate from the duration, so on a file with a wrapped timestamp
#: the two are wrong together and reconstructing one from the other returns the same wrong
#: answer. 802 bps for 1080p video, as one of these files reports, is the tell.
MIN_PLAUSIBLE_BITRATE = 100_000

#: Ceiling on a plausible bitrate, used the same way and for the opposite failure.
#:
#: A container can also claim a duration far too *short* for the data behind it -- one 87.7
#: MB clip in this corpus reports 0.373 s, which works out at 1,879 Mbps. The busiest real
#: recording here runs at 43 Mbps, so this sits nearly five times above anything genuine.
MAX_PLAUSIBLE_BITRATE = 200_000_000

#: The fixed packet size of an MPEG transport stream.
#:
#: A complete .ts is a whole number of these, so a file that ends part-way through one was
#: cut short. It is the only evidence of truncation this application can see: everything
#: else it checks is a self-consistency test, and truncation removes the bytes and the
#: timestamps that referenced them together, so a partial file is perfectly self-consistent
#: and reports a completely ordinary bitrate.
#:
#: Measured across the library: 551 of 678 files are packet-aligned and 127 are not -- and
#: all 127 of the misaligned ones are an exact multiple of 64 KiB, against 7 of the 551
#: aligned ones. That is a buffered copy that stopped, not a camera that wrote badly.
TS_PACKET_BYTES = 188

#: Beyond this a "frame rate" is ffprobe's estimator misfiring, not a real camera.
MAX_PLAUSIBLE_FPS = 120.0
MIN_PLAUSIBLE_FPS = 1.0

#: Files that failed hardware decode this run, so the attempt is not repeated per stage.
_hwaccel_refused: set[str] = set()
_HWACCEL_REFUSED_MAX = 512

#: Files that have handed back at least one frame on hardware this run.
#:
#: Positive proof, and it outranks any later failure on the same file: a GPU that decoded
#: this clip once can decode it again, so a subsequent empty or failed window is about the
#: window. Without this, a single bad seek among the hundreds the plates stage performs
#: demoted an entire recording to software decoding partway through.
_hwaccel_proven: set[str] = set()
_HWACCEL_PROVEN_MAX = 512

#: How long a media child is given to exit before it is left to a background reaper.
#:
#: A process in uninterruptible network-filesystem I/O cannot honour SIGKILL until the
#: kernel call returns, so cleanup of that child must never pin the application. What it
#: must also never do -- and what the previous version did -- is report the Intel media
#: slot free anyway.
PROCESS_EXIT_GRACE_S = 2.0

#: How long a new acquirer waits for a previous holder's straggling child before the slot
#: is reported unhealthy.
#:
#: Deliberately far longer than the grace above. By this point the only thing left to wait
#: for is a kernel call returning, and starting VAAPI or OpenVINO regardless is exactly
#: what poisons the driver: the live deployment handed the slot to an OpenVINO request
#: while a killed-but-alive VAAPI child still held iHD resources, and the next OpenCL call
#: came back ``CL_OUT_OF_RESOURCES`` and then aborted the process from
#: ``drm_buffer_object.cpp``.
MEDIA_SETTLE_TIMEOUT_S = 30.0


@dataclass(slots=True)
class _MediaChild:
    """One live ffmpeg/ffprobe process, tracked for as long as it can hold the iGPU."""

    pid: int
    what: str
    #: Whether this child occupies the shared slot. Software decodes run outside it and
    #: must not make a second worker wait, or two workers would behave as one again.
    gated: bool
    exited: asyncio.Event
    gate: MediaGate


class MediaGate:
    """The one process-wide slot for work that touches the Intel media stack.

    A plain :class:`asyncio.Lock` was not enough, and the way it failed is worth writing
    down because it is not visible in the code that uses it. ``iter_frames`` holds the slot
    around a *nested* async generator, and Python does not close an async generator when
    its consumer stops iterating early -- ``extract_frame`` returning after one frame, or
    the plates stage breaking out of its seek. The inner generator is abandoned rather than
    closed, and finalised later by the event loop's asyncgen hook, so the ``finally`` that
    kills ffmpeg runs *after* the ``async with`` that released the slot.

    Measured against this module before the change: on the thumbnail path the slot was
    handed to OpenVINO while the VAAPI child was still running and had not yet even been
    signalled. That is one process away from the ``CL_OUT_OF_RESOURCES`` and native abort
    the deployment crash-loops on, and it happens on every recording rather than in a race.

    So the slot is not the lock. The slot is the lock *and* the set of media children still
    alive, and it is free only when both are.
    """

    __slots__ = ("_children", "_lock", "_reapers", "_unhealthy")

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._children: dict[int, _MediaChild] = {}
        self._reapers: set[asyncio.Task[None]] = set()
        self._unhealthy: str | None = None

    def locked(self) -> bool:
        """Whether someone holds the slot. Used to report waiting to the queue page."""
        return self._lock.locked()

    @property
    def unhealthy(self) -> str | None:
        """Why the slot cannot be trusted, or None while it is sound."""
        return self._unhealthy

    def live_children(self) -> list[dict[str, object]]:
        """Diagnostics: what is still holding the slot, for /health and /api/status."""
        return [
            {"pid": child.pid, "what": child.what, "gated": child.gated}
            for child in self._children.values()
        ]

    def register(self, proc: object, what: str, *, gated: bool) -> _MediaChild:
        """Track *proc* from launch until its exit is confirmed."""
        child = _MediaChild(
            pid=int(getattr(proc, "pid", -1) or -1),
            what=what,
            gated=gated,
            exited=asyncio.Event(),
            gate=self,
        )
        # Keyed by identity rather than pid: pids are recycled, and a test double may not
        # trouble itself to invent a unique one.
        self._children[id(child)] = child
        return child

    def retire(self, child: _MediaChild) -> None:
        """Record that a child has genuinely exited."""
        child.exited.set()
        self._children.pop(id(child), None)
        if self._unhealthy and not any(item.gated for item in self._children.values()):
            log.info(
                "the Intel media slot recovered; every straggling child has exited",
                previously=self._unhealthy,
            )
            self._unhealthy = None

    def reap_later(self, proc: object, child: _MediaChild) -> None:
        """Keep waiting for a child that outlived its caller's cleanup budget.

        The gate stays closed against it in the meantime. This is the whole point: an
        unreaped VAAPI process is precisely the state in which starting OpenVINO aborts
        the container, so the correct response is to wait, not to press on.
        """

        async def reap() -> None:
            try:
                await proc.wait()  # type: ignore[attr-defined]
            except Exception:
                # A test double or a process reaped elsewhere. Either way, stop waiting:
                # holding the slot shut forever on an unanswerable question is worse.
                pass
            finally:
                self.retire(child)
                log.info("a straggling media subprocess finally exited", pid=child.pid)

        task = asyncio.create_task(reap(), name=f"media-reaper-{child.pid}")
        self._reapers.add(task)
        task.add_done_callback(self._reapers.discard)

    async def settle(self) -> bool:
        """Wait for previous holders' children, reporting whether the slot came good."""
        pending = [
            item for item in self._children.values() if item.gated and not item.exited.is_set()
        ]
        if not pending:
            return True

        log.info(
            "waiting for an earlier media subprocess to exit before using the iGPU",
            pids=[item.pid for item in pending],
        )
        try:
            await asyncio.wait_for(
                asyncio.gather(*(item.exited.wait() for item in pending)),
                timeout=MEDIA_SETTLE_TIMEOUT_S,
            )
        except TimeoutError:
            self._unhealthy = (
                f"{len(pending)} media subprocess(es) did not exit within "
                f"{MEDIA_SETTLE_TIMEOUT_S:.0f}s: {', '.join(str(item.pid) for item in pending)}"
            )
            log.error(
                "the Intel media slot is unhealthy; hardware decode and GPU inference "
                "are suspended until the stuck subprocess exits",
                pids=[item.pid for item in pending],
                files=[item.what for item in pending],
            )
            return False
        return True

    def gpu_safe(self) -> bool:
        """Whether it is safe to put GPU work on this chip right now.

        Entering the slot is not the same as the slot being sound. ``settle`` gives up
        after :data:`MEDIA_SETTLE_TIMEOUT_S` so that CPU-only work -- ffprobe, software
        decode, the rest of the queue -- keeps moving when one child is wedged in an
        uninterruptible kernel call. What must *not* keep moving is anything that touches
        the iGPU, because a live unreaped media child is the documented precondition for
        the driver abort. Callers that need the GPU ask this question first.
        """
        return self._unhealthy is None

    async def __aenter__(self) -> MediaGate:
        await self._lock.acquire()
        try:
            # The result is deliberately not fatal here. A caller that only needs a CPU
            # process must still be able to run while a straggler is stuck, or one wedged
            # NFS read would stop the whole queue. Callers that need the iGPU consult
            # `gpu_safe()` instead -- see ObjectDetector.detect and select_hwaccel.
            await self.settle()
        except BaseException:
            self._lock.release()
            raise
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._lock.release()
        return False


# The Intel media driver on the deployment accepts one long-running VAAPI reader beside
# OpenVINO, but a second reader fails during initialisation with ``HW busy``. Two pipeline
# workers used to race here: one kept the iGPU and the other permanently condemned its file
# to software decoding, pinning the CPU for every remaining stage. Coordinate VAAPI at the
# process boundary instead. Gates are per event loop so isolated asyncio test loops never
# inherit one bound by an earlier test.
_vaapi_decode_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, MediaGate] = (
    weakref.WeakKeyDictionary()
)

# ffprobe is normally a cheap software-only reader, but the deployment's FFmpeg build
# aborts inside the Intel media stack when two probes initialise together. An abort has
# return code -6 and no stderr, which used to make a burst of perfectly valid recordings
# look corrupt. Metadata inspection is tiny beside decoding, so serialising probe
# processes costs virtually nothing and keeps that process-level driver race out of the
# queue. Keep this separate from the VAAPI lock: a probe must not wait behind an entire
# two-minute decode, only another short probe.
_ffprobe_process_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _vaapi_decode_lock() -> MediaGate:
    loop = asyncio.get_running_loop()
    gate = _vaapi_decode_locks.get(loop)
    if gate is None:
        gate = MediaGate()
        _vaapi_decode_locks[loop] = gate
    return gate


def intel_media_lock() -> MediaGate:
    """One process slot shared by VAAPI, ffprobe and OpenVINO GPU inference."""
    return _vaapi_decode_lock()


def media_gate_unhealthy() -> str | None:
    """Why the Intel media slot is not currently trustworthy, or None.

    Safe to call from anywhere, including outside the event loop: with no running loop
    there is no gate and therefore nothing wrong with it.
    """
    try:
        return _vaapi_decode_lock().unhealthy
    except RuntimeError:
        return None


def media_health() -> dict[str, object]:
    """The media slot's state, for the health endpoint and the hardware page."""
    try:
        gate = _vaapi_decode_lock()
    except RuntimeError:
        return {"status": "healthy", "reason": None, "live_children": []}
    reason = gate.unhealthy
    return {
        "status": "unhealthy" if reason else "healthy",
        "reason": reason,
        "live_children": gate.live_children(),
    }


def _ffprobe_process_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _ffprobe_process_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ffprobe_process_locks[loop] = lock
    return lock


#: One media process may *start up* at a time, whatever it is going to do afterwards.
#:
#: This build of FFmpeg initialises the Intel media stack on every invocation, including
#: plain software decoding and probing, and two of those initialising together abort with
#: SIGABRT and no stderr -- which arrives as "ffprobe produced no output" on a perfectly
#: good recording. Serialising ffprobe against ffprobe was only ever half the answer: with
#: two workers, one worker's software decode starts up beside the other's probe just as
#: easily, and the live library produced a steady stream of return-code -6 failures doing
#: exactly that.
#:
#: Startup only. The abort lives in libva/iHD initialisation, not in decoding, so holding
#: this for the life of a decode would serialise the two workers completely -- halving
#: throughput to fix something that happens in the first fraction of a second.
_media_launch_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)

#: How long a freshly launched media process keeps the launch slot.
#:
#: Empirical, and deliberately a constant rather than a setting: it is a property of the
#: driver, not of the deployment. Long enough to cover libva initialisation, short enough
#: that a recording's dozen or so launches cost a few seconds against a run of minutes.
MEDIA_LAUNCH_SETTLE_S = 0.4


def _media_launch_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _media_launch_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _media_launch_locks[loop] = lock
    return lock


#: Longest a launch waits for the other process's slot before going ahead anyway. A launch
#: holds it for well under a second; a holder that dies releases it with its descriptor.
_SHARED_LAUNCH_WAIT_S = 15.0
_SHARED_LAUNCH_POLL_S = 0.02
# Unified mode has no separate worker process, but the two synchronous archive
# threads still need the same startup slot as event-loop media launches.
_local_launch_lock = threading.Lock()
_last_launch = 0.0


def _try_launch_slot():
    from app.core import roles

    if not roles.is_split():
        return _local_launch_lock if _local_launch_lock.acquire(blocking=False) else None
    from app.core.process_lock import try_acquire
    from app.core.shared_state import run_dir

    return try_acquire(run_dir() / "media-launch.lock")


@contextlib.contextmanager
def archive_launch_slot(cancel: Callable[[], bool] | None) -> Iterator[None]:
    """Stagger synchronous probes, SSIM and CPU encoding with async media starts."""
    deadline = time.monotonic() + _SHARED_LAUNCH_WAIT_S
    while (held := _try_launch_slot()) is None:
        if cancel is not None and cancel():
            raise RuntimeError("cancelled")
        if time.monotonic() >= deadline:
            # No child started. Let the scheduler retry without blaming
            # either encoder or replacing the original skip with an error.
            raise RuntimeError("cancelled")
        time.sleep(_SHARED_LAUNCH_POLL_S)
    try:
        # A preceding software decode may have skipped the post-spawn wait.
        while (remaining := _last_launch + MEDIA_LAUNCH_SETTLE_S - time.monotonic()) > 0:
            if cancel is not None and cancel():
                raise RuntimeError("cancelled")
            time.sleep(min(remaining, _SHARED_LAUNCH_POLL_S))
        if cancel is not None and cancel():
            raise RuntimeError("cancelled")
        yield
        time.sleep(MEDIA_LAUNCH_SETTLE_S)
    finally:
        held.release()


@contextlib.asynccontextmanager
async def _shared_launch_slot(cancel: Callable[[], bool] | None = None):
    """The launch slot across processes, when web and worker are separate processes.

    The abort is between any two Intel media initialisations on the machine, not within a
    process. With analysis in a worker process of its own (``app.core.roles``), the web
    process's playback remux and debug frames launch beside the worker's probes and decodes,
    so the in-process lock above is joined by a file lock both processes share.
    """
    from app.core import roles

    split = roles.is_split()
    deadline = time.monotonic() + _SHARED_LAUNCH_WAIT_S
    while True:
        held = await asyncio.to_thread(_try_launch_slot) if split else _try_launch_slot()
        if held is not None:
            break
        if cancel is not None and cancel():
            raise RuntimeError("cancelled")
        if time.monotonic() >= deadline:
            if cancel is not None:
                raise RuntimeError("gpu_unavailable")
            log.warning("launching a media process without the shared launch slot")
            break
        await asyncio.sleep(_SHARED_LAUNCH_POLL_S)
    try:
        yield
    finally:
        if held is not None:
            held.release()


async def _spawn_media(
    cmd: list[str],
    *,
    settle: bool = True,
    cancel: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> asyncio.subprocess.Process:
    """Start an ffmpeg/ffprobe process without another one initialising beside it.

    ``settle`` is what makes this expensive, and it is not always worth paying. Holding the
    launch slot past the spawn is what actually prevents two Intel media initialisations
    overlapping -- but it is a *global* wait, so it multiplies. The metadata stage alone
    launches six processes per recording (one probe and up to five thumbnail attempts), and
    with two workers queueing on the same lock that turned into seconds of pure waiting per
    recording, on top of the media gate those launches were already serialised behind.
    Software decode does not touch the driver that aborts, so it pays the spawn ordering
    and skips the wait.
    """
    global _last_launch
    lock = _media_launch_lock()
    # Let the archive yield even when another launch is still waiting on a
    # different process. Analysis should never wait for the archive's turn.
    while cancel is not None and lock.locked():
        if cancel():
            raise RuntimeError("cancelled")
        await asyncio.sleep(_SHARED_LAUNCH_POLL_S)
    async with lock, _shared_launch_slot(cancel):
        # A backup or analysis request can arrive while waiting for the launch slot.
        if cancel is not None and cancel():
            raise RuntimeError("cancelled")
        proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
        _last_launch = time.monotonic()
        if settle:
            # Held past the spawn on purpose: `create_subprocess_exec` returns at exec, and
            # every part that can abort happens after that.
            try:
                await asyncio.sleep(MEDIA_LAUNCH_SETTLE_S)
            except asyncio.CancelledError:
                # The caller has not received the child yet. Stop it here so a
                # cancelled request cannot leave a GPU process outside the gate.
                child = _register_child(proc, Path(cmd[0]).name, gated=True)
                await _close_child(proc, child, graceful=False)
                raise
    return proc


DEFAULT_PROBE_TIMEOUT = 60.0
DEFAULT_DECODE_TIMEOUT = 900.0


class FFmpegError(RuntimeError):
    """FFmpeg or ffprobe failed. Carries the tail of stderr for the job log."""

    def __init__(self, message: str, *, stderr: str = "", returncode: int | None = None) -> None:
        super().__init__(message)
        self.stderr = stderr
        self.returncode = returncode


class DecodeError(FFmpegError):
    """The stream could not be decoded — a corrupt or truncated recording."""


class ProbeError(FFmpegError):
    """The file could not be inspected at all — empty, missing, or not media."""


def _binary(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise FFmpegError(f"{name} not found on PATH")
    return found


def ffmpeg_path() -> str:
    return _binary("ffmpeg")


def ffprobe_path() -> str:
    return _binary("ffprobe")


# --------------------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------------------


def _parse_rate(value: Any) -> float | None:
    """Parse ffprobe's ``num/den`` rate strings, rejecting the implausible ones."""
    if not value or not isinstance(value, str) or "/" not in value:
        return None
    num_s, _, den_s = value.partition("/")
    try:
        num, den = float(num_s), float(den_s)
    except ValueError:
        return None
    if den == 0 or num == 0:
        return None
    rate = num / den
    if not math.isfinite(rate) or not (MIN_PLAUSIBLE_FPS <= rate <= MAX_PLAUSIBLE_FPS):
        return None
    return rate


@dataclass(slots=True)
class ProbeResult:
    """Normalised ffprobe output, with this corpus's quirks already accounted for."""

    path: str
    size_bytes: int = 0
    container: str | None = None
    duration_s: float | None = None
    bitrate: int | None = None
    start_time: float = 0.0

    video_codec: str | None = None
    video_profile: str | None = None
    width: int | None = None
    height: int | None = None
    pix_fmt: str | None = None
    #: Rate actually used downstream, after validation and possible recounting.
    fps: float | None = None
    #: What the container claimed, kept for diagnostics because it is often wrong.
    fps_container: float | None = None

    has_audio: bool = False
    audio_codec: str | None = None
    audio_sample_rate: int | None = None
    audio_channels: int | None = None

    #: True when the reported duration was a wrapped 33-bit PTS and had to be recomputed.
    pts_wrapped: bool = False
    #: True when the file ends part-way through a transport packet, i.e. it is incomplete.
    truncated: bool = False
    #: Non-fatal oddities worth recording against the recording row.
    warnings: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def has_video(self) -> bool:
        return self.video_codec is not None

    @property
    def resolution(self) -> str | None:
        return f"{self.width}x{self.height}" if self.width and self.height else None


#: Probes already run this session, keyed by path, holding ``(identity, result)``.
#:
#: Probing is not cheap here: ffprobe is a subprocess, the footage lives on a network share,
#: and MPEG-TS carries no index, so establishing a duration means reading from both ends
#: of the file. When the frame rate has to be recounted it is a second subprocess again.
#: Nothing in a file changes while it is being processed, yet the plates stage probed once
#: per tracked vehicle -- up to 410 times for one recording, purely to re-learn the frame
#: size it already had.
_probe_cache: dict[str, tuple[tuple[int, int], ProbeResult]] = {}
_PROBE_CACHE_MAX = 256
#: Retrying later is useful; retrying once per tracked vehicle turns one NFS outage into
#: hundreds of identical ffprobe jobs.
_probe_failures: dict[
    str, tuple[tuple[int, int] | None, float, type[FFmpegError], str, str, int | None]
] = {}
# Longer than any accidental same-stage repeat, but shorter than the queue's first retry
# (30 s). A 60-second cache made that first retry replay SIGABRT without launching a new
# process, spending two of four attempts on one crash.
_PROBE_FAILURE_BACKOFF_S = 10.0


def _probe_identity(p: Path) -> tuple[int, int] | None:
    """Size and mtime, so a file rewritten in place is not served from the cache."""
    try:
        st = p.stat()
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def clear_probe_cache() -> None:
    """Forget every cached probe. For tests, and for a rescan that must not trust it."""
    _probe_cache.clear()
    _probe_failures.clear()


def _register_child(proc: object, what: str, *, gated: bool) -> _MediaChild | None:
    """Track a freshly launched media process against the shared slot.

    Returns None outside an event loop, which only happens in unit tests that drive these
    helpers directly; there is no slot to protect there.
    """
    try:
        return _vaapi_decode_lock().register(proc, what, gated=gated)
    except RuntimeError:
        return None


async def _wait_for_exit(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    """Wait up to *timeout* for *proc*, reporting whether it actually exited.

    Cancellation is caught rather than propagated. This runs from cleanup paths which are
    themselves often unwinding a cancelled task -- the Cancel button, or the heartbeat
    stopping a job -- and the caller still has to learn whether the child is gone before it
    can say anything about the media slot. The original ``CancelledError`` continues to
    propagate out of the ``finally`` that called this, so nothing is swallowed.
    """
    if proc.returncode is not None:
        return True
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        return proc.returncode is not None
    except Exception:
        # Cleanup must not replace the useful probe/decode error the caller is raising.
        return proc.returncode is not None
    return True


async def _close_child(
    proc: asyncio.subprocess.Process,
    child: _MediaChild | None,
    *,
    graceful: bool,
) -> bool:
    """End one media subprocess and keep the slot shut until it has really gone.

    ``graceful`` separates the two endings that used to be treated as one. FFmpeg closing
    its own stdout means it is already on its way out and merely needs reaping; the caller
    walking away mid-stream means it has to be killed first. The old code killed
    unconditionally, waited two seconds, logged, and then released the slot regardless --
    which is how a live VAAPI child came to sit beside an OpenVINO request on the same iGPU.
    """
    if not graceful and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    exited = await _wait_for_exit(proc, PROCESS_EXIT_GRACE_S)
    if not exited and graceful:
        # It closed its output but has not finished. Escalate rather than wait forever.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        exited = await _wait_for_exit(proc, PROCESS_EXIT_GRACE_S)

    if child is None:
        return exited
    if exited:
        child.gate.retire(child)
        return True

    log.warning(
        "a media subprocess has not exited; the Intel media slot stays shut until it does",
        pid=proc.pid,
        file=child.what,
    )
    child.gate.reap_later(proc, child)
    return False


async def _terminate_process(proc: asyncio.subprocess.Process) -> bool:
    """Kill *proc* without waiting forever for a blocked NFS syscall to return."""
    return await _close_child(proc, None, graceful=False)


async def _run_process(
    cmd: list[str], timeout: float, stdin: bytes | None = None, *, gated: bool = False
) -> tuple[int, bytes, bytes]:
    proc = await _spawn_media(
        cmd,
        settle=gated,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    child = _register_child(proc, Path(cmd[0]).name if cmd else "ffmpeg", gated=gated)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=timeout)
    except TimeoutError:
        # SIGKILL cannot immediately release a process sleeping in an NFS kernel call, so
        # cleanup is bounded as well as the actual ffprobe/ffmpeg work.
        await _close_child(proc, child, graceful=False)
        raise FFmpegError(f"timed out after {timeout:.0f}s: {' '.join(cmd[:3])}") from None
    except BaseException:
        await _close_child(proc, child, graceful=False)
        raise
    await _close_child(proc, child, graceful=True)
    return proc.returncode or 0, out, err


@contextlib.asynccontextmanager
async def archive_pair_slot():
    """Exclusively loan Intel media to at most two concurrent archive encoders.

    Hold the gate only from the first encoder launch to the last encoder exit.
    NAS reads and software verification outside the runner do not own Intel.
    """
    gate = intel_media_lock()
    if (
        gate.locked()
        or not gate.gpu_safe()
        or any(child["gated"] for child in gate.live_children())
    ):
        raise RuntimeError("gpu_unavailable")
    async with contextlib.AsyncExitStack() as lease:
        opened = True
        active: set[asyncio.Task[None]] = set()

        async def run_pair(
            cmd: list[str], stream: BinaryIO, preempt: Callable[[], bool], timeout: float = 1800
        ) -> None:
            if preempt():
                raise RuntimeError("cancelled")
            if not opened or len(active) >= 2 or not gate.gpu_safe():
                raise RuntimeError("gpu_unavailable")
            # A killed child in uninterruptible I/O can outlive its run. Do
            # not give its place to another encoder until it is actually gone.
            if sum(bool(c["gated"]) for c in gate.live_children()) > len(active):
                raise RuntimeError("gpu_unavailable")
            if not active:
                if gate.locked():
                    raise RuntimeError("gpu_unavailable")
                await lease.enter_async_context(gate)
            try:
                if not opened or not gate.gpu_safe():
                    raise RuntimeError("gpu_unavailable")
                task = asyncio.create_task(_archive_child(cmd, stream, preempt, timeout))
                active.add(task)
                try:
                    await task
                finally:
                    active.discard(task)
            finally:
                if not active:
                    await lease.aclose()

        try:
            yield run_pair
        finally:
            opened = False
            # A sibling may have raised while gather() still has live work.
            pending = tuple(active)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)


async def run_archive_encoder(
    cmd: list[str], output: BinaryIO, cancel: Callable[[], bool], timeout: float = 1800
) -> None:
    """Borrow the idle Intel media slot and stream directly to the caller's private file."""
    if cancel():
        raise RuntimeError("cancelled")
    async with archive_pair_slot() as run:
        await run(cmd, output, cancel, timeout)


class ArchiveEncoderFailure(RuntimeError):
    """Reject every diagnostic, but only penalise the device for a driver fault."""

    def __init__(self, diagnostics: bytes) -> None:
        super().__init__("ffmpeg_failed")
        excerpt = diagnostics.lower()
        # Never retain stderr or a path in the exception. A short write,
        # input decode error or unknown exit is not a driver diagnosis.
        self.driver_fault = not any(
            marker in excerpt
            for marker in (
                b"input/output error",
                b"no space left",
                b"cannot allocate memory",
                b"resource temporarily unavailable",
                b"error while decoding",
            )
        ) and any(
            marker in excerpt
            for marker in (
                b"failed to initialise vaapi",
                b"failed to initialize vaapi",
                b"no va display found",
                b"no usable encoding entrypoint",
                b"no usable encoding profile",
                b"failed to create encode pipeline",
                b"failed to end picture encode",
                b"error while opening encoder",
                b"unknown encoder 'hevc_vaapi'",
            )
        )


async def _archive_child(
    cmd: list[str], output: BinaryIO, cancel: Callable[[], bool], timeout: float
) -> None:
    try:
        async with asyncio.timeout(timeout):
            if cancel():
                raise RuntimeError("cancelled")
            # Classify only a bounded excerpt, without logging or storing media diagnostics.
            with tempfile.TemporaryFile() as errors:
                proc = await _spawn_media(
                    cmd,
                    settle=True,
                    cancel=cancel,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=output,
                    stderr=errors,
                )
                child = _register_child(proc, "HEVC archive", gated=True)
                try:
                    while True:
                        if cancel():
                            raise RuntimeError("cancelled")
                        if proc.returncode or os.fstat(errors.fileno()).st_size:
                            errors.seek(0)
                            raise ArchiveEncoderFailure(errors.read(8192))
                        if proc.returncode is not None:
                            return
                        await asyncio.sleep(0.1)
                finally:
                    await _close_child(proc, child, graceful=False)
    except TimeoutError:
        raise RuntimeError("ffmpeg_timeout") from None
    except OSError:
        raise RuntimeError("gpu_unavailable") from None


async def _run(
    cmd: list[str], timeout: float, stdin: bytes | None = None
) -> tuple[int, bytes, bytes]:
    """Run FFmpeg tooling, allowing only one short ffprobe process at a time."""
    executable = Path(cmd[0]).name.lower() if cmd else ""
    if executable.startswith("ffprobe"):
        # This FFmpeg build initialises Intel media support even for probing. Starting it
        # beside a VAAPI reader produced SIGABRT (-6) on valid files, so probe and hardware
        # decode share the same process slot. Metadata already needs that slot for its
        # thumbnail immediately afterwards, making the wait effectively free.
        async with _vaapi_decode_lock(), _ffprobe_process_lock():
            return await _run_process(cmd, timeout, stdin, gated=True)
    if "-hwaccel" in cmd:
        # An ffmpeg asked for the iGPU explicitly -- ``write_thumbnail`` is the one in this
        # module -- and the executable-name test above never covered it, so it opened VAAPI
        # with no slot at all. Long *software* invocations such as ``_measure_duration``
        # stay outside: they hold nothing the driver cares about, and serialising a
        # fifteen-minute decode behind this slot would stall every other worker.
        async with _vaapi_decode_lock():
            reason = software_decode_reason()
            if reason is not None:
                raise DecodeError(f"hardware decode was withheld before launch: {reason}")
            return await _run_process(cmd, timeout, stdin, gated=True)
    return await _run_process(cmd, timeout, stdin)


async def encode_playback(source: Path, output: Path) -> str:
    """Encode a seekable H.264/AAC copy, reporting the encoder that produced it."""
    from app.ai.openvino_session import gpu_context_failed
    from app.hardware.detect import DRI_PATH

    threads = str(native_thread_budget())
    base = [
        ffmpeg_path(),
        "-hide_banner",
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-abort_on",
        "empty_output_stream",
    ]
    # Decode on the CPU: the camera's H.264 Baseline profile can be rejected by
    # iHD for decoding even though the same device can encode AVC successfully.
    inputs = [
        "-fflags",
        "+genpts+igndts",
        "-threads",
        threads,
        "-filter_threads",
        threads,
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
    ]
    tail = [
        "-fps_mode",
        "vfr",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(output),
    ]
    # Both encoders emit 4:2:0. Pad a single pixel for odd-sized footage.
    pad = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
    for node in sorted(DRI_PATH.glob("renderD*")):
        async with intel_media_lock() as gate:
            # A web-process lock cannot see the analysis worker using OpenVINO.
            # Apply the same device ownership policy as for hardware decoding.
            if not gate.gpu_safe() or gpu_context_failed() or software_decode_reason() is not None:
                break
            cmd = [
                *base,
                "-vaapi_device",
                str(node),
                *inputs,
                "-vf",
                f"{pad},format=nv12,hwupload",
                "-c:v",
                "h264_vaapi",
                "-qp",
                "23",
                *tail,
            ]
            code, _, stderr = await _run_process(cmd, DEFAULT_DECODE_TIMEOUT, gated=True)
            if code == 0 and output.is_file() and output.stat().st_size > 0:
                return "h264_vaapi"
            log.warning(
                "VAAPI playback encode failed",
                device=str(node),
                error=stderr[-500:].decode(errors="replace"),
            )
    cmd = [
        *base,
        *inputs,
        "-vf",
        pad,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        threads,
        "-preset",
        "veryfast",
        "-crf",
        "23",
        *tail,
    ]
    code, _, stderr = await _run_process(cmd, DEFAULT_DECODE_TIMEOUT)
    if code or not output.is_file() or output.stat().st_size == 0:
        raise FFmpegError(
            "Could not encode compatible video", stderr=stderr[-500:].decode(errors="replace")
        )
    return "libx264"


async def ffprobe_raw(
    path: Path | str, *, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> dict[str, Any]:
    cmd = [
        ffprobe_path(),
        "-hide_banner",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-print_format",
        "json",
        str(path),
    ]
    code, out, err = await _run(cmd, timeout)
    stderr = err.decode("utf-8", "replace").strip()
    if not out.strip():
        raise ProbeError(
            f"ffprobe produced no output for {Path(path).name}",
            stderr=stderr[-2000:],
            returncode=code,
        )
    try:
        return json.loads(out.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise ProbeError(
            f"ffprobe output was not valid JSON for {Path(path).name}",
            stderr=stderr[-2000:],
            returncode=code,
        ) from exc


async def _count_fps(path: Path | str, *, sample_s: float = 10.0) -> float | None:
    """Recover the real frame rate by counting decoded frames over a bounded window."""
    cmd = [
        ffprobe_path(),
        "-hide_banner",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-count_packets",
        "-read_intervals",
        f"%+{sample_s:g}",
        "-show_entries",
        "stream=nb_read_packets",
        "-print_format",
        "json",
        str(path),
    ]
    try:
        code, out, _ = await _run(cmd, DEFAULT_PROBE_TIMEOUT)
        if code != 0:
            return None
        streams = json.loads(out.decode("utf-8", "replace")).get("streams") or []
        packets = int(streams[0].get("nb_read_packets", 0)) if streams else 0
    except (FFmpegError, json.JSONDecodeError, ValueError, IndexError, KeyError):
        return None
    if packets <= 1:
        return None
    rate = packets / sample_s
    return rate if MIN_PLAUSIBLE_FPS <= rate <= MAX_PLAUSIBLE_FPS else None


async def probe(path: Path | str, *, timeout: float = DEFAULT_PROBE_TIMEOUT) -> ProbeResult:
    """Inspect a recording, correcting the container's unreliable claims.

    Results are memoised against the file's size and mtime for the life of the process,
    because the answer cannot change while the file does not and the stages ask for it
    repeatedly. Failures get a short backoff rather than a permanent cache: a share outage
    is worth retrying, but not hundreds of times inside one plate-analysis loop.
    """
    p = Path(path)
    # A stat against a hard NFS mount may sleep for seconds or minutes. It used to run on
    # Uvicorn's event loop, taking /health and every UI route down with the worker.
    identity = await asyncio.to_thread(_probe_identity, p)
    if identity is not None:
        cached = _probe_cache.get(str(p))
        if cached is not None and cached[0] == identity:
            return cached[1]

    failed = _probe_failures.get(str(p))
    now = asyncio.get_running_loop().time()
    if failed is not None:
        failed_identity, retry_at, error_type, message, stderr, returncode = failed
        if failed_identity == identity and now < retry_at:
            raise error_type(message, stderr=stderr, returncode=returncode)
        _probe_failures.pop(str(p), None)

    result = ProbeResult(path=str(p))

    try:
        result.size_bytes = (
            identity[0] if identity is not None else (await asyncio.to_thread(p.stat)).st_size
        )
    except OSError as exc:
        raise ProbeError(f"cannot stat {p.name}: {exc}") from exc

    # Zero-byte segments genuinely occur in this corpus; there is nothing to probe.
    if result.size_bytes == 0:
        raise ProbeError(f"{p.name} is empty (0 bytes)")

    try:
        data = await ffprobe_raw(p, timeout=timeout)
    except FFmpegError as exc:
        if len(_probe_failures) >= _PROBE_CACHE_MAX:
            _probe_failures.pop(next(iter(_probe_failures)))
        _probe_failures[str(p)] = (
            identity,
            asyncio.get_running_loop().time() + _PROBE_FAILURE_BACKOFF_S,
            type(exc),
            str(exc),
            exc.stderr,
            exc.returncode,
        )
        raise
    _probe_failures.pop(str(p), None)
    result.raw = data

    fmt = data.get("format") or {}
    result.container = fmt.get("format_name")
    result.bitrate = _int_or_none(fmt.get("bit_rate"))
    result.start_time = _float_or_zero(fmt.get("start_time"))
    duration = _float_or_none(fmt.get("duration"))

    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if video is None:
        raise ProbeError(f"{p.name} contains no video stream")

    result.video_codec = video.get("codec_name")
    result.video_profile = video.get("profile")
    result.width = _int_or_none(video.get("width"))
    result.height = _int_or_none(video.get("height"))
    result.pix_fmt = video.get("pix_fmt")

    if audio is not None:
        result.has_audio = True
        result.audio_codec = audio.get("codec_name")
        result.audio_sample_rate = _int_or_none(audio.get("sample_rate"))
        result.audio_channels = _int_or_none(audio.get("channels"))

    # --- frame rate ---------------------------------------------------------------
    container_rate = _parse_rate(video.get("r_frame_rate")) or _parse_rate(
        video.get("avg_frame_rate")
    )
    result.fps_container = container_rate
    if container_rate is None:
        # Rejected as implausible, so count instead. This is the 90000/1 case.
        counted = await _count_fps(p)
        if counted is not None:
            result.fps = counted
            result.warnings.append(
                f"container reported an implausible frame rate "
                f"({video.get('r_frame_rate')}); measured {counted:.2f} fps"
            )
        else:
            result.warnings.append("frame rate could not be determined")
    else:
        result.fps = container_rate

    # --- duration -----------------------------------------------------------------
    stream_duration = _float_or_none(video.get("duration"))
    if duration is None:
        duration = stream_duration

    if duration is not None and duration >= PTS_WRAP_THRESHOLD_S:
        # A wrapped 33-bit PTS lands just *below* the wrap period, not above it. When the
        # last timestamp has wrapped past the first, the container reports
        # ``wrap - elapsed``, so a one-minute clip comes back as 95,376 s rather than
        # 95,444. The original test required the duration to exceed the wrap point, which
        # nothing ever does, so the clamp never fired for either of the two files it was
        # written for. Their bogus durations were stored, and between them they accounted
        # for 190,753 of the 260,817 s the dashboard reported as the library's footage --
        # 72 hours claimed against about 19 real ones.
        result.pts_wrapped = True
        recovered = None

        # The bitrate is not independent evidence here and must not be trusted as if it
        # were: ffprobe derives it from the same broken duration. One of these files
        # reports 802 bps for 1080p video, and ``size * 8 / 802`` comes back as 95,441 s --
        # the wrap period again, wearing a different hat and comfortably inside any naive
        # sanity check.
        if result.bitrate and result.bitrate >= MIN_PLAUSIBLE_BITRATE:
            recovered = result.size_bytes * 8 / result.bitrate
        if recovered is None or not (0 < recovered < PTS_WRAP_THRESHOLD_S):
            recovered = await _measure_duration(p)
        if recovered is not None and not (0 < recovered < PTS_WRAP_THRESHOLD_S):
            # Decoding did not help either. Better to admit the duration is unknown than
            # to store a number that inflates every rollup built on top of it.
            recovered = None
        result.warnings.append(
            f"container duration {duration:.0f}s exceeds the 33-bit PTS wrap point; "
            f"using {recovered:.1f}s"
            if recovered
            else f"container duration {duration:.0f}s is a wrapped PTS and could not be recovered"
        )
        duration = recovered

    # Whatever the duration came from, it has to be possible for a file this size.
    #
    # The wrap check above catches one specific way of being wrong. This catches the rest,
    # from either direction, using the one piece of evidence that cannot itself be derived
    # from the duration: how many bytes are actually there. On this corpus a real clip runs
    # between 2.9 and 43 Mbps, so the band below clears the nearest genuine recording by a
    # factor of five at the top and twenty-eight at the bottom -- while the three files it
    # rejects sit at 0.0008, 0.0009 and 1,879 Mbps.
    #
    # The last of those is an 87.7 MB clip the container claims lasts 0.373 s. The wrap
    # check cannot see it, because being far too *short* is not a wrap; it is a header the
    # camera never finished writing. Left alone it made the clip unplayable past the first
    # frame and gave the plates stage a seek window with nothing in it.
    if duration is not None and duration > 0 and result.size_bytes > 0:
        implied = result.size_bytes * 8 / duration
        if not (MIN_PLAUSIBLE_BITRATE <= implied <= MAX_PLAUSIBLE_BITRATE):
            measured = await _measure_duration(p)
            plausible = (
                measured is not None
                and measured > 0
                and result.size_bytes * 8 / measured >= MIN_PLAUSIBLE_BITRATE
                and result.size_bytes * 8 / measured <= MAX_PLAUSIBLE_BITRATE
            )
            result.warnings.append(
                f"container duration {duration:.3f}s implies {implied / 1e6:.4f} Mbps for "
                f"{result.size_bytes / 1e6:.1f} MB; using the measured {measured:.1f}s"
                if plausible
                else f"container duration {duration:.3f}s implies {implied / 1e6:.4f} Mbps "
                f"for {result.size_bytes / 1e6:.1f} MB and could not be recovered"
            )
            # An unknown duration is worse than a wrong one only if you believe the wrong
            # one. Everything downstream -- the footage total, the seek bar, realtime
            # speed, the thumbnail offsets -- treats None as "do not know" and a number as
            # fact, so None is the honest answer when decoding cannot supply a better one.
            duration = measured if plausible else None

    result.duration_s = duration
    if duration is not None and duration <= 0:
        result.warnings.append("duration is zero or negative")

    # Incomplete file, as opposed to a file that decodes badly. The distinction matters to
    # the user: "damaged file" is an answer, whereas a thumbnail of decoder smear looks
    # like the application misbehaving. Only meaningful for transport streams.
    remainder = result.size_bytes % TS_PACKET_BYTES
    if remainder and (p.suffix.lower() == ".ts" or "mpegts" in (result.container or "")):
        result.truncated = True
        result.warnings.append(
            f"file ends {remainder} bytes into a {TS_PACKET_BYTES}-byte transport packet, "
            "so the recording is incomplete"
        )

    if identity is not None:
        if len(_probe_cache) >= _PROBE_CACHE_MAX:
            _probe_cache.pop(next(iter(_probe_cache)), None)
        _probe_cache[str(p)] = (identity, result)
    return result


async def _measure_duration(path: Path | str) -> float | None:
    """Last resort: decode the stream and report where it ended.

    Every failure returns None rather than raising. This is called from inside ``probe``
    to second-guess a duration the container got wrong, and a fallback that can itself
    raise turns "we could not improve on this number" into "this file cannot be probed at
    all". Resolving the binary is inside the guard for exactly that reason: it was outside
    it, so an ffmpeg missing from PATH -- which is a supported state, ffprobe and ffmpeg
    are found independently -- propagated out of probing an otherwise readable file.
    """
    try:
        cmd = [
            ffmpeg_path(),
            "-hide_banner",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-f",
            "null",
            "-",
            "-progress",
            "pipe:1",
            "-nostats",
        ]
        code, out, _ = await _run(cmd, DEFAULT_DECODE_TIMEOUT)
    except FFmpegError:
        return None
    if code != 0:
        return None
    best = None
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("out_time_ms="):
            with contextlib.suppress(ValueError):
                best = int(line.split("=", 1)[1]) / 1_000_000
    return best


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _float_or_zero(value: Any) -> float:
    return _float_or_none(value) or 0.0


# --------------------------------------------------------------------------------------
# Decoding
# --------------------------------------------------------------------------------------


def software_decode_reason() -> str | None:
    """Why hardware decode is withheld right now, or None when it is allowed.

    This is the single place the deployment's resource policy is decided, and it is
    deliberately *not* in the detection stage. Time-slicing decode and inference inside
    ``stage_detect`` only ever covered that one stage: metadata thumbnails, telemetry
    strips, the plates stage's compatibility seek and the OSD debug route all decode too,
    and with two workers any of them could open VAAPI while the other worker's OpenVINO
    request was on the iGPU. Alder/Raptor Lake will not do both, so whenever inference
    holds the GPU every decode in the process resolves to software -- which is the cheap
    half of the pair: H.264 at a few sampled frames a second costs far less than moving
    RF-DETR off the iGPU.

    Reported rather than silent, so ``Decoder: software`` reads as the intended policy on
    the queue page instead of looking like a hardware failure.
    """
    unhealthy = media_gate_unhealthy()
    if unhealthy:
        return f"the Intel media slot is unhealthy ({unhealthy})"

    from app.core import roles

    if roles.role() == roles.WEB:
        # The web process cannot see whether the worker's inference holds the iGPU right
        # now, and guessing wrong is the abort this policy exists to prevent. What it
        # decodes -- one debug frame, a playback remux -- is cheap in software.
        return "the iGPU belongs to the analysis worker; the web process decodes in software"
    if roles.is_cpu_assist():
        # The same reasoning: the main worker's inference may hold the iGPU at any moment.
        return "the CPU assist worker leaves the iGPU to the main worker"

    try:
        # Local import: the AI package imports this module for the media slot, so keeping
        # the dependency inside the call avoids a cycle at import time.
        from app.ai.openvino_session import gpu_inference_engaged

        if gpu_inference_engaged():
            return "inference is running on the Intel iGPU, which cannot also decode"
    except Exception as exc:  # pragma: no cover - diagnostics only
        log.debug("could not resolve the inference device", error=str(exc))
    return None


def select_hwaccel(preference: str, codec: str | None) -> tuple[list[str], str]:
    """Choose input-side hardware acceleration flags.

    Returns ``(args, label)`` where the label is what the UI displays as the decoder in
    use. Default callers inherit the configured decoder, including thumbnails that do
    not pass an explicit preference. Falls back to software whenever the requested path
    is unavailable or the iGPU is committed to inference.
    """
    if preference == "auto":
        from app.core.settings_service import get_settings_service

        try:
            settings = get_settings_service()
        except RuntimeError:
            # Standalone media tools do not initialise the application settings service.
            pass
        else:
            preference = (
                str(settings.get_nowait("processing.decoder_preference"))
                if settings.get_nowait("processing.hardware_acceleration")
                else "cpu"
            )
    if preference == "cpu":
        return [], "software"

    if software_decode_reason() is not None:
        return [], "software"

    hw = detect_hardware()
    if preference in ("auto", "vaapi", "qsv"):
        if hw.vaapi_available and hw.vaapi_device:
            if codec and hw.vaapi_decode_codecs and codec not in hw.vaapi_decode_codecs:
                return [], "software"
            # Require hardware surfaces here and download them in build_filter_chain.
            # Requesting nv12 directly permits FFmpeg to silently decode in software,
            # which previously made a CPU frame count as proof that VAAPI worked.
            return (
                [
                    "-hwaccel",
                    "vaapi",
                    "-vaapi_device",
                    hw.vaapi_device,
                    "-hwaccel_output_format",
                    "vaapi",
                ],
                "vaapi",
            )
    return [], "software"


@dataclass(slots=True)
class Crop:
    """Pixel crop applied inside the filter graph."""

    x: int
    y: int
    width: int
    height: int

    def to_filter(self) -> str:
        return f"crop={self.width}:{self.height}:{self.x}:{self.y}"


def build_filter_chain(
    *,
    fps: float | None = None,
    preserve_final_frame: bool = False,
    crop: Crop | None = None,
    scale: tuple[int, int] | None = None,
    hwaccel_label: str = "software",
    pix_fmt: str = "bgr24",
) -> str:
    filters: list[str] = []
    # This must match select_hwaccel's vaapi output: hwdownload only accepts hardware
    # surfaces. The old nv12 decoder output plus hwdownload was invalid; vaapi output
    # plus hwdownload is deliberate, so an implicit CPU fallback fails before any frame
    # can be labelled hardware-decoded. iter_frames then retries with a software graph.
    if hwaccel_label == "vaapi":
        filters.extend(("hwdownload", "format=nv12"))
    if fps:
        # A sparse replay must retain a selected view in the last partial interval.
        # Default end rounding can omit t=9 from a 9.28-second clip at 1 fps, even
        # though the earlier 4 fps detection pass included it. Do not pad past EOF.
        ending = ":eof_action=pass" if preserve_final_frame else ""
        filters.append(f"fps={fps:g}{ending}")
    if crop:
        filters.append(crop.to_filter())
    if scale:
        filters.append(f"scale={scale[0]}:{scale[1]}")
    filters.append(f"format={pix_fmt}")
    return ",".join(filters)


async def _decode_frames(
    path: Path | str,
    *,
    fps: float | None = None,
    preserve_final_frame: bool = False,
    crop: Crop | None = None,
    scale: tuple[int, int] | None = None,
    frame_size: tuple[int, int] | None = None,
    start: float | None = None,
    duration: float | None = None,
    hwaccel: str = "auto",
    codec: str | None = None,
    grayscale: bool = False,
    timeout: float = DEFAULT_DECODE_TIMEOUT,
    on_decoder: Callable[[str], None] | None = None,
) -> AsyncIterator[tuple[float, np.ndarray]]:
    """One decode attempt. Callers should use :func:`iter_frames`, which adds fallback."""
    hw_args, label = select_hwaccel(hwaccel, codec)
    if on_decoder:
        on_decoder(label)
    pix_fmt = "gray" if grayscale else "bgr24"
    channels = 1 if grayscale else 3

    # Frame geometry has to be known up front to slice the raw stream, so resolve it
    # from the crop/scale that will actually be applied.
    if scale:
        width, height = scale
    elif crop:
        width, height = crop.width, crop.height
    elif frame_size:
        width, height = frame_size
    else:
        info = await probe(path)
        if not info.width or not info.height:
            raise DecodeError(f"cannot determine frame size for {Path(path).name}")
        width, height = info.width, info.height

    chain = build_filter_chain(
        fps=fps,
        preserve_final_frame=preserve_final_frame,
        crop=crop,
        scale=scale,
        hwaccel_label=label,
        pix_fmt=pix_fmt,
    )

    threads = native_thread_budget()
    cmd = [
        ffmpeg_path(),
        "-hide_banner",
        "-v",
        "level+verbose" if label != "software" else "error",
        "-nostats",
        "-nostdin",
        # FFmpeg otherwise creates one filter thread per available CPU for every worker.
        # With two jobs this host had forty runnable filter threads before OpenCV or ONNX
        # Runtime did any work of their own.
        "-filter_threads",
        str(threads),
    ]
    if start:
        # Before -i so the seek is done by demuxing rather than decode-and-discard.
        cmd += ["-ss", f"{start:g}"]
    cmd += hw_args
    # This is an input codec option here, so software fallback cannot quietly create a
    # full-machine decoder pool after VAAPI gives up.
    cmd += ["-threads", str(threads), "-i", str(path)]
    if duration:
        cmd += ["-t", f"{duration:g}"]
    cmd += ["-map", "0:v:0", "-vf", chain, "-f", "rawvideo", "-pix_fmt", pix_fmt, "pipe:1"]

    frame_bytes = width * height * channels
    proc = await _spawn_media(
        cmd,
        settle=label != "software",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None
    child = _register_child(proc, Path(path).name, gated=label != "software")

    stderr_chunks: deque[bytes] = deque(maxlen=64)

    async def _drain_stderr() -> None:
        # Left unread, a decoder that logs heavily on damaged files fills the pipe
        # buffer and deadlocks the process we are reading frames from.
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(8192):
            stderr_chunks.append(chunk)

    drainer = asyncio.create_task(_drain_stderr())
    index = 0
    step = 1.0 / fps if fps else None
    base = start or 0.0
    #: Whether ffmpeg ended the stream itself, as opposed to the consumer walking away.
    #: The distinction is the whole reason this decode can be closed safely: on a clean end
    #: the process is already exiting and only needs reaping, while an abandoned generator
    #: leaves a live child that has to be killed *and waited for* before the slot is free.
    finished = False

    try:
        while True:
            try:
                buf = await asyncio.wait_for(proc.stdout.readexactly(frame_bytes), timeout=timeout)
            except asyncio.IncompleteReadError:
                finished = True
                break
            except TimeoutError:
                raise DecodeError(
                    f"decode of {Path(path).name} stalled for {timeout:.0f}s"
                ) from None

            frame = np.frombuffer(buf, dtype=np.uint8)
            frame = frame.reshape((height, width) if grayscale else (height, width, channels))
            offset = base + (index * step if step else 0.0)
            yield offset, frame
            index += 1
    finally:
        # Drain first on a clean end: ffmpeg has closed stdout, so its stderr is complete
        # and this is the only chance to read the diagnostics the caller reports. On an
        # abandoned generator the child is still writing, so cancel instead of hanging.
        if finished:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(drainer, timeout=PROCESS_EXIT_GRACE_S)
        if not drainer.done():
            drainer.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await drainer
        await _close_child(proc, child, graceful=finished)

    stderr = _decode_error_diagnostics(b"".join(stderr_chunks).decode("utf-8", "replace"))
    if index == 0:
        raise DecodeError(
            f"no frames decoded from {Path(path).name}",
            stderr=stderr[-2000:],
            returncode=proc.returncode,
        )
    if stderr.strip():
        # Damaged-but-partially-readable files are normal here; the frames already
        # yielded are still usable, so this is a warning rather than a failure.
        log.debug("decoder reported errors", file=Path(path).name, stderr=stderr[-500:])


async def iter_frames(
    path: Path | str,
    *,
    fps: float | None = None,
    preserve_final_frame: bool = False,
    crop: Crop | None = None,
    scale: tuple[int, int] | None = None,
    frame_size: tuple[int, int] | None = None,
    start: float | None = None,
    duration: float | None = None,
    hwaccel: str = "auto",
    codec: str | None = None,
    grayscale: bool = False,
    timeout: float = DEFAULT_DECODE_TIMEOUT,
    on_decoder: Callable[[str], None] | None = None,
) -> AsyncIterator[tuple[float, np.ndarray]]:
    """Yield ``(offset_seconds, frame)`` decoded from *path*, falling back to software.

    Crop and scale are applied in the filter graph, so only the pixels actually wanted
    cross the pipe. The offset is derived from the output frame index and the requested
    rate, which is exact because ``fps=`` resamples to a constant rate.

    A hardware decode that fails is retried in software. Acceleration depends on the
    driver, the codec and the specific file, and a stage that silently yields nothing is
    far worse than one that runs slower -- a misconfigured filter graph once produced zero
    telemetry across an entire library while every other stage reported success.
    """
    kwargs = {
        "fps": fps,
        "preserve_final_frame": preserve_final_frame,
        "crop": crop,
        "scale": scale,
        "frame_size": frame_size,
        "start": start,
        "duration": duration,
        "codec": codec,
        "grayscale": grayscale,
        "timeout": timeout,
    }
    # Resolve geometry before entering the VAAPI slot. `_decode_frames` can do this itself,
    # but probe now intentionally shares that slot; asking for it from inside the locked
    # decoder would deadlock on a cold probe cache after restart.
    if scale is None and crop is None and frame_size is None:
        info = await probe(path)
        if not info.width or not info.height:
            raise DecodeError(f"cannot determine frame size for {Path(path).name}")
        kwargs["frame_size"] = (info.width, info.height)
    _, label = select_hwaccel(hwaccel, codec)

    # A file that already refused to decode on the GPU will refuse again. Without this,
    # every stage that reads it pays a failed ffmpeg launch first, and a damaged file is
    # read several times per run -- one clip produced eight identical "hardware decode
    # failed" warnings in twenty seconds, each one a process spawned to learn something
    # already known.
    if label != "software" and str(path) in _hwaccel_refused:
        hwaccel, label = "cpu", "software"
    # Resolved once, and the decision carried down.
    #
    # `_decode_frames` calls `select_hwaccel` again for itself, and that second answer is
    # what builds the command line -- while the first answer, above, is what decides
    # whether the media gate is held at all. They consult live state (`software_decode_reason`
    # reads the gate's health), so they can disagree: resolve to "software" here while the
    # slot is unhealthy, have a straggling child exit and clear that flag, and the second
    # call resolves to VAAPI and opens a hardware reader with no slot held -- exactly what
    # the gate exists to prevent. Pinning the preference to "cpu" short-circuits the second
    # call, so it can only ever agree with this one.
    if label == "software":
        hwaccel = "cpu"
    if on_decoder:
        on_decoder(label)

    failure: FFmpegError | None = None
    for attempt in range(3):
        yielded = 0
        actual_label = label

        def launched_decoder(decoder: str) -> None:
            nonlocal actual_label
            actual_label = decoder
            if decoder != label and on_decoder:
                on_decoder(decoder)

        try:
            guard = _vaapi_decode_lock() if label == "vaapi" else contextlib.nullcontext()
            waited_for_decoder = label == "vaapi" and guard.locked()
            if waited_for_decoder:
                log.info(
                    "waiting for the shared VAAPI decoder",
                    file=Path(path).name,
                    decoder=label,
                )
                if on_decoder:
                    on_decoder("vaapi-waiting")
            # Keep the slot for the life of ffmpeg, not merely process startup. On this
            # Intel driver a second session can initialise only after the first reader has
            # closed; releasing after its first frame still sends the other worker to CPU.
            async with guard:
                if waited_for_decoder and on_decoder:
                    on_decoder(label)
                # `aclosing` is what makes the slot safe to release, and it is not
                # decoration. A consumer that stops early -- ``extract_frame`` taking one
                # frame, the plates stage breaking out of its seek -- *abandons* this inner
                # generator rather than closing it, because `async for` does not close what
                # it iterates. Its ``finally``, which is what kills ffmpeg, then runs
                # whenever the event loop's asyncgen hook gets round to it: after the
                # ``async with`` below has already handed the iGPU to OpenVINO. Closing it
                # here puts the child's death back inside the critical section where the
                # rest of this function assumes it always was.
                async with contextlib.aclosing(
                    _decode_frames(path, hwaccel=hwaccel, on_decoder=launched_decoder, **kwargs)
                ) as frames:
                    async for item in frames:
                        yielded += 1
                        if yielded == 1 and actual_label != "software":
                            # This file and this GPU demonstrably work together. Remember it.
                            _remember_hwaccel_success(path)
                        yield item
            return
        except FFmpegError as exc:
            # Retrying is only safe before anything reached the caller; mid-stream the
            # consumer has already seen frames and would receive them twice.
            if actual_label == "software" or yielded:
                raise
            if is_empty_window(exc):
                # ffmpeg ran to completion and simply found nothing in the window asked for.
                # That is a fact about the window, not about the GPU, and software decode
                # would find exactly the same nothing.
                raise
            if _is_transient_hwaccel_failure(exc) and attempt < 2:
                log.info(
                    "hardware decoder was busy; retrying before software fallback",
                    file=Path(path).name,
                    decoder=label,
                    attempt=attempt + 1,
                )
                await asyncio.sleep(0.25 * (attempt + 1))
                continue
            failure = exc
            break

    assert failure is not None
    transient_failure = _is_transient_hwaccel_failure(failure)
    if str(path) in _hwaccel_proven:
        # A short seek may fail inside a damaged GOP even after a successful full-file
        # hardware pass. Fall back for this window only; do not condemn the whole file.
        log.debug(
            "a hardware decode failed on a file that has already decoded on hardware",
            file=Path(path).name,
            decoder=label,
            error=str(failure),
            start=kwargs.get("start"),
            duration=kwargs.get("duration"),
        )
    elif not transient_failure:
        _remember_hwaccel_failure(path)
        log.warning(
            "hardware decode failed; using software for this file from now on",
            file=Path(path).name,
            decoder=label,
            error=str(failure),
            returncode=getattr(failure, "returncode", None),
            stderr=(getattr(failure, "stderr", "") or "")[-400:],
        )
    else:
        # A busy device says nothing about this file. Falling back keeps the current stage
        # moving, but the next stage should try the iGPU again once the contending reader
        # has finished instead of inheriting a permanent software-only verdict.
        log.warning(
            "hardware decoder remained busy; using software for this stage",
            file=Path(path).name,
            decoder=label,
            error=str(failure),
            returncode=getattr(failure, "returncode", None),
            stderr=(getattr(failure, "stderr", "") or "")[-400:],
        )

    if on_decoder:
        on_decoder("software")
    async with contextlib.aclosing(_decode_frames(path, hwaccel="cpu", **kwargs)) as frames:
        async for item in frames:
            yield item


#: Words that mean the decoder or the device gave up, as opposed to an empty window.
_HWACCEL_STDERR_MARKERS = (
    "vaapi",
    "qsv",
    "cuda",
    "nvdec",
    "hwaccel",
    "hardware",
    "device",
    "drm",
    "/dev/dri",
)

_TRANSIENT_HWACCEL_MARKERS = (
    "hw busy",
    "device busy",
    "resource temporarily unavailable",
    "failed to sync surface",
    "hwaccel initialisation returned error",
)


_UNSUPPORTED_HWACCEL_MARKERS = ("not supported for hardware decode", "unsupported profile")


def _decode_error_diagnostics(stderr: str) -> str:
    """Keep errors and the verbose profile rejection, without benign VAAPI setup logs.

    FFmpeg reports profile support at verbose level, then emits only a generic error.
    Keeping unrelated verbose device messages would misclassify a clean empty seek as a
    hardware failure in is_empty_window. Input capture is bounded to 512 KiB.
    """
    lines = [
        line
        for line in stderr.splitlines()
        if any(marker in line.lower() for marker in _UNSUPPORTED_HWACCEL_MARKERS)
        or not any(
            f"[{level}]" in line for level in ("warning", "info", "verbose", "debug", "trace")
        )
    ]
    tail = "\n".join(lines)[-1600:]
    profile = next(
        (
            line
            for line in lines
            if any(marker in line.lower() for marker in _UNSUPPORTED_HWACCEL_MARKERS)
        ),
        "",
    )
    return (profile[:350] + "\n" + tail) if profile and profile not in tail else tail


def _is_transient_hwaccel_failure(exc: FFmpegError) -> bool:
    stderr = (getattr(exc, "stderr", "") or "").lower()
    if any(marker in stderr for marker in _UNSUPPORTED_HWACCEL_MARKERS):
        # FFmpeg follows its permanent profile rejection with the generic initialisation
        # error below. Repeating that stream cannot make the profile supported.
        return False
    return any(marker in stderr for marker in _TRANSIENT_HWACCEL_MARKERS)


def is_infrastructure_failure(exc: FFmpegError) -> bool:
    """True when a media failure was the machine's fault rather than the file's.

    The distinction is not academic. A negative return code means the tool was killed by a
    signal, and ``-6`` is the SIGABRT this deployment's FFmpeg raises from inside the Intel
    media stack -- on valid footage, while the driver is unwell. Treating that as evidence
    about the bytes is how one recording in this library was classified unusable, hidden,
    and thereby removed from the queue's own candidate set: ``claim_next`` skips ignored
    recordings, so nothing would ever have looked at it again.
    """
    returncode = getattr(exc, "returncode", None)
    if returncode is not None and returncode < 0:
        return True
    if _is_transient_hwaccel_failure(exc):
        return True
    if "timed out after" in str(exc):
        return True
    return media_gate_unhealthy() is not None


def is_empty_window(exc: FFmpegError) -> bool:
    """True when ffmpeg exited cleanly having decoded nothing.

    The distinction matters because both cases arrive as the same exception. A returncode
    of zero means ffmpeg was satisfied: it opened the file, applied the filter graph and
    reached the end of the requested range without producing a frame. The stderr check is
    belt and braces for a driver that complains loudly and still exits zero.
    """
    if not isinstance(exc, DecodeError) or exc.returncode != 0:
        return False
    lowered = exc.stderr.lower()
    return not any(marker in lowered for marker in _HWACCEL_STDERR_MARKERS)


def _remember_hwaccel_success(path: Path | str) -> None:
    """Note that this file has decoded on hardware, so a later failure is not the GPU."""
    key = str(path)
    if key in _hwaccel_proven:
        return
    _hwaccel_proven.add(key)
    while len(_hwaccel_proven) > _HWACCEL_PROVEN_MAX:
        _hwaccel_proven.pop()


def _remember_hwaccel_failure(path: Path | str) -> None:
    """Note that this file cannot be hardware decoded.

    Bounded, and oldest-out: the set exists to stop a damaged file being retried within a
    run, not to be an authoritative record. Losing an entry costs one wasted attempt, and
    a restart clearing it is correct -- a driver or firmware change is exactly the kind of
    thing that would make hardware decode start working again.
    """
    key = str(path)
    _hwaccel_refused.add(key)
    while len(_hwaccel_refused) > _HWACCEL_REFUSED_MAX:
        _hwaccel_refused.pop()


async def extract_frame(
    path: Path | str,
    t: float,
    *,
    hwaccel: str = "auto",
    codec: str | None = None,
    on_error: Callable[[FFmpegError], None] | None = None,
) -> np.ndarray | None:
    """Single BGR frame at *t*, or None when it cannot be decoded.

    ``on_error`` receives the failure rather than only the absence of a frame. The caller
    that chooses a thumbnail needs the difference: a file whose every offset decodes to
    nothing is damaged, whereas a file whose decodes were killed by an aborting media stack
    is fine and the *machine* is not. Without that distinction one driver crash marked a
    perfectly good recording unusable and hid it from the library.
    """
    try:
        # Closed explicitly rather than abandoned: this returns from inside the loop, and
        # the generator holds the Intel media slot until it is finalised.
        async with contextlib.aclosing(
            iter_frames(path, start=t, duration=0.5, fps=None, hwaccel=hwaccel, codec=codec)
        ) as frames:
            async for _, frame in frames:
                return frame
    except (DecodeError, FFmpegError) as exc:
        log.debug("frame extraction failed", file=Path(path).name, t=t, error=str(exc))
        if on_error is not None:
            on_error(exc)
    return None


async def write_thumbnail(
    path: Path | str,
    out: Path,
    *,
    t: float = 1.0,
    width: int = 480,
    quality: int = 80,
    hwaccel: str = "auto",
) -> bool:
    """Write a JPEG thumbnail. Returns False rather than raising on unreadable input."""
    out.parent.mkdir(parents=True, exist_ok=True)
    hw_args, label = select_hwaccel(hwaccel, None)
    if str(path) in _hwaccel_refused:
        hw_args, label = [], "software"
    attempts = [(hw_args, label)]
    if label != "software":
        attempts.append(([], "software"))
    try:
        executable = ffmpeg_path()
    except FFmpegError:
        return False
    for args, decoder in attempts:
        with tempfile.NamedTemporaryFile(
            dir=out.parent, prefix=f".{out.stem}-", suffix=out.suffix, delete=False
        ) as temporary:
            staged = Path(temporary.name)
        chain = build_filter_chain(scale=(width, -2), hwaccel_label=decoder, pix_fmt="yuvj420p")
        cmd = [
            executable,
            "-hide_banner",
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            f"{t:g}",
            *args,
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            chain,
            "-q:v",
            str(max(2, min(31, int(31 - (quality / 100) * 29)))),
            str(staged),
        ]
        try:
            try:
                code, _, err = await _run(cmd, DEFAULT_PROBE_TIMEOUT)
            except FFmpegError as exc:
                log.debug("thumbnail decode failed", file=Path(path).name, error=str(exc))
            else:
                if code == 0 and staged.exists() and staged.stat().st_size > 0:
                    staged.replace(out)
                    return True
                log.debug("thumbnail failed", file=Path(path).name, stderr=err.decode()[-300:])
        finally:
            with contextlib.suppress(OSError):
                staged.unlink()
    return False
