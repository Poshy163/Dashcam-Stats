"""Idle-only archive queues for new and historical completed recordings.

The decision is made on the untouched original. No SQL transaction spans a
transcode or a media read. A persistent intent row and the pinned original bridge
the two independent commit points (rename on the share and database commit).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.openvino_session import gpu_backend_disabled, gpu_context_failed
from app.core import roles, shared_state
from app.core.backup_priority import _transfers_active
from app.core.logging import get_logger
from app.core.metrics import timed_operation
from app.core.paths import PathTraversalError, forget_tree_measurements, safe_join
from app.core.process_lock import try_acquire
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
from app.hardware.ffmpeg import (
    ArchiveEncoderFailure,
    archive_pair_slot,
    intel_media_lock,
    probe,
    run_archive_encoder,
)
from app.media import hevc_store as store
from app.media import hevc_thermal
from app.media.hevc_codec import (
    CodecRejected,
    CodecReport,
    MediaFailure,
    SourceInspection,
    VerificationFailed,
    failure_summary,
    transcode,
)
from app.media.hevc_eta import (
    BETWEEN_CLIPS_S,
    CPU_SLOTS,
    CPU_WINDOW_HOURS,
    ETA_WINDOW,
    cpu_eta,
    cpu_flow,
)
from app.media.hevc_eta import eta as _eta
from app.retention.idle import spared_condition
from app.retention.safety import evaluate_safety
from app.scanner.fingerprint import fingerprint_file
from app.workers import queue

log = get_logger(__name__)
ACTIVE = ("encoding", "publishing", "finalizing")
CRF = 27
RETRY_CRF = 26.7
MIN_SAVINGS = 0.10
MIN_SSIM = 0.97
_gpu_retry_at = 0.0
_pair_retry_at = 0.0
_last_scan: tuple[float, bool] | None = None
EncoderRunner = Callable[[list[str], BinaryIO, Callable[[], bool]], Awaitable[None]]


def _enabled() -> bool:
    return bool(get_settings_service().get_nowait("storage.hevc_enabled", False))


def _busy() -> bool:
    return _transfers_active() or queue.is_paused() or not _enabled()


def _analysis_jobs():
    return ProcessingJob.state.in_((JobState.QUEUED, JobState.RUNNING))


def _analysis_pending():
    # Every running attempt owns resources, even after its source disappears.
    # Waiting work preempts unrelated conversions as soon as it becomes runnable.
    # _safe_row still reserves the job's own recording throughout any deferral.
    source_ready = exists().where(
        Recording.id == ProcessingJob.recording_id, queue.available_recording()
    )
    ready = and_(
        ProcessingJob.not_before.is_(None) | (ProcessingJob.not_before <= utcnow()),
        ProcessingJob.recording_id.is_(None) | source_ready,
    )
    return select(
        exists().where(
            _analysis_jobs(),
            (ProcessingJob.state == JobState.RUNNING) | ready,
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


def _retry_enabled() -> bool:
    return bool(get_settings_service().get_nowait("storage.hevc_cpu_retry", False))


def _slot():
    # Missing on all original jobs, including archives from older builds.
    return HevcArchive.evidence["cpu_slot"].as_integer()


def _retry_candidates(root: Path):
    return (
        select(Recording, HevcArchive)
        .join(HevcArchive, HevcArchive.recording_id == Recording.id)
        .where(
            _source(),
            func.lower(Recording.filename).endswith("_camera_0.ts", autoescape=True),
            HevcArchive.state == "skipped",
            HevcArchive.detail == "size_savings",
            _slot().is_(None),
            HevcArchive.source_fingerprint == Recording.fingerprint,
            HevcArchive.source_bytes == Recording.size_bytes,
            HevcArchive.evidence["path"].as_string() == Recording.rel_path,
            HevcArchive.evidence["root"].as_string() == str(root),
        )
    )


def main_waiting() -> bool | None:
    # Empty scans are 30 seconds apart. Never claim an idle worker from
    # expired evidence, and never count the whole library for the header.
    if _last_scan is None or time.monotonic() - _last_scan[0] > 40:
        return None
    return _last_scan[1]


async def _recent_failures(session: AsyncSession) -> list[dict]:
    rows = await session.execute(
        select(
            HevcArchive.recording_id,
            HevcArchive.updated_at,
            HevcArchive.detail,
            HevcArchive.evidence,
        )
        .where(HevcArchive.state == "error")
        .order_by(HevcArchive.updated_at.desc(), HevcArchive.recording_id.desc())
        .limit(8)
    )
    return [
        {
            "recording_id": row.recording_id,
            "at": row.updated_at.isoformat(),
            **failure_summary(row.detail, row.evidence),
        }
        for row in rows
    ]


async def _archive_totals(session: AsyncSession, cooling: dict) -> tuple[dict, dict]:
    """Group once so both panels and their breakdowns describe the same decisions."""
    retry = _slot().is_not(None)
    saved = HevcArchive.source_bytes - HevcArchive.output_bytes
    proof = HevcArchive.evidence
    now = utcnow()
    since = {hours: now - timedelta(hours=hours) for hours in (1, 6)}
    # A CPU retry owns the original size skip's row. Count that skip at
    # primary_at (always written in UTC), even midway through the retry.
    previous = proof["primary_at"].as_string()
    flow_start = now - timedelta(hours=CPU_WINDOW_HOURS)
    in_window = HevcArchive.updated_at.between(flow_start, now)
    # A claim overwrites the primary row, even when it is still in flight.
    # Count the original decision only once, at its own time, in the same
    # aggregate as the retry outcomes so a concurrent claim cannot double it.
    incoming = or_(
        and_(retry, previous.between(flow_start.isoformat(), now.isoformat())),
        and_(
            ~retry,
            in_window,
            HevcArchive.state == "skipped",
            HevcArchive.detail == "size_savings",
            func.lower(proof["path"].as_string()).endswith("_camera_0.ts", autoescape=True),
        ),
    )
    rows = await session.execute(
        select(
            HevcArchive.state,
            HevcArchive.detail,
            func.count().label("total"),
            func.sum(saved).label("saved"),
            func.max(HevcArchive.updated_at).filter(HevcArchive.updated_at <= now).label("latest"),
            *(
                func.count()
                .filter(HevcArchive.updated_at.between(start, now))
                .label(f"decisions_{hours}")
                for hours, start in since.items()
            ),
            *(
                func.count()
                .filter(retry, previous.between(start.isoformat(), now.isoformat()))
                .label(f"prior_{hours}")
                for hours, start in since.items()
            ),
            func.count().filter(retry).label("retries"),
            func.count().filter(incoming).label("retry_arrivals"),
            func.count().filter(retry, in_window).label("retry_decisions"),
            func.sum(saved).filter(retry).label("retry_saved"),
            func.count().filter(proof["encoder"].as_string() == "hevc_vaapi").label("intel"),
            func.count().filter(proof["low_power"].as_boolean().is_(True)).label("parallel"),
            func.count()
            .filter(
                proof["fallback"].as_string().is_not(None)
                | proof["primary"]["fallback"].as_string().is_not(None)
            )
            .label("fallbacks"),
        ).group_by(HevcArchive.state, HevcArchive.detail)
    )
    windows = {
        hours: {
            "hours": hours,
            "completed": 0,
            "skipped": 0,
            "errors": 0,
            "cooling_seconds": cooling.get(str(hours), {}).get("cooling_seconds", 0),
            "monitored_seconds": cooling.get(str(hours), {}).get("monitored_seconds", 0),
        }
        for hours in since
    }
    latest = None
    cpu = {"completed": 0, "skipped": 0, "errors": 0, "saved_bytes": 0}
    overall = {**cpu, "intel_completed": 0, "parallel_completed": 0, "parallel_fallbacks": 0}
    cpu.update(arrivals=0, decisions=0)
    reasons = {"skipped": [], "error": []}
    for row in rows:
        cpu["arrivals"] += row.retry_arrivals
        overall["parallel_fallbacks"] += row.fallbacks
        for hours, window in windows.items():
            window["skipped"] += getattr(row, f"prior_{hours}")
        if row.state == "completed":
            if row.latest and (latest is None or row.latest > latest):
                latest = row.latest
            overall["intel_completed"] += row.intel
            overall["parallel_completed"] += row.parallel
            overall["saved_bytes"] += int(row.saved or 0)
            cpu["saved_bytes"] += int(row.retry_saved or 0)
        elif row.state in reasons:
            reasons[row.state].append({"reason": row.detail or "unknown", "count": row.total})
        else:
            continue
        key = "errors" if row.state == "error" else row.state
        cpu["decisions"] += row.retry_decisions
        for hours, window in windows.items():
            window[key] += getattr(row, f"decisions_{hours}")
        overall[key] += row.total
        cpu[key] += row.retries
    for items in reasons.values():
        items.sort(key=lambda item: (-item["count"], item["reason"]))
    overall["history"] = {
        "windows": list(windows.values()),
        "last_success_at": latest.isoformat() if latest else None,
        "recent_failures": await _recent_failures(session),
    }
    # One recording pass for both eligibility and intake. Arrival means
    # first discovery in the library, irrespective of subsequent disposition.
    counts = (
        await session.execute(
            select(
                func.count().filter(_eligible()).label("eligible"),
                *(
                    func.count()
                    .filter(Recording.first_seen_at.between(start, now))
                    .label(f"new_{hours}")
                    for hours, start in since.items()
                ),
            ).select_from(Recording)
        )
    ).one()
    for hours, window in windows.items():
        window["arrivals"] = getattr(counts, f"new_{hours}")
    overall["eligible"] = counts.eligible
    return {**overall, "skip_reasons": reasons["skipped"], "error_reasons": reasons["error"]}, cpu


async def _retry_status(
    session: AsyncSession, active: list[dict], totals: dict, summary: dict
) -> dict:
    heat = summary["cpu_retry"]
    root = await get_settings_service().footage_dir()
    remaining = await session.scalar(
        _retry_candidates(root).with_only_columns(func.count(Recording.id))
    )
    recent = await session.scalars(
        select(HevcArchive.evidence)
        .where(_slot().is_not(None), HevcArchive.state.in_(("completed", "skipped")))
        .order_by(HevcArchive.updated_at.desc())
        .limit(ETA_WINDOW)
    )
    estimate = cpu_eta(list(recent), active, remaining, time.time())
    running = (
        summary["enabled"]
        and heat["enabled"]
        and heat["thermal_state"] == "ready"
        and not any(summary[key] for key in ("paused", "backup_active", "analysis_active"))
    )
    if heat["thermal_state"] in ("sensor_unavailable", "cooling"):
        estimate.update(eta_seconds=None, clips_per_hour=None)
    return {
        **estimate,
        "worker_limit": CPU_SLOTS,
        **heat,
        "eligible": remaining,
        **totals,
        **cpu_flow(
            totals["arrivals"], totals["decisions"], remaining + len(active), running=running
        ),
        "last_reason": await session.scalar(
            select(HevcArchive.detail)
            .where(_slot().is_not(None), HevcArchive.detail.is_not(None))
            .order_by(HevcArchive.updated_at.desc())
            .limit(1)
        ),
    }


async def _primary_history(session: AsyncSession) -> list[dict]:
    # A retry owns the same durable row. Preserve the original completion time
    # and pair membership, even while the retry is running or being recovered.
    fresh = await session.execute(
        select(HevcArchive.recording_id, HevcArchive.updated_at, HevcArchive.evidence)
        .where(_slot().is_(None), HevcArchive.state.in_(("completed", "skipped")))
        .order_by(HevcArchive.updated_at.desc())
        .limit(ETA_WINDOW)
    )
    history = {rid: (at.isoformat(), data) for rid, at, data in fresh}
    prior_at = HevcArchive.evidence["primary_at"].as_string()
    retries = await session.execute(
        select(HevcArchive.recording_id, HevcArchive.evidence)
        .where(_slot().is_not(None))
        .order_by(prior_at.desc())
        .limit(ETA_WINDOW)
    )
    # A concurrent claim between these reads can return the same recording twice.
    for rid, job in retries:
        history[rid] = (job["primary_at"], job["primary"])
    ordered = sorted(history.values(), key=lambda item: item[0], reverse=True)
    return [job for _, job in ordered[:ETA_WINDOW]]


def _worker_sample() -> dict:
    if not roles.runs_analysis():
        return shared_state.read(roles.heartbeat_name(roles.MAIN), max_age_s=6) or {}
    return {
        "hevc_thermal": hevc_thermal.snapshot(),
        "hevc_windows": hevc_thermal.history.windows(time.monotonic()),
        "hevc_waiting": main_waiting(),
    }


async def _activity(session: AsyncSession, worker: dict) -> tuple[dict, list[dict], list[dict]]:
    jobs = list(
        await session.scalars(select(HevcArchive.evidence).where(HevcArchive.state.in_(ACTIVE)))
    )
    retries = [job for job in jobs if "cpu_slot" in job]
    active = [job for job in jobs if "cpu_slot" not in job]
    methods = {job["encoder"] for job in active if job.get("encoder")}
    if not _enabled() or not _retry_enabled():
        heat = {"temperature_c": None, "thermal_state": "idle"}
    else:
        heat = worker.get("hevc_thermal") or {
            "temperature_c": None,
            "thermal_state": "sensor_unavailable",
        }
    summary = {
        "enabled": _enabled(),
        "paused": queue.is_paused(),
        "backup_active": _transfers_active(),
        "analysis_active": bool(await session.scalar(_analysis_pending())),
        "running": len(active),
        "main_waiting": worker.get("hevc_waiting") if _enabled() and not active else None,
        "encoder": "mixed" if len(methods) > 1 else next(iter(methods), None),
        "parallel_active": any(job.get("batch_id") for job in active),
        "fallback_active": sum(bool(job.get("fallback")) for job in active),
        "cpu_retry": {
            "running": len(retries),
            "enabled": _retry_enabled(),
            "temperature_c": heat["temperature_c"],
            "thermal_state": heat["thermal_state"],
            "pause_c": hevc_thermal.PAUSE_C,
            "resume_c": hevc_thermal.RESUME_C,
        },
    }
    return summary, active, retries


async def activity(session: AsyncSession) -> dict:
    """Header activity needs only indexed in-flight rows and an existence check."""
    summary, _, _ = await _activity(session, _worker_sample())
    return summary


async def status(session: AsyncSession) -> dict:
    worker = _worker_sample()
    totals, retry_totals = await _archive_totals(session, worker.get("hevc_windows", {}))
    active_summary, active, retries = await _activity(session, worker)
    return {
        **active_summary,
        **_eta(await _primary_history(session), active, totals["eligible"], time.time()),
        "cpu_retry": await _retry_status(session, retries, retry_totals, active_summary),
        **totals,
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
    forget_tree_measurements(preserved_root=job.evidence.get("root"))


async def _recover(job: HevcArchive, root: Path, rec: Recording, *, failed: bool = False) -> None:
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
    if failed:
        # A failed publication must never briefly expose an eligible
        # skip to another slot before the terminal error is recorded.
        await _set_state(job, "error", "publication_failed")
        return
    async with session_scope() as session:
        if "cpu_slot" in job.evidence:
            # A cancellation must leave the original size skip in the CPU
            # backlog, never turn it into a new primary encode.
            await session.execute(
                update(HevcArchive)
                .where(
                    HevcArchive.recording_id == job.recording_id,
                    HevcArchive.evidence["token"].as_string() == job.evidence["token"],
                )
                .values(
                    state="skipped",
                    detail="size_savings",
                    output_bytes=None,
                    updated_at=datetime.fromisoformat(job.evidence["primary_at"]),
                    evidence=job.evidence["primary"],
                )
            )
        else:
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
    swap: store.Swap,
    device: str,
    qp: int,
    interrupted: Callable[[], bool],
    *,
    high_effort: bool,
    inspection: SourceInspection,
    pair_runner: EncoderRunner | None = None,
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
        await (pair_runner or run_archive_encoder)(cmd, stream, preempt)

    def run_gpu(cmd: list[str], stream: BinaryIO) -> None:
        # The codec owns the exclusive output descriptor on its thread. Keep it
        # open until the shared media gate has stopped and reaped the child.
        asyncio.run_coroutine_threadsafe(launch(cmd, stream), loop).result()

    task = asyncio.create_task(
        asyncio.to_thread(
            transcode,
            swap.path,
            swap.target,
            inspection=inspection,
            vaapi_device=device,
            qp=qp,
            high_effort=high_effort,
            low_power=pair_runner is not None,
            run_gpu=run_gpu,
            min_ssim=MIN_SSIM,
            min_savings=MIN_SAVINGS,
            cancel=cancelled,
        )
    )
    return await _watch_encoder(task, stop, preempt)


async def _watch_encoder(
    task: asyncio.Task[CodecReport], stop: threading.Event, preempt: Callable[[], bool]
) -> CodecReport:
    """Prioritize new analysis even while a software fallback is running."""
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


def _encoder_fault(error: BaseException) -> bool:
    """Exclude inspection and quality-check timeouts from encoder cooldowns."""
    if isinstance(error, MediaFailure):
        return False
    if isinstance(error, ArchiveEncoderFailure):
        return error.driver_fault
    # The media runner uses a plain timeout for a stalled encoding child.
    return isinstance(error, RuntimeError) and str(error) in ("ffmpeg_failed", "ffmpeg_timeout")


async def _encode(
    job: HevcArchive,
    swap: store.Swap,
    interrupted: Callable[[], bool],
    device: str | None,
    inspection: SourceInspection,
) -> CodecReport:
    global _gpu_retry_at
    if device:
        # A second, slower prediction mode fits some high-motion fronts without
        # sacrificing detail. A smaller QP also helps if quality was the issue.
        qp = job.evidence["qp"]
        for attempt in range(2):
            try:
                return await _intel_attempt(
                    swap, device, qp, interrupted, high_effort=bool(attempt), inspection=inspection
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
                if str(exc) == "gpu_unavailable":
                    # Transient contention. Recover the intent and let the
                    # scheduler back off, without switching this clip to x265.
                    raise Changed from exc
                if not _encoder_fault(exc):
                    raise
                _gpu_retry_at = time.monotonic() + 600
                log.warning("HEVC hardware encode unavailable", reason=str(exc))
                break
        if interrupted() or await _analysis_active():
            raise Changed
        job.evidence.pop("qp", None)
        job.evidence.pop("high_effort", None)
        job.evidence = {**job.evidence, "encoder": "libx265", "crf": CRF}
        await _set_state(job, "encoding")
    # One cross-process x265 budget, independent of the two ownership
    # locks. Keep it through child reaping, even on shutdown. A software
    # fallback must not delay Intel by queueing behind a paused retry.
    managed = _retry_enabled()
    stop = threading.Event()

    def cancelled() -> bool:
        return stop.is_set() or interrupted() or managed != _retry_enabled()

    if cancelled() or (managed and hevc_thermal.held()):
        raise Changed
    slot = try_acquire(shared_state.run_dir() / "hevc-x265.lock")
    if slot is None:
        raise Changed
    with slot:
        task = asyncio.create_task(
            asyncio.to_thread(
                transcode,
                swap.path,
                swap.target,
                inspection=inspection,
                crf=RETRY_CRF if "cpu_slot" in job.evidence else CRF,
                cpu_retry="cpu_slot" in job.evidence,
                retry_hold=hevc_thermal.held if managed else None,
                min_ssim=MIN_SSIM,
                min_savings=MIN_SAVINGS,
                cancel=cancelled,
            )
        )
        return await _watch_encoder(task, stop, cancelled)


@dataclass
class _Clip:
    rec: Recording
    job: HevcArchive
    swap: store.Swap
    device: str | None
    source_hash: str = ""
    report: CodecReport | None = None
    failure: BaseException | None = None
    inspection: SourceInspection = field(default_factory=SourceInspection)


def _parallel_enabled() -> bool:
    return bool(get_settings_service().get_nowait("storage.hevc_parallel", True))


def _codec_policy(device: str | None) -> dict:
    if device:
        return {"encoder": "hevc_vaapi", "qp": 28}
    return {"encoder": "libx265", "crf": CRF}


async def _prepare(clip: _Clip, sample: int) -> None:
    src, rec = clip.swap.path, clip.rec
    # Every slot commits its intent before coming here. Even if two slots
    # race, the last one to begin must budget for all earlier encodes.
    async with session_scope() as session:
        reserved = await session.scalar(
            select(func.sum(HevcArchive.source_bytes)).where(HevcArchive.state == "encoding")
        )
    if (await asyncio.to_thread(shutil.disk_usage, src.parent)).free < (reserved or 0) + 1024**3:
        raise Changed
    clip.source_hash = await asyncio.to_thread(_check_source, src, (rec.size_bytes, rec.mtime_ns))
    previous_hash = clip.job.evidence.get("primary", {}).get("source_hash")
    if previous_hash and previous_hash != clip.source_hash:
        raise CodecRejected("source_hash_changed")
    if await fingerprint_file(src, sample) != rec.fingerprint:
        raise CodecRejected("source_fingerprint_changed")


async def _try_pair(clips: list[_Clip], device: str, cancel: threading.Event) -> None:
    """Share one reservation. Neither child owns DB state or publishes anything."""
    global _pair_retry_at

    def interrupted() -> bool:
        return cancel.is_set() or _busy() or not _parallel_enabled()

    if interrupted() or await _analysis_active():
        for clip in clips:
            clip.failure = Changed()
        return
    try:
        async with archive_pair_slot() as runner:
            # Both codec threads and both registered children must have exited
            # before any retry, metadata probe, recovery or publication.
            attempts = [
                asyncio.create_task(
                    _intel_attempt(
                        clip.swap,
                        device,
                        clip.job.evidence["qp"],
                        interrupted,
                        high_effort=True,
                        inspection=clip.inspection,
                        pair_runner=runner,
                    )
                )
                for clip in clips
            ]
            try:
                results = await asyncio.gather(*attempts, return_exceptions=True)
            finally:
                for task in attempts:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*attempts, return_exceptions=True)
    except RuntimeError as error:
        if str(error) != "gpu_unavailable":
            raise
        for clip in clips:
            clip.failure = Changed()
        return
    for clip, result in zip(clips, results, strict=True):
        if isinstance(result, BaseException):
            if isinstance(result, RuntimeError) and str(result) == "gpu_unavailable":
                clip.failure = Changed()
                continue
            clip.failure = result
            if _encoder_fault(result):
                # Unsupported low-power mode must not disable regular VAAPI.
                _pair_retry_at = time.monotonic() + 600
                log.warning("HEVC pair mode cooling down", reason=str(result))
        else:
            clip.report = result


def _retryable(error: BaseException) -> bool:
    if isinstance(error, MediaFailure):
        return (
            isinstance(error, VerificationFailed)
            and error.stage != "source_probe_failed"
            and error.diagnostic.get("source_decode") != "failed"
            and error.diagnostic["category"] not in {"resource_limit", "signal", "read_error"}
        )
    if isinstance(error, ArchiveEncoderFailure):
        return error.driver_fault
    if isinstance(error, CodecRejected):
        return error.reason in {
            "size_savings",
            "quality",
            "video_layout",
            "video_timing",
            "audio_mismatch",
            "frame_count",
            "invalid_output",
        }
    return isinstance(error, RuntimeError) and str(error) in {
        "ffmpeg_failed",
        "ffmpeg_timeout",
        "verification_failed",
    }


async def _convert(clip: _Clip, sample: int, cancel: threading.Event) -> None:
    rec, job, swap = clip.rec, clip.job, clip.swap
    src = swap.path
    original = (rec.size_bytes, rec.mtime_ns)
    source_hash = clip.source_hash
    paired = bool(job.evidence.get("batch_id"))

    def interrupted() -> bool:
        return (
            cancel.is_set()
            or _busy()
            or ("cpu_slot" in job.evidence and not _retry_enabled())
            or (paired and (not _parallel_enabled() or not _hardware_enabled()))
        )

    if interrupted() or await _analysis_active():
        raise Changed
    report = clip.report
    if report is None:
        if clip.failure is not None and not (paired and source_hash and _retryable(clip.failure)):
            raise clip.failure
        device = clip.device
        if paired:
            device = _intel_device()
            if not _hardware_enabled() or not await _permitted(rec):
                raise Changed
            # Recheck the original before giving this clip the normal serial
            # encoder ladder. A failed peer never invalidates a verified result.
            if await asyncio.to_thread(_check_source, src, original) != source_hash:
                raise Changed
            await asyncio.to_thread(swap.discard)
            job.evidence = {
                **job.evidence,
                "low_power": False,
                "high_effort": False,
                "fallback": str(clip.failure) if clip.failure else "single_candidate",
                **_codec_policy(device),
            }
            if not device:
                job.evidence.pop("qp", None)
            await _set_state(job, "encoding")
        report = await _encode(job, swap, interrupted, device, clip.inspection)
    meta = await probe(swap.target)
    if (
        meta.video_codec != "hevc"
        or meta.truncated
        or meta.size_bytes != report.output_bytes
        or (meta.width, meta.height) != (report.width, report.height)
    ):
        raise CodecRejected("probe_mismatch")

    def evidence():
        if store.digest(src) != source_hash or store.locked(src):
            raise Changed
        encoded = store.identity(swap.target)
        output_hash = store.digest(swap.target)
        if output_hash != report.verified_digest:
            raise Changed
        # The archive must not become more readable than its original.
        os.chmod(swap.target, src.stat().st_mode & 0o777)
        # The journal write and fingerprint below both yield to other tasks.
        # Retain the verified candidate's identity across that final window.
        return encoded, output_hash, swap.target.lstat()

    encoded, output_hash, verified_stat = await asyncio.to_thread(evidence)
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
        # On Windows ctime can be creation time, so a same-inode edit
        # with restored mtime requires a final content check there.
        if os.name == "nt" and store.digest(swap.target) != output_hash:
            raise Changed
        with store.publication_lock(src):
            if interrupted() or store.locked(src):
                raise Changed
            current = swap.target.lstat()
            if not os.path.samestat(verified_stat, current) or (
                current.st_ctime_ns != verified_stat.st_ctime_ns
            ):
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


async def _complete(clip: _Clip, root: Path, sample: int, cancel: threading.Event) -> bool:
    job, rec, swap = clip.job, clip.rec, clip.swap
    try:
        await _convert(clip, sample, cancel)
    except CodecRejected as exc:
        await asyncio.to_thread(swap.discard)
        if clip.source_hash:
            job.evidence = {**job.evidence, "source_hash": clip.source_hash}
        await _set_state(job, "skipped", exc.reason)
    except Exception as exc:
        # Re-read durable state, including after an uncertain SQL COMMIT.
        async with session_scope() as session:
            saved = await session.get(HevcArchive, rec.id)
        if saved and saved.state in ("publishing", "finalizing"):
            if saved.state == "publishing":
                await _recover(
                    saved, root, rec, failed=not isinstance(exc, (Changed, TimeoutError))
                )
            if isinstance(exc, Changed):
                return False
            raise
        if isinstance(exc, Changed) or cancel.is_set() or str(exc) == "cancelled" or _busy():
            await _recover(job, root, rec)
            return False
        await asyncio.to_thread(swap.discard)
        detail = type(exc).__name__
        if isinstance(exc, VerificationFailed):
            detail = exc.stage
        elif isinstance(exc, RuntimeError) and str(exc) in (
            "verification_failed",
            "ffmpeg_failed",
            "ffmpeg_timeout",
        ):
            detail = str(exc)
        if isinstance(exc, MediaFailure):
            job.evidence = {**job.evidence, "diagnostic": exc.diagnostic}
        await _set_state(job, "error", detail)
        log.error("HEVC candidate left unchanged", recording_id=rec.id, reason=detail)
        return False
    return True


async def _claim_retry(
    rec: Recording, prior: HevcArchive, root: Path, slot: int, started: float
) -> HevcArchive | None:
    """Only one CPU slot may replace a given skipped intent, even across processes."""
    job = HevcArchive(
        recording_id=rec.id,
        source_fingerprint=rec.fingerprint,
        source_bytes=rec.size_bytes,
        state="encoding",
        updated_at=utcnow(),
        evidence={
            "encoder": "libx265",
            "crf": RETRY_CRF,
            "cpu_slot": slot,
            "primary": prior.evidence,
            "primary_at": prior.updated_at.isoformat(),
            "path": rec.rel_path,
            "root": str(root),
            "token": uuid.uuid4().hex,
            "started_unix_s": started,
        },
    )
    async with session_scope() as session:
        claim = await session.execute(
            update(HevcArchive)
            .where(
                HevcArchive.recording_id == rec.id,
                HevcArchive.updated_at == prior.updated_at,
                HevcArchive.source_fingerprint == rec.fingerprint,
                HevcArchive.state == "skipped",
                HevcArchive.detail == "size_savings",
                _slot().is_(None),
                exists().where(_same_source(rec)),
            )
            .values(
                state=job.state,
                updated_at=job.updated_at,
                detail=None,
                output_bytes=None,
                evidence=job.evidence,
            )
            .execution_options(synchronize_session=False)
        )
        return job if claim.rowcount == 1 else None


async def process_one(cancel: threading.Event, *, cpu_slot: int | None = None) -> bool:
    """Recover or encode only work owned by the caller's cross-process locks."""
    global _last_scan
    if cpu_slot is not None and cpu_slot != 0:
        return False
    started = time.time()
    root = Path(await get_settings_service().footage_dir())
    device = _intel_device() if cpu_slot is None else None
    prior = None
    pair = device is not None and _parallel_enabled() and time.monotonic() >= _pair_retry_at
    async with session_scope() as session:
        recovery = select(HevcArchive).where(HevcArchive.state.in_(ACTIVE))
        if cpu_slot is None:
            recovery = recovery.where(_slot().is_(None))
        else:
            # A disabled archive can still discard interrupted work, even if a
            # committed job from the other old CPU slot must wait to finalize.
            recovery = recovery.where(_slot().in_((0, 1))).order_by(
                HevcArchive.state == "finalizing"
            )
        pending = await session.scalar(recovery.limit(1))
        if pending:
            saved = await session.get(Recording, pending.recording_id)
            records = [saved] if saved else []
        elif (
            (cpu_slot is not None and not _retry_enabled())
            or (device is None and _retry_enabled() and hevc_thermal.held())
            or (cpu_slot is None and _hardware_enabled() and not intel_media_lock().gpu_safe())
            or _busy()
            or await session.scalar(_analysis_pending())
        ):
            return False
        elif cpu_slot is not None:
            candidate = (
                await session.execute(
                    _retry_candidates(root).order_by(HevcArchive.updated_at, Recording.id).limit(1)
                )
            ).first()
            if not candidate:
                return False
            rec, prior = candidate
            records = [rec]
        else:
            records = list(
                await session.scalars(
                    select(Recording)
                    .where(_eligible())
                    .order_by(Recording.id.desc())
                    .limit(2 if pair else 1)
                )
            )
            _last_scan = (time.monotonic(), bool(records))
    if not records or cancel.is_set():
        return False
    async with session_scope() as session:
        report = await evaluate_safety(session, root, measure_max_age_s=60)
    if not report.ok or not report.writable:
        log.warning("archive blocked by footage safety", reason=report.blocked_reason)
        return False
    if pending:
        rec = records[0]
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

    sample = int(get_settings_service().get_nowait("scanner.fingerprint_bytes"))
    if cpu_slot is not None:
        if (
            cancel.is_set()
            or _busy()
            or not _retry_enabled()
            or hevc_thermal.held()
            or await _analysis_active()
        ):
            return False
        rec = records[0]
        job = await _claim_retry(rec, prior, root, cpu_slot, started)
        if job is None:
            # The source or intent changed. Rescan after normal pacing.
            return True
        try:
            swap = store.Swap(await asyncio.to_thread(_resolve, root, rec), job.evidence["token"])
        except (OSError, PathTraversalError):
            await _set_state(job, "error", "unsafe_path")
            return True
        clip = _Clip(rec, job, swap, None)
        try:
            await _prepare(clip, sample)
        except Exception as error:
            clip.failure = error
        return await _complete(clip, root, sample, cancel)

    if len(records) == 2:
        # Leave room for both temporary outputs plus the normal safety reserve.
        available = (await asyncio.to_thread(shutil.disk_usage, root)).free
        if available < sum(rec.size_bytes for rec in records) + 1024**3:
            records = records[:1]
    batch_id = uuid.uuid4().hex if len(records) == 2 else None
    clips = []
    for rec in records:
        token = uuid.uuid4().hex
        policy = _codec_policy(device)
        if batch_id:
            policy.update(
                batch_id=batch_id,
                batch_size=2,
                low_power=True,
                high_effort=True,
                qp=27 if rec.filename.lower().endswith("camera_1.ts") else 28,
            )
        job = HevcArchive(
            recording_id=rec.id,
            source_fingerprint=rec.fingerprint,
            source_bytes=rec.size_bytes,
            evidence={
                **policy,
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
            continue
        clips.append(_Clip(rec, job, swap, device))

    # No transaction spans a hash, subprocess, or filesystem operation. Both
    # intents are durable before an encoder can create either temporary file.
    async with session_scope() as session:
        for clip in clips:
            clip.job.state = "encoding"
            await session.merge(clip.job)
    for clip in clips:
        try:
            await _prepare(clip, sample)
        except Exception as error:
            clip.failure = error

    if device and len(clips) == 2 and all(c.failure is None for c in clips):
        await _try_pair(clips, device, cancel)

    # Publish successful candidates first. Recover uncertain commits on the next tick.
    worked = not clips
    for clip in sorted(clips, key=lambda c: c.report is None):
        done = await _complete(clip, root, sample, cancel)
        worked = worked or done
    return worked


async def _timed_batch(stop: threading.Event, cpu_slot: int | None) -> bool:
    with timed_operation("archive_batch" if cpu_slot is None else "archive_retry"):
        return await process_one(stop, cpu_slot=cpu_slot)


async def run(
    stop: threading.Event, startup: tuple[asyncio.Task, ...] = (), *, cpu_slot: int | None = None
) -> None:
    """Only the primary worker starts this loop. Never occupy a queue worker."""
    if startup:
        # Never launch VAAPI alongside render-node discovery or model compilation.
        # asyncio.wait leaves these runtime-owned tasks alone on shutdown.
        await asyncio.wait(startup)
    while not stop.is_set():
        try:
            with contextlib.ExitStack() as locks:
                locks.enter_context(store.publication_lock(cpu_slot=cpu_slot))
                if cpu_slot == 0:
                    # A two-worker release may have left either CPU slot in
                    # flight. Own both old locks through recovery and drain.
                    locks.enter_context(store.publication_lock(cpu_slot=1))
                # A task cancellation cannot stop an in-flight filesystem thread.
                # Signal cancellation first, then drain before releasing ownership.
                batch = asyncio.create_task(_timed_batch(stop, cpu_slot))
                try:
                    worked = await asyncio.shield(batch)
                except asyncio.CancelledError:
                    stop.set()
                    await asyncio.gather(batch, return_exceptions=True)
                    raise
        except Exception:
            log.exception("HEVC archive deferred, will check recovery before another encode")
            worked = False
        if cpu_slot is not None and _retry_enabled() and _enabled() and hevc_thermal.held():
            # Wake promptly once cool, without repeatedly querying the archive.
            for _ in range(30):
                await asyncio.sleep(1)
                if not hevc_thermal.held() or stop.is_set():
                    break
        else:
            await asyncio.sleep(BETWEEN_CLIPS_S if worked else 30)


@contextlib.asynccontextmanager
async def lifespan(*startup: asyncio.Task):
    stop = threading.Event()
    tasks = [asyncio.create_task(run(stop, startup), name="hevc-archive")]
    tasks.append(
        asyncio.create_task(
            hevc_thermal.monitor(lambda: _enabled() and _retry_enabled()),
            name="hevc-retry-temperature",
        )
    )
    tasks.extend(
        asyncio.create_task(run(stop, startup, cpu_slot=i), name=f"hevc-cpu-retry-{i}")
        for i in range(CPU_SLOTS)
    )
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
