"""Bounded, durable plate revalidation after processing updates or profile changes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_config
from app.core import shared_state
from app.core.logging import get_logger
from app.core.settings_service import get_settings_service
from app.db.backup import ensure_plate_repair_backup
from app.db.models import (
    BULK_PRIORITY,
    Detection,
    JobKind,
    JobState,
    PlateObservation,
    ProcessingJob,
    Recording,
    RecordingState,
    StageState,
    TrackedObject,
)
from app.pipeline.revisions import CURRENT_REVISIONS

log = get_logger(__name__)
ORIENTATION_METHOD = "per-crop-dual-ocr-v1"
_SWEEP_ROWS = 900
_SWEEP_REPAIRS = 200
_CURSOR = "plate-repair-cursor"


@dataclass(frozen=True, slots=True)
class PlateSweep:
    """A restartable safety pass. Only move the cursor after the transaction commits."""

    profile: str = ""
    after: int = 0
    through: int = 0
    started: float = 0
    last_sweep_s: int | None = None
    catch_up: bool = False

    @classmethod
    def load(cls) -> PlateSweep:
        row = shared_state.read(_CURSOR)
        if not row:
            return cls()
        try:
            cursor = cls(
                profile=str(row["profile"]),
                after=int(row["after"]),
                through=int(row["through"]),
                started=float(row["started"]),
                last_sweep_s=int(row["last_sweep_s"])
                if row.get("last_sweep_s") is not None
                else None,
                catch_up=row.get("catch_up") is True,
            )
        except (KeyError, ValueError, TypeError, OverflowError):
            return cls()
        if not (0 <= cursor.after <= cursor.through < 2**63 and 0 <= cursor.started <= time.time()):
            return cls()
        return cursor

    def save(self) -> None:
        shared_state.publish(_CURSOR, asdict(self))


def validation_key() -> str:
    settings = get_settings_service()
    profile = {
        key: settings.get_nowait(f"plates.{key}")
        for key in (
            "region",
            "detection_confidence",
            "min_store_confidence",
            "store_unmatched",
            "max_ocr_per_track",
            "min_plate_width",
        )
    }
    fingerprint = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()[:16]
    return f"{CURRENT_REVISIONS['plates']}:{fingerprint}"


def stamp_validation(recording: Recording, key: str) -> None:
    recording.probe_json = {**(recording.probe_json or {}), "plate_validation_key": key}


async def sweep_plate_repairs(
    session: AsyncSession, cursor: PlateSweep, recent: tuple[int, ...]
) -> tuple[PlateSweep, int]:
    """Run the expensive metadata and observation checks on a bounded list of keys.

    Freeze the upper bound so a busy camera cannot postpone wrapping back to
    the oldest clip indefinitely. A profile change starts a fresh pass.
    """
    profile = validation_key()
    if cursor.profile != profile or not cursor.through:
        cursor = PlateSweep(
            profile=profile,
            through=await session.scalar(select(func.max(Recording.id))) or 0,
            started=time.time(),
            last_sweep_s=cursor.last_sweep_s,
            catch_up=cursor.profile != profile,
        )
    ids = list(
        await session.scalars(
            select(Recording.id)
            .where(Recording.id > cursor.after, Recording.id <= cursor.through)
            .order_by(Recording.id)
            .limit(_SWEEP_ROWS)
        )
    )
    queued = 0
    if recent:
        queued = await queue_plate_repairs(session, recording_ids=recent, limit=_SWEEP_REPAIRS)
    if ids and queued < _SWEEP_REPAIRS:
        queued += await queue_plate_repairs(
            session, recording_ids=ids, limit=_SWEEP_REPAIRS - queued
        )
    if queued >= _SWEEP_REPAIRS:
        # Revisit this window. Repaired rows have durable request stamps.
        return cursor, queued
    if len(ids) < _SWEEP_ROWS or ids[-1] >= cursor.through:
        return PlateSweep(
            profile=profile, last_sweep_s=max(0, round(time.time() - cursor.started))
        ), queued
    return PlateSweep(
        profile=profile,
        after=ids[-1],
        through=cursor.through,
        started=cursor.started,
        last_sweep_s=cursor.last_sweep_s,
        catch_up=cursor.catch_up,
    ), queued


async def queue_plate_repairs(
    session: AsyncSession,
    *,
    limit: int = _SWEEP_REPAIRS,
    recording_ids: Sequence[int] | None = None,
) -> int:
    """Check provenance and invariants, then enqueue only affected historical recordings.

    Workers perform OCR, not the startup path. Requests are stamped with the target
    revision/profile so a permanently failed job cannot be recreated forever on restart.
    Existing jobs retain ownership; subsequent sweeps pick up anything they did not fix.
    """
    from app.pipeline.orchestrator import invalidate_recordings
    from app.workers import queue

    settings = get_settings_service()
    if not settings.get_nowait("plates.enabled") or not settings.get_nowait(
        "plates.auto_revalidate"
    ):
        return 0
    target = validation_key()
    active = (
        select(ProcessingJob.id)
        .where(
            ProcessingJob.recording_id == Recording.id,
            ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
        )
        .exists()
    )
    metadata = PlateObservation.bbox
    inconsistent = (
        select(PlateObservation.id)
        .where(
            PlateObservation.recording_id == Recording.id,
            or_(
                metadata.is_(None),
                metadata["orientation_method"].as_string().is_(None),
                metadata["orientation_method"].as_string() != ORIENTATION_METHOD,
                metadata["mirrored"].as_boolean().is_(None),
                metadata["orientation_margin"].as_float().is_(None),
                PlateObservation.raw_text == "",
                PlateObservation.normalised_text == "",
                PlateObservation.ocr_confidence
                < float(settings.get_nowait("plates.min_store_confidence")),
                PlateObservation.ocr_confidence > 1.0,
            ),
        )
        .exists()
    )
    profile_key = Recording.probe_json["plate_validation_key"].as_string()
    requested_key = Recording.probe_json["plate_repair_requested"].as_string()
    candidates = select(Recording)
    if recording_ids is not None:
        candidates = candidates.where(Recording.id.in_(recording_ids))
    recordings = list(
        (
            await session.execute(
                candidates.where(
                    Recording.ignored.is_(False),
                    Recording.file_missing.is_(False),
                    Recording.state != RecordingState.INVALID,
                    Recording.processed_at.is_not(None),
                    Recording.detection_state == StageState.DONE,
                    ~active,
                    or_(requested_key.is_(None), requested_key != target),
                    or_(
                        Recording.plate_revision.is_(None),
                        Recording.plate_revision != CURRENT_REVISIONS["plates"],
                        profile_key.is_(None),
                        profile_key != target,
                        inconsistent,
                    ),
                )
                .order_by(Recording.id)
                .limit(limit)
            )
        ).scalars()
    )
    if not recordings:
        return 0
    if not get_config().database_url:
        await asyncio.to_thread(ensure_plate_repair_backup, CURRENT_REVISIONS["plates"])
    # Older installs could disable sparse detection storage. Re-reading the same saved
    # JPEG is not a multi-frame repair: rebuild just those recordings' missing tracks.
    sample_count = (
        select(func.count(Detection.id))
        .where(Detection.tracked_object_id == TrackedObject.id)
        .correlate(TrackedObject)
        .scalar_subquery()
    )
    alternative_to_saved = (
        select(Detection.id)
        .where(
            Detection.tracked_object_id == TrackedObject.id,
            func.abs(Detection.t_offset_s - TrackedObject.best_frame_offset_s) >= 0.5,
        )
        .exists()
    )
    missing_samples = set(
        (
            await session.execute(
                select(TrackedObject.recording_id)
                .where(
                    TrackedObject.recording_id.in_([r.id for r in recordings]),
                    TrackedObject.class_label.in_(["car", "truck", "bus", "motorcycle"]),
                    TrackedObject.frame_count > 1,
                    TrackedObject.last_seen_offset_s - TrackedObject.first_seen_offset_s >= 0.5,
                    or_(
                        sample_count == 0,
                        and_(
                            TrackedObject.last_seen_offset_s - TrackedObject.first_seen_offset_s
                            >= 2,
                            sample_count < 2,
                            ~alternative_to_saved,
                        ),
                    ),
                )
                .distinct()
            )
        ).scalars()
    )
    for recording in recordings:
        stages = ["detection", "plates"] if recording.id in missing_samples else ["plates"]
        await invalidate_recordings(session, [recording.id], stages)
        recording.probe_json = {**(recording.probe_json or {}), "plate_repair_requested": target}
        await queue.enqueue(
            session,
            recording.id,
            kind=JobKind.REPROCESS,
            stages=stages,
            priority=BULK_PRIORITY,
            force=True,
        )
    log.info("queued automatic plate revalidation", recordings=len(recordings), target=target)
    return len(recordings)
