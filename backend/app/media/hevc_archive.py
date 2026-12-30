"""One idle-only archive worker for new and historical completed recordings.

The decision is made on the untouched original. No SQL transaction spans a
transcode or a media read. A persistent intent row and the pinned original bridge
the two independent commit points (rename on the share and database commit).
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.openvino_session import gpu_backend_disabled, gpu_context_failed
from app.core import roles
from app.core.backup_priority import _transfers_active
from app.core.logging import get_logger
from app.core.paths import PathTraversalError, forget_tree_measurements, safe_join
from app.core.settings_service import get_settings_service
from app.db.models import (
    HevcArchive,
    JobState,
    ProcessingJob,
    Recording,
    RecordingState,
    StageState,
    utcnow,
)
from app.db.session import session_scope
from app.hardware.ffmpeg import intel_media_lock, probe, run_archive_encoder
from app.media import hevc_store as store
from app.media.hevc_codec import CodecRejected, CodecReport, transcode
from app.retention.idle import spared_condition
from app.retention.safety import evaluate_safety
from app.scanner.fingerprint import fingerprint_file
from app.workers import queue

log = get_logger(__name__)
ACTIVE = ("encoding", "publishing", "finalizing")
CRF = 27
MIN_SAVINGS = 0.10
MIN_SSIM = 0.97
_gpu_retry_at = 0.0
BETWEEN_CLIPS_S = 1
ETA_WINDOW = 64


def _enabled() -> bool:
    return bool(get_settings_service().get_nowait("storage.hevc_enabled", False))


def _busy() -> bool:
    return _transfers_active() or queue.is_paused() or not _enabled()


def _analysis_jobs():
    return ProcessingJob.state.in_((JobState.QUEUED, JobState.RUNNING))


def _analysis_pending():
    # Ignored recordings can retain queued retries that claim_next will never
    # take. They must not stall unrelated clips. A running job still owns its
    # resources even if the recording was hidden after the claim.
    return select(
        exists().where(
            _analysis_jobs(),
            (ProcessingJob.state == JobState.RUNNING) | queue.visible_job(),
        )
    )


def _safe_row():
    return and_(
        spared_condition(),
        Recording.ignored.is_(False),
        Recording.state == RecordingState.COMPLETED,
        Recording.processed_at.is_not(None),
        Recording.file_missing.is_(False),
        Recording.deleted_at.is_(None),
        Recording.metadata_state == StageState.DONE,
        Recording.telemetry_state.in_((StageState.DONE, StageState.SKIPPED)),
        Recording.detection_state.in_((StageState.DONE, StageState.SKIPPED)),
        Recording.plate_state.in_((StageState.DONE, StageState.SKIPPED)),
        ~exists().where(ProcessingJob.recording_id == Recording.id, _analysis_jobs()),
    )


def _source():
    return and_(
        _safe_row(),
        Recording.video_codec == "h264",
        Recording.filename.endswith(".ts"),
        Recording.fingerprint.is_not(None),
        Recording.size_bytes > 0,
        Recording.size_bytes == Recording.fingerprint_size_bytes,
        Recording.mtime_ns == Recording.fingerprint_mtime_ns,
    )


def _eligible():
    return and_(
        _source(),
        ~exists().where(
            HevcArchive.recording_id == Recording.id,
            (HevcArchive.source_fingerprint == Recording.fingerprint)
            | HevcArchive.state.in_(ACTIVE),
        ),
    )


def _eta(recent: list[dict], active: dict | None, remaining: int, now_s: float) -> dict:
    """Estimate uninterrupted work, including verification, skips and normal pacing."""
    encoder = (active or {}).get("encoder")
    timings = []
    for row in recent:
        elapsed = row.get("elapsed_s")
        method = row.get("encoder")
        if method not in ("hevc_vaapi", "libx265"):
            continue
        if not isinstance(elapsed, (int, float)) or not 0 < elapsed <= 7200:
            continue
        encoder = encoder or method
        if method == encoder:
            timings.append(elapsed)
    seconds = None
    if not remaining and active is None:
        seconds = 0
    elif len(timings) >= 3:
        mean = sum(timings) / len(timings)
        pending = remaining * (mean + BETWEEN_CLIPS_S)
        if active is not None:
            started = active.get("started_unix_s")
            spent = max(0, now_s - started) if isinstance(started, (float, int)) else 0
            pending += max(1, mean - spent)
        seconds = math.ceil(pending)
    return {"eta_seconds": seconds, "eta_samples": len(timings), "eta_encoder": encoder}


async def status(session: AsyncSession) -> dict:
    rows = (
        await session.execute(
            select(
                HevcArchive.state,
                func.count(),
                func.sum(HevcArchive.source_bytes - HevcArchive.output_bytes),
            ).group_by(HevcArchive.state)
        )
    ).all()
    counts = {state: count for state, count, _ in rows}
    encoder = HevcArchive.evidence["encoder"].as_string()
    remaining = await session.scalar(select(func.count(Recording.id)).where(_eligible()))
    active = await session.scalar(
        select(HevcArchive.evidence).where(HevcArchive.state.in_(ACTIVE)).limit(1)
    )
    recent = await session.scalars(
        select(HevcArchive.evidence)
        .where(HevcArchive.state.in_(("completed", "skipped")))
        .order_by(HevcArchive.updated_at.desc())
        .limit(ETA_WINDOW)
    )
    return {
        **_eta(list(recent), active, remaining, time.time()),
        "enabled": _enabled(),
        "paused": queue.is_paused(),
        "backup_active": _transfers_active(),
        "analysis_active": bool(await session.scalar(_analysis_pending())),
        "eligible": remaining,
        "running": sum(counts.get(s, 0) for s in ACTIVE),
        "encoder": (active or {}).get("encoder"),
        "intel_completed": await session.scalar(
            select(func.count(HevcArchive.recording_id)).where(
                HevcArchive.state == "completed", encoder == "hevc_vaapi"
            )
        ),
        "completed": counts.get("completed", 0),
        "skipped": counts.get("skipped", 0),
        "errors": counts.get("error", 0),
        "saved_bytes": sum(int(saved or 0) for state, _, saved in rows if state == "completed"),
        "last_reason": await session.scalar(
            select(HevcArchive.detail)
            .where(HevcArchive.detail.is_not(None))
            .order_by(HevcArchive.updated_at.desc())
            .limit(1)
        ),
    }


async def _analysis_active() -> bool:
    async with session_scope() as session:
        return bool(await session.scalar(_analysis_pending()))


def _resolve(root: Path, row: Recording) -> Path:
    path = safe_join(root, row.rel_path)
    if path != root.resolve() / row.rel_path or path.name != row.filename:
        raise OSError("refusing a redirected archive path")
    return path


def _check_source(source: Path, expected: tuple[int, int]) -> str:
    if store.locked(source):
        raise CodecRejected("camera_locked")
    if store.archiving(source) or store.archive_identity(source) is not None:
        raise CodecRejected("existing_archive_marker")
    if store.identity(source) != expected or source.lstat().st_nlink != 1:
        raise CodecRejected("source_changed")
    if shutil.disk_usage(source.parent).free < expected[0] + 1024**3:
        raise OSError("insufficient free space")
    return store.digest(source)


async def _set_state(job: HevcArchive, state: str, detail: str | None = None) -> None:
    job.state = state
    job.updated_at = utcnow()
    job.detail = detail
    if state in ("completed", "skipped") and (started := job.evidence.get("started_unix_s")):
        job.evidence = {**job.evidence, "elapsed_s": job.updated_at.timestamp() - started}
    async with session_scope() as session:
        await session.merge(job)


def _same_source(rec: Recording):
    return and_(
        _source(),
        Recording.id == rec.id,
        Recording.rel_path == rec.rel_path,
        Recording.fingerprint == rec.fingerprint,
        Recording.size_bytes == rec.size_bytes,
        Recording.mtime_ns == rec.mtime_ns,
    )


class Changed(Exception):
    """Leave a changed or no-longer-eligible source alone."""


async def _permitted(rec: Recording) -> bool:
    async with session_scope() as session:
        return bool(await session.scalar(select(Recording.id).where(_same_source(rec))))


def _verify_committed(swap: store.Swap, job: HevcArchive) -> tuple[int, int, int]:
    proof = job.evidence
    expected = (job.source_bytes, int(proof["output_bytes"]), int(proof["mtime_ns"]))
    if store.archiving(swap.path):
        if (
            store.identity(swap.backup)[0] != job.source_bytes
            or store.digest(swap.backup) != proof["source_hash"]
        ):
            raise OSError("pinned source needs review")
    elif store.archive_identity(swap.path) != expected:
        raise OSError("no original or receipt")
    if store.digest(swap.path) != proof["output_hash"]:
        raise OSError("replacement changed after commit")
    return expected


async def _finish(swap: store.Swap, job: HevcArchive) -> None:
    # Keep the pinned original on any post-commit uncertainty. No conflicting
    # recording, newly protected clip or failed read can authorize its release.
    expected = await asyncio.to_thread(_verify_committed, swap, job)
    async with session_scope() as session:
        valid = await session.scalar(
            select(Recording.id).where(
                Recording.id == job.recording_id,
                _safe_row(),
                Recording.video_codec == "hevc",
                Recording.rel_path == job.evidence["path"],
                Recording.fingerprint == job.evidence["output_fingerprint"],
                Recording.size_bytes == job.output_bytes,
                Recording.mtime_ns == job.evidence["mtime_ns"],
            )
        )
    if _busy():
        raise Changed
    if not valid or await asyncio.to_thread(store.locked, swap.path):
        await _set_state(job, "error", "original_retained")
        return

    def release():
        with store.publication_lock(swap.path):
            if _busy():
                raise Changed
            swap.finish(expected)

    await asyncio.to_thread(release)
    await _set_state(job, "completed")
    forget_tree_measurements()


async def _recover(job: HevcArchive, root: Path, rec: Recording) -> None:
    if job.evidence["path"] != rec.rel_path or job.evidence["root"] != str(root):
        raise OSError("archive location changed")
    swap = store.Swap(await asyncio.to_thread(_resolve, root, rec), job.evidence["token"])
    if job.state == "finalizing":
        # Time spent offline is not encoder time.
        job.evidence.pop("started_unix_s", None)
        await _finish(swap, job)
        return

    def restore():
        with store.publication_lock(swap.path):
            if job.state == "publishing":
                swap.rollback(job.evidence["source_hash"], job.evidence["output_hash"])
            else:
                swap.discard()

    await asyncio.to_thread(restore)
    async with session_scope() as session:
        await session.delete(await session.merge(job))


def _hardware_enabled() -> bool:
    return (
        roles.runs_analysis()
        and not roles.is_cpu_assist()
        # The analysis preference governs decoding only. A Q30 can require
        # software decode and still use the idle Intel video encoder.
        and bool(get_settings_service().get_nowait("storage.hevc_intel"))
        and not gpu_context_failed()
        and gpu_backend_disabled() is None
    )


def _intel_device() -> str | None:
    # Reuse the main worker's completed probe. VAAPI decode capability alone
    # doesn't guarantee an HEVC encoder, so the first real encode can fall back.
    from app.workers.runtime import hardware_snapshot

    if time.monotonic() < _gpu_retry_at or not _hardware_enabled():
        return None
    hw = hardware_snapshot() or {}
    decode = hw.get("decode", {})
    if hw.get("gpu", {}).get("vendor") != "Intel" or not decode.get("vaapi_available"):
        return None
    device = decode.get("vaapi_device")
    if not device or not intel_media_lock().gpu_safe():
        return None
    return device


async def _intel_attempt(
    swap: store.Swap, device: str, qp: int, interrupted: Callable[[], bool], *, high_effort: bool
) -> CodecReport:
    from app.workers.worker import get_worker_pool

    loop = asyncio.get_running_loop()
    stop = threading.Event()

    def cancelled() -> bool:
        return stop.is_set() or interrupted()

    def preempt() -> bool:
        # Called on the worker event loop, including inside the child launch slot.
        return cancelled() or bool(get_worker_pool().current_jobs()) or not _hardware_enabled()

    async def launch(cmd: list[str], stream: BinaryIO) -> None:
        if preempt() or await _analysis_active():
            raise RuntimeError("cancelled")
        if nice := shutil.which("nice"):
            cmd = [nice, "-n", "10", *cmd]
        await run_archive_encoder(cmd, stream, preempt)

    def run_gpu(cmd: list[str], stream: BinaryIO) -> None:
        # The codec owns the exclusive output descriptor on its thread. Keep it
        # open until the shared media gate has stopped and reaped the child.
        asyncio.run_coroutine_threadsafe(launch(cmd, stream), loop).result()

    task = asyncio.create_task(
        asyncio.to_thread(
            transcode,
            swap.path,
            swap.target,
            vaapi_device=device,
            qp=qp,
            high_effort=high_effort,
            run_gpu=run_gpu,
            min_ssim=MIN_SSIM,
            min_savings=MIN_SAVINGS,
            cancel=cancelled,
        )
    )
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.5)
            if not task.done() and (preempt() or await _analysis_active()):
                stop.set()
                break
        return await asyncio.shield(task)
    finally:
        # A cancelled to_thread await cannot kill its thread. Drain it before
        # another worker is allowed to recover this recording.
        stop.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)


async def _encode(
    job: HevcArchive, swap: store.Swap, interrupted: Callable[[], bool], device: str | None
) -> CodecReport:
    global _gpu_retry_at
    if device:
        # A second, slower prediction mode fits some high-motion fronts without
        # sacrificing detail. A smaller QP also helps if quality was the issue.
        qp = job.evidence["qp"]
        for attempt in range(2):
            try:
                return await _intel_attempt(
                    swap, device, qp, interrupted, high_effort=bool(attempt)
                )
            except CodecRejected as exc:
                if exc.reason in ("size_savings", "quality"):
                    if attempt:
                        raise
                    if exc.reason == "quality":
                        qp -= 1
                    job.evidence = {**job.evidence, "qp": qp, "high_effort": True}
                    await _set_state(job, "encoding")
                    continue
                if exc.reason not in (
                    "video_layout",
                    "video_timing",
                    "audio_mismatch",
                    "frame_count",
                    "invalid_output",
                ):
                    raise
                # Unsupported stream layout on this driver. Try the same checks
                # with the software encoder and the untouched source.
                break
            except RuntimeError as exc:
                if str(exc) not in ("gpu_unavailable", "ffmpeg_failed", "ffmpeg_timeout"):
                    raise
                if str(exc) != "gpu_unavailable":
                    _gpu_retry_at = time.monotonic() + 600
                log.warning("HEVC hardware encode unavailable", reason=str(exc))
                break
        if interrupted() or await _analysis_active():
            raise Changed
        job.evidence.pop("qp", None)
        job.evidence.pop("high_effort", None)
        job.evidence = {**job.evidence, "encoder": "libx265", "crf": CRF}
        await _set_state(job, "encoding")
    return await asyncio.to_thread(
        transcode,
        swap.path,
        swap.target,
        crf=CRF,
        min_ssim=MIN_SSIM,
        min_savings=MIN_SAVINGS,
        cancel=interrupted,
    )


async def _convert(
    rec: Recording, job: HevcArchive, swap: store.Swap, cancel: threading.Event
) -> None:
    src = swap.path
    device = _intel_device()
    policy = {"encoder": "hevc_vaapi", "qp": 28} if device else {"encoder": "libx265", "crf": CRF}
    job.evidence = {**job.evidence, **policy}
    await _set_state(job, "encoding")
    sample = int(get_settings_service().get_nowait("scanner.fingerprint_bytes"))
    original = (rec.size_bytes, rec.mtime_ns)
    source_hash = await asyncio.to_thread(_check_source, src, original)
    if await fingerprint_file(src, sample) != rec.fingerprint:
        raise CodecRejected("source_fingerprint_changed")

    def interrupted() -> bool:
        return cancel.is_set() or _busy()

    report = await _encode(job, swap, interrupted, device)
    meta = await probe(swap.target)
    if (
        meta.video_codec != "hevc"
        or meta.truncated
        or meta.size_bytes != report.output_bytes
        or (meta.width, meta.height) != (report.width, report.height)
    ):
        raise CodecRejected("probe_mismatch")

    def evidence():
        if store.digest(src) != source_hash:
            raise Changed
        # The archive must not become more readable than its original.
        os.chmod(swap.target, src.stat().st_mode & 0o777)
        return store.identity(swap.target), store.digest(swap.target)

    encoded, output_hash = await asyncio.to_thread(evidence)
    fp = await fingerprint_file(swap.target, sample)
    if (
        interrupted()
        or await _analysis_active()
        or not await _permitted(rec)
        or str(await get_settings_service().footage_dir()) != job.evidence["root"]
    ):
        raise Changed
    job.output_bytes = report.output_bytes
    job.evidence = {
        **job.evidence,
        **asdict(report),
        "source_hash": source_hash,
        "output_hash": output_hash,
        "output_fingerprint": fp,
        "mtime_ns": encoded[1],
    }
    await _set_state(job, "publishing")

    def publish():
        with store.publication_lock(src):
            if interrupted():
                raise Changed
            swap.publish(original, encoded)

    await asyncio.to_thread(publish)
    # A single guarded write publishes the new stat, hash and codec without
    # resetting any telemetry, detections, identities, timestamps or revisions.
    async with session_scope() as session:
        result = await session.execute(
            update(Recording)
            .where(_same_source(rec))
            .values(
                size_bytes=encoded[0],
                mtime_ns=encoded[1],
                fingerprint=fp,
                fingerprint_size_bytes=encoded[0],
                fingerprint_mtime_ns=encoded[1],
                video_codec="hevc",
                video_profile=meta.video_profile,
                pix_fmt=meta.pix_fmt,
                bitrate=meta.bitrate,
                container=meta.container,
                fps_container=meta.fps_container,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise Changed
        job.state = "finalizing"
        job.updated_at = utcnow()
        await session.merge(job)
    await _finish(swap, job)


async def process_one(cancel: threading.Event) -> bool:
    """Handle at most one recording. A blocked mount never consumes the queue."""
    started = time.time()
    async with session_scope() as session:
        pending = await session.scalar(
            select(HevcArchive).where(HevcArchive.state.in_(ACTIVE)).limit(1)
        )
        if pending:
            rec = await session.get(Recording, pending.recording_id)
        elif _busy() or await session.scalar(_analysis_pending()):
            return False
        else:
            rec = await session.scalar(
                select(Recording).where(_eligible()).order_by(Recording.id.desc()).limit(1)
            )
    if rec is None or cancel.is_set():
        return False
    root = Path(await get_settings_service().footage_dir())
    async with session_scope() as session:
        report = await evaluate_safety(session, root, measure_max_age_s=60)
    if not report.ok or not report.writable:
        log.warning("archive blocked by footage safety", reason=report.blocked_reason)
        return False
    if pending:
        if pending.state == "finalizing" and _busy():
            return False
        try:
            await _recover(pending, root, rec)
        except OSError as error:
            if error.errno is not None or isinstance(error, TimeoutError):
                raise
            await _set_state(pending, "error", "original_retained")
            log.error("manual review required for HEVC recovery", recording_id=rec.id)
        return True
    token = uuid.uuid4().hex
    job = HevcArchive(
        recording_id=rec.id,
        source_fingerprint=rec.fingerprint,
        source_bytes=rec.size_bytes,
        evidence={
            "path": rec.rel_path,
            "token": token,
            "root": str(root),
            "started_unix_s": started,
        },
    )
    try:
        swap = store.Swap(await asyncio.to_thread(_resolve, root, rec), token)
    except (OSError, PathTraversalError):
        await _set_state(job, "error", "unsafe_path")
        return True
    try:
        await _convert(rec, job, swap, cancel)
    except CodecRejected as exc:
        await asyncio.to_thread(swap.discard)
        await _set_state(job, "skipped", exc.reason)
    except Exception as exc:
        # Re-read durable state, including after an uncertain SQL COMMIT.
        async with session_scope() as session:
            saved = await session.get(HevcArchive, rec.id)
        if saved and saved.state in ("publishing", "finalizing"):
            if saved.state == "publishing":
                await _recover(saved, root, rec)
                if not isinstance(exc, Changed) and not isinstance(exc, TimeoutError):
                    await _set_state(saved, "error", "publication_failed")
            if isinstance(exc, Changed):
                return False
            raise
        if isinstance(exc, Changed) or cancel.is_set() or str(exc) == "cancelled" or _busy():
            await _recover(job, root, rec)
            return False
        await asyncio.to_thread(swap.discard)
        await _set_state(
            job,
            "error",
            str(exc)
            if isinstance(exc, RuntimeError)
            and str(exc) in ("verification_failed", "ffmpeg_failed", "ffmpeg_timeout")
            else type(exc).__name__,
        )
        log.exception("HEVC candidate left unchanged", recording_id=rec.id)
        return False
    return True


async def run(stop: threading.Event, startup: tuple[asyncio.Task, ...] = ()) -> None:
    """Only the primary worker starts this loop. Never occupy a queue worker."""
    if startup:
        # Never launch VAAPI alongside render-node discovery or model compilation.
        # asyncio.wait leaves these runtime-owned tasks alone on shutdown.
        await asyncio.wait(startup)
    while not stop.is_set():
        try:
            with store.publication_lock():
                worked = await process_one(stop)
        except Exception:
            log.exception("HEVC archive deferred, will check recovery before another encode")
            worked = False
        await asyncio.sleep(BETWEEN_CLIPS_S if worked else 30)


@contextlib.asynccontextmanager
async def lifespan(*startup: asyncio.Task):
    stop = threading.Event()
    task = asyncio.create_task(run(stop, startup), name="hevc-archive")
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
