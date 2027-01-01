"""Recordings, journeys, plates, vehicles, jobs and search."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.encoders import jsonable_encoder
from pydantic import BeforeValidator
from sqlalchemy import (
    BigInteger,
    String,
    and_,
    case,
    cast,
    func,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.orm import aliased, load_only, selectinload

from app.ai.normalise_au import normalise
from app.api.deps import MAX_PAGE, Pagination, PaginationDep, RowId, RowIdFilter, SessionDep
from app.api.geometry import build_polyline_indices
from app.api.schemas import (
    JobOut,
    JourneyDetailOut,
    JourneyOut,
    MergeRequest,
    Paginated,
    PlateCorrectRequest,
    PlateMergeRequest,
    PlateObservationOut,
    PlateOut,
    PlatePatch,
    QueueStatsOut,
    RecordingEventPatch,
    RecordingNeighbourOut,
    RecordingNeighboursOut,
    RecordingOut,
    RecordingPage,
    ReprocessRequest,
    SearchResults,
    SplitRequest,
    TelemetryGpsCoverageOut,
    TelemetryPointOut,
    TelemetryQualityOut,
    TelemetryQualityRecordingOut,
    TrackedObjectOut,
    VehicleOut,
)
from app.api.visibility import (
    drive_filter,
    journey_has_visible_recording,
    plate_has_visible_observation,
    published_plate_observation,
    telemetry_quality_view,
    visible_revision,
)
from app.core.logging import get_logger
from app.core.paths import resolve_footage_path
from app.core.settings_service import get_settings_service, local_zone
from app.db.models import (
    Camera,
    CameraRole,
    JobKind,
    JobState,
    Journey,
    Plate,
    PlateObservation,
    ProcessingJob,
    Recording,
    RecordingState,
    StageState,
    TelemetryPoint,
    TrackedObject,
    Vehicle,
)
from app.journeys.builder import JourneyBuilder
from app.journeys.track import gps_distance_partial, single_track
from app.media.hevc_store import publication_lock
from app.pipeline.devices import device_summary, stage_devices
from app.pipeline.orchestrator import expand_stages
from app.pipeline.revisions import CURRENT_REVISIONS, INVALIDATED_REVISION
from app.workers import queue

log = get_logger(__name__)

router = APIRouter(prefix="/api", tags=["content"])


def _parse_date_filter(value):
    # Preserve the distinction before Pydantic turns a bare date into midnight. A full
    # timestamp at midnight is still an instant and must not expand into a whole day.
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return date.fromisoformat(value)
    return value


DateFilter = Annotated[datetime | date, BeforeValidator(_parse_date_filter)]


def _day_start(value: date | datetime) -> datetime:
    """Interpret a bare date as local midnight, in UTC.

    ``started_at`` is stored in UTC while the picker speaks the user's local time, and for
    Adelaide those differ by nine and a half hours. Comparing the raw value against UTC
    would slide every boundary by that much, so a date is anchored in the configured zone
    before being converted.

    The conversion is guarded because it is arithmetic on a calendar with ends. Stamping
    ``0001-01-01`` with a +9:30 zone and converting to UTC lands before ``datetime.min``
    and raises ``OverflowError`` -- which is an ``ArithmeticError``, so it slipped past the
    ``ValueError`` handler and returned 500. ``date_from=0001-01-01`` is not an attack; it
    is what a date picker sends when someone holds the up arrow.
    """
    if not isinstance(value, datetime):
        value = datetime.combine(value, datetime.min.time(), tzinfo=local_zone())
    elif value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    try:
        return value.astimezone(UTC)
    except (OverflowError, OSError, ValueError):
        raise ValueError(
            f"{value.date().isoformat()} is outside the range of dates this "
            "application can represent."
        ) from None


def _before_end_of(column, value: date | datetime):
    """Upper-bound condition for a date filter.

    A bare date means the whole of that day, so the bound becomes the start of the day
    after it, exclusive. ``<input type="date">`` sends ``2026-08-08``, which parses to
    midnight, and comparing ``<=`` against that excluded the entire day: picking a single
    date returned "No recordings match" while two dozen recordings sat under it.

    An explicit timestamp is left alone and stays inclusive. Someone who supplied a precise
    instant meant that instant, and silently widening it to the end of the day would be a
    different bug in the other direction.
    """
    if not isinstance(value, datetime):
        try:
            # Advance the calendar date before converting to UTC: daylight-saving days
            # contain 23 or 25 hours, so adding 24 hours in UTC shifts the boundary.
            return column < _day_start(value + timedelta(days=1))
        except OverflowError:
            # The other end of the calendar: 9999-12-31 has no day after it.
            raise ValueError(
                f"{value.isoformat()} is outside the range of dates this application can represent."
            ) from None
    return column <= _day_start(value)


async def _paginate(session, stmt, page, schema):
    total = int(
        (
            await session.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))
        ).scalar()
        or 0
    )
    rows = (
        (await session.execute(stmt.offset(page.offset).limit(page.page_size)))
        .scalars()
        .unique()
        .all()
    )
    return Paginated[schema](
        items=[schema.model_validate(r) for r in rows],
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


# --------------------------------------------------------------------------------------
# Recordings
# --------------------------------------------------------------------------------------


@router.get("/recordings", response_model=RecordingPage)
async def list_recordings(
    session: SessionDep,
    page: PaginationDep,
    camera_id: RowIdFilter = None,
    journey_id: RowIdFilter = None,
    state: str | None = None,
    has_gps: bool | None = None,
    has_detections: bool | None = None,
    availability: Literal["all", "available", "missing"] = "all",
    date_from: DateFilter | None = None,
    date_to: DateFilter | None = None,
    search: str | None = None,
    sort: str = Query("started_desc"),
):
    stmt = select(Recording).options(selectinload(Recording.camera))

    # Blacklisted footage stays directly addressable and can be deliberately selected
    # with state=hidden, but it does not clutter the normal library. Its real lifecycle
    # state remains intact (for example INVALID), because queue/recovery logic needs it.
    if state == "hidden":
        stmt = stmt.where(Recording.ignored.is_(True))
    else:
        stmt = stmt.where(Recording.ignored.is_(False))

    if camera_id is not None:
        stmt = stmt.where(Recording.camera_id == camera_id)
    if journey_id is not None:
        stmt = stmt.where(Recording.journey_id == journey_id)
    if state and state != "hidden":
        stmt = stmt.where(Recording.state == state)
    if has_gps is not None:
        stmt = stmt.where(Recording.has_gps.is_(has_gps))
    if has_detections is not None:
        condition = (Recording.vehicle_count > 0) | (Recording.plate_count > 0)
        stmt = stmt.where(condition if has_detections else ~condition)
    if date_from:
        stmt = stmt.where(Recording.started_at >= _day_start(date_from))
    if date_to:
        # Exclusive upper bound on the *next* day, not inclusive on midnight of this one.
        # The picker sends "2026-08-08", which parses to 00:00, so comparing `<=` against
        # it excluded the whole day: choosing a single date — the most obvious thing to do
        # with a date filter — returned "No recordings match. Adjust the filters, or run a
        # scan", telling the user their footage was not indexed while 24 recordings sat
        # under that date.
        stmt = stmt.where(_before_end_of(Recording.started_at, date_to))
    if search:
        stmt = stmt.where(Recording.filename.ilike(f"%{search}%"))

    order = {
        "started_desc": Recording.started_at.desc().nullslast(),
        "started_asc": Recording.started_at.asc().nullslast(),
        "size_desc": Recording.size_bytes.desc(),
        "plates_desc": Recording.plate_count.desc(),
        "vehicles_desc": Recording.vehicle_count.desc(),
    }.get(sort, Recording.started_at.desc().nullslast())

    # Count both groups in the original count pass so page changes and other filters
    # never mix a filtered total with global counts or load an extra page of clips.
    history = or_(Recording.file_missing.is_(True), Recording.state == RecordingState.DELETED)
    total, missing = (
        await session.execute(
            stmt.with_only_columns(func.count(Recording.id), func.count().filter(history))
        )
    ).one()
    available = total - missing
    if availability != "all":
        stmt = stmt.where(history if availability == "missing" else ~history)
        total = missing if availability == "missing" else available
    rows = await session.scalars(
        stmt.order_by(order, Recording.id.desc()).offset(page.offset).limit(page.page_size)
    )
    return RecordingPage(
        items=[RecordingOut.model_validate(row) for row in rows],
        total=total,
        available_count=available,
        history_count=missing,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


@router.get("/recordings/{recording_id}", response_model=RecordingOut)
async def get_recording(recording_id: RowId, session: SessionDep):
    recording = (
        await session.execute(
            select(Recording)
            .options(selectinload(Recording.camera))
            .where(Recording.id == recording_id)
        )
    ).scalar_one_or_none()
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    return RecordingOut.model_validate(recording)


@router.get("/recordings/{recording_id}/neighbours", response_model=RecordingNeighboursOut)
async def get_recording_neighbours(recording_id: RowId, session: SessionDep):
    """The previous and next clip from the same camera, in recording order.

    Dashcams write footage as a chain of fixed-length files, so the natural question in
    the viewer is "what happened just before/after this?" -- which the list page cannot
    answer without knowing which page the neighbour is on. The ordering matches the
    list's default (``started_at``, then id) so the two never disagree about what "next"
    means. Hidden footage is skipped, like everywhere else.
    """
    current = (
        await session.execute(
            select(Recording.id, Recording.camera_id, Recording.started_at).where(
                Recording.id == recording_id
            )
        )
    ).one_or_none()
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")

    base = select(Recording.id, Recording.filename, Recording.started_at).where(
        Recording.ignored.is_(False),
        Recording.camera_id == current.camera_id
        if current.camera_id is not None
        else Recording.camera_id.is_(None),
    )

    if current.started_at is None:
        # Nothing to order by but the id; keep to the other undated clips so a date is
        # never "after" an unknown one.
        base = base.where(Recording.started_at.is_(None))
        after = Recording.id > current.id
        before = Recording.id < current.id
        later = (Recording.id.asc(),)
        earlier = (Recording.id.desc(),)
    else:
        # The tuple lets SQLite seek into the camera/time index at the open clip.
        position = tuple_(Recording.started_at, Recording.id)
        after = position > (current.started_at, current.id)
        before = position < (current.started_at, current.id)
        later = (Recording.started_at.asc(), Recording.id.asc())
        earlier = (Recording.started_at.desc(), Recording.id.desc())

    next_row = (await session.execute(base.where(after).order_by(*later).limit(1))).one_or_none()
    prev_row = (await session.execute(base.where(before).order_by(*earlier).limit(1))).one_or_none()
    return RecordingNeighboursOut(
        previous=RecordingNeighbourOut.model_validate(prev_row) if prev_row else None,
        next=RecordingNeighbourOut.model_validate(next_row) if next_row else None,
    )


@router.get("/recordings/{recording_id}/telemetry", response_model=list[TelemetryPointOut])
async def get_telemetry(recording_id: RowId, session: SessionDep):
    recording = await session.get(Recording, recording_id)
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    rows = await session.scalars(
        select(TelemetryPoint)
        .join(Recording, Recording.id == TelemetryPoint.recording_id)
        .where(
            TelemetryPoint.recording_id == recording_id,
            visible_revision(Recording.telemetry_revision),
        )
        .order_by(TelemetryPoint.t_offset_s, TelemetryPoint.id)
    )
    points = []
    for row in rows:
        points.append(
            TelemetryPointOut.model_validate(row).model_copy(
                update={"raw_text": row.raw_text, "quality": telemetry_quality_view(row)}
            )
        )
    return points


@router.get("/recordings/{recording_id}/detections", response_model=list[TrackedObjectOut])
async def get_detections(recording_id: RowId, session: SessionDep):
    recording = await session.get(Recording, recording_id)
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    if recording.detection_revision == INVALIDATED_REVISION:
        return []
    rows = (
        (
            await session.execute(
                select(TrackedObject)
                .where(TrackedObject.recording_id == recording_id)
                .order_by(TrackedObject.first_seen_offset_s.asc())
            )
        )
        .scalars()
        .all()
    )
    return [TrackedObjectOut.model_validate(r) for r in rows]


@router.get("/recordings/{recording_id}/plates", response_model=list[PlateObservationOut])
async def get_recording_plates(recording_id: RowId, session: SessionDep):
    recording = await session.get(Recording, recording_id)
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    rows = (
        await session.execute(
            _published_observations()
            .where(PlateObservation.recording_id == recording_id)
            .order_by(PlateObservation.t_offset_s, PlateObservation.id)
        )
    ).all()
    return [_observation_out(obs, filename, camera) for obs, filename, camera in rows]


def _observation_out(obs: PlateObservation, filename: str | None, camera: str | None):
    data = PlateObservationOut.model_validate(obs)
    data.recording_filename = filename
    data.camera_name = camera
    metadata = obs.bbox or {}
    if metadata.get("recognition_method") == "distinct-frames-v1":
        data.recognition_method = metadata["recognition_method"]
        data.confirmation = metadata.get("confirmation")
        data.frames_checked = metadata.get("frames_checked")
        data.supporting_frame_offsets_s = metadata.get("supporting_frame_offsets_s")
    # Legacy preview mirroring did not necessarily match OCR. Only v4 records the actual
    # reading orientation, so do not present old preview metadata as verified OCR evidence.
    if metadata.get("orientation_method") == "per-crop-dual-ocr-v1":
        data.ocr_mirrored = metadata.get("mirrored")
        data.orientation_method = metadata["orientation_method"]
        data.orientation_margin = metadata.get("orientation_margin")
        data.normalisation_substitutions = metadata.get("normalisation_substitutions")
    return data


def _source_rows():
    # A lengthy journey can contain hundreds of full probe documents. Only
    # the source generation and availability fields participate in this edit.
    return select(Recording).options(
        load_only(
            Recording.id,
            Recording.rel_path,
            Recording.state,
            Recording.file_missing,
            Recording.ignored,
            Recording.size_bytes,
            Recording.mtime_ns,
            Recording.fingerprint,
            Recording.fingerprint_size_bytes,
            Recording.fingerprint_mtime_ns,
            Recording.journey_id,
        )
    )


def _recording_generation(recording: Recording):
    return (
        recording.rel_path,
        recording.size_bytes,
        recording.mtime_ns,
        recording.fingerprint,
        recording.journey_id,
    )


async def _ready_sources(session, recordings):
    """Verify the files before locking, then recheck their database generation."""
    expected = {}
    for recording in recordings:
        if await queue.source_available(recording):
            expected[recording.id] = _recording_generation(recording)
    if not expected:
        return []

    # Fence the final checks and the queue writes. PostgreSQL serialises retries
    # of different jobs for the same recording on the parent row. SQLite has
    # no row locks, so start its write transaction only after all file I/O.
    if session.get_bind().dialect.name == "sqlite":
        await (await session.connection()).exec_driver_sql("BEGIN IMMEDIATE")
    current = await session.scalars(
        _source_rows()
        .where(Recording.id.in_(expected), queue.available_recording())
        .order_by(Recording.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return [r for r in current if _recording_generation(r) == expected[r.id]]


async def _queue_reprocess(session, recording, stages, priority):
    # The worker verifies the source before changing published results.
    # A paused queue or a disconnected mount must leave published history intact.
    return await queue.enqueue(
        session,
        recording.id,
        kind=JobKind.REPROCESS,
        stages=stages,
        priority=priority,
        force=True,
        preserve_recording_state=recording.state == RecordingState.COMPLETED,
    )


@router.post("/recordings/{recording_id}/reprocess")
async def reprocess_recording(recording_id: RowId, body: ReprocessRequest, session: SessionDep):
    recording = await session.scalar(_source_rows().where(Recording.id == recording_id))
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    ready = await _ready_sources(session, [recording])
    job = await _queue_reprocess(session, ready[0], body.stages, 50) if ready else None
    if job is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Recording is hidden, unavailable or has changed. Rescan before reprocessing.",
        )
    return {
        "job_id": job.id,
        "stages": list(expand_stages(body.stages)),
        "paused": queue.is_paused(),
    }


@router.patch("/recordings/{recording_id}/event", response_model=RecordingOut)
async def patch_recording_event(
    recording_id: RowId, body: RecordingEventPatch, session: SessionDep
):
    rel_path = await session.scalar(select(Recording.rel_path).where(Recording.id == recording_id))
    if rel_path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    target = await asyncio.to_thread(resolve_footage_path, rel_path)
    try:
        # Deletion and file publication use this same non-blocking lock. Keep
        # it until the saved protection is visible to the next lock holder.
        with publication_lock(target):
            recording = await session.scalar(
                select(Recording)
                .options(selectinload(Recording.camera))
                .where(Recording.id == recording_id, Recording.rel_path == rel_path)
                .execution_options(populate_existing=True)
            )
            if recording is None or (
                body.protected and not await queue.source_available(recording)
            ):
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "Recording is unavailable or changed."
                )
            if body.protected is not None:
                recording.protected = body.protected
            if "event_type" in body.model_fields_set:
                recording.event_type = body.event_type.strip() if body.event_type else None
            if "event_notes" in body.model_fields_set:
                recording.event_notes = body.event_notes.strip() if body.event_notes else None
            result = RecordingOut.model_validate(recording)
            await session.commit()
            return result
    except TimeoutError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Recording is busy. Please retry.") from exc


#: Rows the Telemetry Health page lists. The counts above it are exact; this is the table.
_TELEMETRY_ISSUE_LIMIT = 250


def _telemetry_gps_incomplete():
    # Journey validation can reject previously accepted fixes after the original gap
    # rollup was written. Include the updated counters and coverage, not just gap runs.
    return or_(
        Recording.gps_gap_count > 0,
        Recording.gps_no_fix_count > 0,
        Recording.gps_ocr_gap_count > 0,
        Recording.gps_rejected_count > 0,
        func.coalesce(Recording.gps_point_count, 0)
        < func.coalesce(Recording.telemetry_point_count, 0),
    )


def _telemetry_status_case():
    """The four telemetry verdicts, as one SQL expression.

    Written in SQL rather than Python because the page it feeds is polled every ten
    seconds and the answer is four integers. Loading every non-ignored recording as a full
    ORM object to compute them -- sixty-odd columns each, a JSON column deserialised per
    row, all of it into the session identity map -- cost tens of megabytes of allocation
    per poll on a library of any size, and then discarded all but 250 of the results.

    The ladder is the same one the loop used, in the same order, so the two cannot drift:
    a stage that has not finished is *pending* whatever else the columns say; a stale
    revision is *degraded*; a recording that read points but never got a fix, and said so
    on every one of them, is *no_fix*; anything with a gap or a problem is *degraded*; the
    rest are *healthy*. Empty analyses and subsequently rejected fixes cannot count as
    healthy simply because their original gap/problem counters were zero.
    """
    return case(
        (Recording.telemetry_state != StageState.DONE, "pending"),
        # NULL-safe, and it has to be: `telemetry_revision` is nullable and a database
        # written before revisions existed carries NULL there. In Python `None != "..."` is
        # True; in SQL `NULL != '...'` is NULL, so such a row would fall through this rung
        # and be counted healthy -- while `outdated_stages`, which still compares in Python,
        # goes on treating it as outdated. The page and the reprocess button would disagree
        # about the same recording.
        (
            func.coalesce(Recording.telemetry_revision, "") != CURRENT_REVISIONS["telemetry"],
            "degraded",
        ),
        (
            and_(
                Recording.telemetry_point_count > 0,
                func.coalesce(Recording.gps_point_count, 0) == 0,
                Recording.gps_no_fix_count == Recording.telemetry_point_count,
            ),
            "no_fix",
        ),
        (
            or_(
                func.coalesce(Recording.telemetry_point_count, 0) <= 0,
                _telemetry_gps_incomplete(),
                Recording.telemetry_problem_count > 0,
            ),
            "degraded",
        ),
        else_="healthy",
    )


def _telemetry_issue_reasons(row) -> list[str]:
    if row.status == "pending":
        return ["analysis_pending"]
    if row.telemetry_revision != CURRENT_REVISIONS["telemetry"]:
        return ["analysis_outdated"]
    if not row.telemetry_point_count:
        return ["no_samples"]
    reasons = []
    for field, reason in (
        ("gps_no_fix_count", "gps_no_fix"),
        ("gps_ocr_gap_count", "gps_unreadable"),
        ("gps_rejected_count", "gps_rejected"),
    ):
        if getattr(row, field):
            reasons.append(reason)
    if not reasons and (
        row.gps_gap_count or (row.gps_point_count or 0) < row.telemetry_point_count
    ):
        reasons.append("gps_coverage_incomplete")
    if row.telemetry_problem_count:
        reasons.append("telemetry_warnings")
    return reasons


@router.get("/telemetry/quality", response_model=TelemetryQualityOut)
async def telemetry_quality(
    session: SessionDep,
    page: int = Query(1, ge=1, le=MAX_PAGE),
    page_size: int = Query(_TELEMETRY_ISSUE_LIMIT, ge=1, le=_TELEMETRY_ISSUE_LIMIT),
    reason: Literal[
        "analysis_pending",
        "analysis_outdated",
        "reviewed_legacy",
        "repair_needed",
        "no_samples",
        "gps_no_fix",
        "gps_unreadable",
        "gps_rejected",
        "gps_coverage_incomplete",
        "telemetry_warnings",
    ]
    | None = None,
    date_from: DateFilter | None = None,
    date_to: DateFilter | None = None,
):
    from app.pipeline import telemetry_repair as review

    visible = [
        Recording.ignored.is_(False),
        Recording.file_missing.is_(False),
        Recording.state != RecordingState.DELETED,
    ]
    if date_from is not None:
        visible.append(Recording.started_at >= _day_start(date_from))
    if date_to is not None:
        visible.append(_before_end_of(Recording.started_at, date_to))
    status_case = _telemetry_status_case()

    done = Recording.telemetry_state == StageState.DONE
    revision_current = (
        func.coalesce(Recording.telemetry_revision, "") == CURRENT_REVISIONS["telemetry"]
    )
    current = and_(done, revision_current)
    has_samples = func.coalesce(Recording.telemetry_point_count, 0) > 0
    measured = and_(current, has_samples)
    incomplete = _telemetry_gps_incomplete()
    warnings = Recording.telemetry_problem_count > 0
    reviewed_legacy = and_(
        done,
        ~revision_current,
        Recording.telemetry_review_state.in_([review.CHECKED, review.REPROCESSED]),
    )
    repair_needed = Recording.telemetry_review_state.in_(
        [
            review.SOURCE_PENDING,
            review.COPY_PENDING,
            review.SOURCE_REQUESTED,
            review.COPY_REQUESTED,
            review.STILL_SUSPECT,
        ]
    )
    issue_condition = status_case != "healthy"
    filtered_count = []
    if reason is not None:
        reason_conditions = {
            "analysis_pending": ~done,
            "reviewed_legacy": reviewed_legacy,
            "repair_needed": repair_needed,
            "analysis_outdated": and_(done, ~revision_current),
            "no_samples": and_(current, ~has_samples),
            "gps_no_fix": and_(measured, Recording.gps_no_fix_count > 0),
            "gps_unreadable": and_(measured, Recording.gps_ocr_gap_count > 0),
            "gps_rejected": and_(measured, Recording.gps_rejected_count > 0),
            "gps_coverage_incomplete": and_(
                measured,
                Recording.gps_no_fix_count == 0,
                Recording.gps_ocr_gap_count == 0,
                Recording.gps_rejected_count == 0,
                incomplete,
            ),
            "telemetry_warnings": and_(measured, warnings),
        }
        issue_condition = (
            reason_conditions[reason]
            if reason == "repair_needed"
            else and_(issue_condition, reason_conditions[reason])
        )
        filtered_count.append(func.count().filter(issue_condition).label("filtered_issues"))

    def total_when(condition, value=1):
        return func.coalesce(func.sum(case((condition, value), else_=0)), 0)

    # Read the visible library once for all tiles and the filtered page count.
    coverage = (
        (
            await session.execute(
                select(
                    func.count().label("total"),
                    func.count().filter(~done).label("pending"),
                    func.count().filter(status_case == "healthy").label("healthy"),
                    func.count().filter(status_case == "no_fix").label("no_fix"),
                    func.coalesce(func.sum(Recording.gps_gap_count), 0).label("total_gaps"),
                    func.coalesce(func.sum(Recording.gps_recovered_count), 0).label("paired"),
                    *filtered_count,
                    total_when(measured).label("recordings"),
                    total_when(measured, Recording.telemetry_point_count).label("total_points"),
                    total_when(measured, Recording.gps_point_count).label("accepted_points"),
                    total_when(measured, Recording.gps_no_fix_count).label("no_fix_points"),
                    total_when(measured, Recording.gps_ocr_gap_count).label(
                        "ocr_unreadable_points"
                    ),
                    total_when(measured, Recording.gps_rejected_count).label("rejected_points"),
                    total_when(and_(measured, ~incomplete)).label("full_coverage_recordings"),
                    total_when(and_(measured, incomplete)).label("gap_recordings"),
                    total_when(and_(measured, warnings)).label("warning_recordings"),
                    total_when(and_(measured, ~incomplete, warnings)).label(
                        "warning_only_recordings"
                    ),
                    total_when(measured, Recording.telemetry_problem_count).label(
                        "problem_samples"
                    ),
                    total_when(reviewed_legacy).label("reviewed_legacy_recordings"),
                    total_when(repair_needed).label("repair_needed_recordings"),
                    total_when(and_(done, ~revision_current)).label("outdated_recordings"),
                    total_when(and_(current, ~has_samples)).label("empty_recordings"),
                ).where(*visible)
            )
        )
        .mappings()
        .one()
    )
    issue_total = coverage.get("filtered_issues", coverage["total"] - coverage["healthy"])

    # And one bounded column query for the table, ordered by the same key the page sorts
    # on so the limit takes the worst rows rather than an arbitrary slice.
    rows = (
        await session.execute(
            select(
                Recording.id,
                Recording.filename,
                Recording.started_at,
                Recording.telemetry_revision,
                Recording.telemetry_review_state,
                Recording.telemetry_point_count,
                Recording.gps_point_count,
                Recording.gps_gap_count,
                Recording.gps_longest_gap_s,
                Recording.gps_recovered_count,
                Recording.gps_no_fix_count,
                Recording.gps_ocr_gap_count,
                Recording.gps_rejected_count,
                Recording.telemetry_problem_count,
                status_case.label("status"),
            )
            .where(*visible, issue_condition)
            .order_by(
                Recording.gps_longest_gap_s.desc(),
                Recording.telemetry_problem_count.desc(),
                Recording.telemetry_point_count.desc(),
                Recording.id.desc(),
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()

    issues = [
        TelemetryQualityRecordingOut(
            recording_id=row.id,
            review_state=row.telemetry_review_state,
            revision=row.telemetry_revision,
            filename=row.filename,
            started_at=row.started_at,
            points=row.telemetry_point_count,
            fixes=row.gps_point_count,
            gaps=row.gps_gap_count,
            longest_gap_s=row.gps_longest_gap_s,
            recovered=row.gps_recovered_count,
            real_gps_loss=row.gps_no_fix_count,
            ocr_unreadable=row.gps_ocr_gap_count,
            rejected=row.gps_rejected_count,
            problems=row.telemetry_problem_count,
            status=str(row.status),
            reasons=_telemetry_issue_reasons(row),
        )
        for row in rows
    ]
    return TelemetryQualityOut(
        recordings=coverage["total"],
        healthy=coverage["healthy"],
        degraded=coverage["total"] - coverage["pending"] - coverage["healthy"] - coverage["no_fix"],
        no_fix=coverage["no_fix"],
        pending=coverage["pending"],
        total_gaps=coverage["total_gaps"],
        paired_recoveries=coverage["paired"],
        reviewed_legacy_recordings=coverage["reviewed_legacy_recordings"],
        repair_needed_recordings=coverage["repair_needed_recordings"],
        outdated_recordings=coverage["outdated_recordings"],
        empty_recordings=coverage["empty_recordings"],
        gps_coverage=TelemetryGpsCoverageOut.model_validate(dict(coverage)),
        issue_total=issue_total,
        issue_limit=page_size,
        issue_page=page,
        issue_pages=max(1, -(-issue_total // page_size)),
        issues=issues,
    )


@router.get("/recordings/{recording_id}/export.json", response_model=None)
async def export_recording_metadata(recording_id: RowId, session: SessionDep) -> Response:
    recording = await session.get(Recording, recording_id, options=[selectinload(Recording.camera)])
    if recording is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found")
    # Use the same visibility rules and provenance fields as the viewer. The
    # recording is already in this session's identity map for both lookups.
    payload = {
        "recording": RecordingOut.model_validate(recording).model_dump(),
        "telemetry": await get_telemetry(recording_id, session),
        "plates": await get_recording_plates(recording_id, session),
    }
    stem = recording.filename.rsplit(".", 1)[0]
    return Response(
        json.dumps(jsonable_encoder(payload), indent=2),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{stem}-metadata.json"'},
    )


# --------------------------------------------------------------------------------------
# Journeys
# --------------------------------------------------------------------------------------


@router.get("/journeys", response_model=Paginated[JourneyOut])
async def list_journeys(
    session: SessionDep,
    page: PaginationDep,
    date_from: DateFilter | None = Query(
        None,
        description="Journeys starting on or after this date in the configured display timezone.",
    ),
    date_to: DateFilter | None = Query(
        None,
        description=(
            "Journeys starting on or before this date, including the whole local day. "
            "An explicit timestamp is an inclusive instant."
        ),
    ),
    has_gps: bool | None = None,
    sort: str = Query("started_desc"),
    include_parked: bool = Query(
        False,
        description=(
            "Include journeys that never became drives -- the parked sessions hidden by "
            "the speed thresholds under Journeys. Off by default; the detail page of one "
            "is always reachable by id regardless."
        ),
    ),
):
    if date_from is not None and date_to is not None:
        started_after = _day_start(date_from)
        if isinstance(date_to, datetime):
            reversed_range = started_after > _day_start(date_to)
        else:
            # A date upper bound includes the entire local day, even when date_from
            # is an instant later than its midnight. Compare in that same calendar.
            try:
                reversed_range = started_after.astimezone(local_zone()).date() > date_to
            except (OverflowError, OSError, ValueError):
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "date_from is outside the range of dates this application can represent.",
                ) from None
        if reversed_range:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "date_from must be on or before date_to",
            )

    stmt = select(Journey).where(journey_has_visible_recording())
    if not include_parked:
        # A parked session is a real grouping of real footage and not a drive. Hidden here
        # rather than never created, because the recordings still have to belong somewhere
        # and the retention rule needs the grouping to find the footage by.
        stmt = stmt.where(drive_filter())
    if date_from:
        stmt = stmt.where(Journey.started_at >= _day_start(date_from))
    if date_to:
        # Same inclusive-day handling as the recordings filter above.
        stmt = stmt.where(_before_end_of(Journey.started_at, date_to))
    if has_gps is not None:
        stmt = stmt.where(Journey.has_gps.is_(has_gps))

    order = {
        "started_desc": Journey.started_at.desc(),
        "started_asc": Journey.started_at.asc(),
        "distance_desc": Journey.distance_m.desc().nullslast(),
        "duration_desc": Journey.duration_s.desc(),
    }.get(sort, Journey.started_at.desc())

    return await _paginate(session, stmt.order_by(order, Journey.id.desc()), page, JourneyOut)


@router.get("/journeys/motion-quality")
async def journey_motion_quality(session: SessionDep):
    """Durable coverage of the automatic historical movement check."""
    from app.journeys.revalidation import motion_coverage

    return await motion_coverage(session)


@router.post("/journeys/rebuild")
async def rebuild_journeys(session: SessionDep):
    """Reconcile journey membership from retained analysis without scanning footage."""
    touched = await JourneyBuilder().rebuild(session)
    await session.flush()
    total = await session.scalar(select(func.count(Journey.id)))
    visible = select(func.count(Journey.id)).where(journey_has_visible_recording())
    return {
        "journeys_touched": touched,
        "total_journeys": int(total or 0),
        "visible_journeys": int(await session.scalar(visible) or 0),
        "visible_drives": int(await session.scalar(visible.where(drive_filter())) or 0),
    }


@router.get("/journeys/{journey_id}", response_model=JourneyDetailOut)
async def get_journey(journey_id: RowId, session: SessionDep):
    journey = (
        await session.execute(
            select(Journey).where(
                Journey.id == journey_id,
                journey_has_visible_recording(),
            )
        )
    ).scalar_one_or_none()
    if journey is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Journey not found")

    recordings = (
        (
            await session.execute(
                select(Recording)
                .options(selectinload(Recording.camera))
                .where(
                    Recording.journey_id == journey_id,
                    Recording.ignored.is_(False),
                    visible_revision(Recording.telemetry_revision),
                )
                .order_by(Recording.started_at.asc())
            )
        )
        .scalars()
        .all()
    )

    # The drive's path, assembled exactly the way the journey's own distance and start/end
    # markers are — one position per second, in time order, from whichever camera saw it.
    #
    # It used to be its own third answer: front camera only, ordered by clip. That drew
    # nothing at all for a stretch the front camera could not read, while the distance
    # counted both cameras and the markers came from a `captured_at` ordering, so the line,
    # the pins and the number beside them were each describing a different set of rows.
    # Sharing `single_track` is what stops them disagreeing.
    fixes = (
        await session.execute(
            select(
                TelemetryPoint.lat,
                TelemetryPoint.lon,
                TelemetryPoint.speed_kmh,
                TelemetryPoint.captured_at,
                TelemetryPoint.recording_id,
                TelemetryPoint.t_offset_s,
                # Carried onto the TrackPoint, so this view breaks the line in the same
                # places /api/map/routes does.
                TelemetryPoint.breaks_segment,
            )
            .join(Recording, Recording.id == TelemetryPoint.recording_id)
            .where(
                TelemetryPoint.journey_id == journey_id,
                TelemetryPoint.has_fix.is_(True),
                # The shared predicate rather than a hand-rolled copy of it. The inline
                # version this replaced was subtly weaker than the one every other route
                # uses, so a recording could be drawn here while being hidden everywhere
                # else.
                visible_revision(Recording.telemetry_revision),
                TelemetryPoint.lat.is_not(None),
                TelemetryPoint.lon.is_not(None),
            )
        )
    ).all()

    starts = {r.id: r.started_at for r in recordings}
    front_ids = {
        r.id for r in recordings if r.camera is not None and r.camera.role is CameraRole.FRONT
    }
    path = single_track(fixes, starts, front_ids)

    tolerance = float(get_settings_service().get_nowait("maps.route_simplify_m"))
    samples = [(float(p.lat), float(p.lon), p.at.timestamp()) for p in path]
    # Segments, not one line: the shared helper breaks the route wherever joining two
    # fixes would draw a road that was never taken. /api/map/routes has always done this;
    # the journey view had its own copy of a simplifier and none of the splitting, so the
    # same drive was drawn differently depending on which page asked for it.
    route = [
        [
            (
                round(path[i].lat, 6),
                round(path[i].lon, 6),
                path[i].recording_id,
                round(path[i].t_offset_s, 2),
            )
            for i in run
        ]
        for run in build_polyline_indices(
            samples, tolerance_m=tolerance, breaks=[p.breaks_segment for p in path]
        )
    ]

    if (journey.motion_json or {}).get("status") in {"unconfirmed", "unknown"}:
        route = []

    # Validate against JourneyOut, not JourneyDetailOut. They differ by one field, and that
    # field is the whole problem: JourneyDetailOut declares `recordings`, so validating the
    # ORM object against it makes Pydantic read `journey.recordings` — a lazy relationship —
    # while extracting attributes. Under the async engine that lazy load has no greenlet to
    # run in and raises MissingGreenlet, so *every* journey detail request failed with a 400
    # and the Journeys page led nowhere. Assigning the recordings on the next line came too
    # late; the read had already happened.
    detail = JourneyDetailOut(
        **JourneyOut.model_validate(journey).model_dump(),
        gps_distance_partial=gps_distance_partial(path, journey.started_at, journey.ended_at),
        recordings=[RecordingOut.model_validate(r) for r in recordings],
        route=route,
    )
    return detail


@router.post("/journeys/merge", response_model=JourneyOut)
async def merge_journeys(body: MergeRequest, session: SessionDep):
    merged = await JourneyBuilder().merge(session, body.journey_ids)
    if merged is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Need at least two valid journeys")
    return JourneyOut.model_validate(merged)


@router.post("/journeys/{journey_id}/split", response_model=list[JourneyOut])
async def split_journey(journey_id: RowId, body: SplitRequest, session: SessionDep):
    result = await JourneyBuilder().split(session, journey_id, body.at_recording_id)
    if result is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Cannot split there — the recording must be in this journey and not its first",
        )
    return [JourneyOut.model_validate(j) for j in result]


@router.post("/journeys/{journey_id}/reprocess")
async def reprocess_journey(journey_id: RowId, body: ReprocessRequest, session: SessionDep):
    if not await session.scalar(select(Journey.id).where(Journey.id == journey_id)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Journey not found")
    recordings = (
        await session.scalars(_source_rows().where(Recording.journey_id == journey_id))
    ).all()
    queued = 0
    for recording in await _ready_sources(session, recordings):
        if await _queue_reprocess(session, recording, body.stages, 60) is not None:
            queued += 1
    return {
        "queued": queued,
        "skipped": len(recordings) - queued,
        "stages": list(expand_stages(body.stages)),
        "paused": queue.is_paused(),
    }


# --------------------------------------------------------------------------------------
# Plates
# --------------------------------------------------------------------------------------


def _published_observations():
    return (
        select(PlateObservation, Recording.filename, Camera.name)
        .join(Recording, Recording.id == PlateObservation.recording_id)
        .join(Plate, Plate.id == PlateObservation.plate_id)
        .outerjoin(Camera, Camera.id == PlateObservation.camera_id)
        .where(published_plate_observation())
    )


@router.get("/plates/quality")
async def plate_quality(session: SessionDep):
    """Revision coverage by camera, including historical results awaiting repair.

    This checks processing provenance, not OCR ground truth. Keep missing/ignored files
    explicit so an operator cannot mistake an empty runnable queue for a complete repair.
    """
    from app.pipeline.plate_repair import validation_key

    revision = CURRENT_REVISIONS["plates"]
    target_key = validation_key()
    eligible = and_(
        Recording.ignored.is_(False),
        Recording.file_missing.is_(False),
        Recording.state != RecordingState.INVALID,
    )
    current = and_(
        Recording.plate_revision == revision,
        Recording.plate_state == StageState.DONE,
        Recording.probe_json["plate_validation_key"].as_string() == target_key,
    )
    rows = (
        await session.execute(
            select(
                Recording.camera_id,
                Camera.name,
                Camera.role,
                func.count().label("recordings"),
                func.sum(case((eligible, 1), else_=0)).label("eligible"),
                func.sum(case((and_(eligible, current), 1), else_=0)).label("current"),
                func.sum(
                    case((and_(eligible, Recording.plate_state == StageState.FAILED), 1), else_=0)
                ).label("failed"),
            )
            .outerjoin(Camera, Camera.id == Recording.camera_id)
            .group_by(Recording.camera_id, Camera.name, Camera.role)
        )
    ).all()
    observations = {
        row.camera_id: row
        for row in (
            await session.execute(
                select(
                    Recording.camera_id,
                    func.count().label("observations"),
                    func.sum(case((current, 1), else_=0)).label("current"),
                    func.sum(
                        case(
                            (
                                PlateObservation.bbox["orientation_method"].as_string()
                                == "per-crop-dual-ocr-v1",
                                1,
                            ),
                            else_=0,
                        )
                    ).label("checked"),
                )
                .join(Recording, Recording.id == PlateObservation.recording_id)
                .group_by(Recording.camera_id)
            )
        ).all()
    }
    cameras = []
    for row in rows:
        obs = observations.get(row.camera_id)
        cameras.append(
            {
                "camera_id": row.camera_id,
                "name": row.name,
                "role": row.role,
                "eligible_recordings": int(row.eligible),
                "current_recordings": int(row.current),
                "remaining_recordings": int(row.eligible - row.current),
                "failed_recordings": int(row.failed),
                "excluded_recordings": int(row.recordings - row.eligible),
                "observations": int(obs.observations) if obs else 0,
                "current_observations": int(obs.current or 0) if obs else 0,
                "orientation_checked_observations": int(obs.checked or 0) if obs else 0,
            }
        )
    return {
        "revision": revision,
        "validation_key": target_key,
        "auto_revalidate": bool(get_settings_service().get_nowait("plates.auto_revalidate")),
        "queue_paused": queue.is_paused(),
        "region": get_settings_service().get_nowait("plates.region"),
        "orientation_method": "per-crop-dual-ocr-v1",
        "cameras": cameras,
    }


@router.get("/plates", response_model=Paginated[PlateOut])
async def list_plates(
    session: SessionDep,
    page: PaginationDep,
    q: str | None = Query(None, description="Full or partial plate text"),
    flagged: bool | None = None,
    min_confidence: float | None = None,
    sort: str = Query("last_seen_desc"),
):
    stmt, count = _published_plates(q, flagged, min_confidence, sort, page=page)
    total = int(await session.scalar(count) or 0)
    rows = (await session.execute(stmt)).all() if page.offset < total else []
    return Paginated[PlateOut](
        items=await _plate_results(session, rows),
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


def _published_plates(
    q=None,
    flagged=None,
    min_confidence=None,
    sort="last_seen_desc",
    *,
    page: Pagination | None = None,
):
    filters = []
    if q:
        pattern = f"%{q.strip().upper().replace(' ', '')}%"
        filters.append(or_(Plate.normalised_text.like(pattern), Plate.display_text.like(pattern)))
    if flagged is not None:
        filters.append(Plate.flagged.is_(flagged))

    # Counting needs only the first matching observation. Narrow the aggregation
    # to matching identities before computing every visible sighting and date.
    visible_ids = select(Plate.id).where(*filters, plate_has_visible_observation(min_confidence))
    count = select(func.count()).select_from(visible_ids.subquery())
    grouped = _visible_plate_rollups()
    alpha_page = sort == "alpha" and page is not None
    if alpha_page:
        # Alphabetical order depends only on identity. Find the page before reading
        # all sightings. The membership test already covers visibility and confidence.
        selected = (
            visible_ids.order_by(Plate.normalised_text.asc(), Plate.id.desc())
            .offset(page.offset)
            .limit(page.page_size)
        )
        grouped = grouped.where(PlateObservation.plate_id.in_(selected))
    elif min_confidence is not None:
        # One qualifying visible read admits the identity. Its lower-confidence
        # sightings still contribute to its dates, counts and journey totals.
        grouped = grouped.where(PlateObservation.plate_id.in_(visible_ids))
    elif filters:
        grouped = grouped.where(PlateObservation.plate_id.in_(select(Plate.id).where(*filters)))
    rollups = grouped.subquery()
    stmt = select(Plate, rollups).join(rollups, rollups.c.plate_id == Plate.id)
    order = {
        "last_seen_desc": rollups.c.last_seen.desc().nullslast(),
        "first_seen_desc": rollups.c.first_seen.desc().nullslast(),
        "observations_desc": rollups.c.observations.desc(),
        "confidence_desc": rollups.c.confidence.desc(),
        "alpha": Plate.normalised_text.asc(),
    }.get(sort, rollups.c.last_seen.desc().nullslast())
    stmt = stmt.order_by(order, Plate.id.desc())
    if page is not None and not alpha_page:
        stmt = stmt.offset(page.offset).limit(page.page_size)
    return stmt, count


async def _plate_results(session, rows):
    return await _with_representative(
        session,
        [PlateOut.model_validate(row[0]) for row in rows],
        {row.plate_id: row for row in rows},
    )


async def _best_observations(session, plate_ids: list[int]) -> dict[int, PlateObservation]:
    """The highest-confidence observation for each plate, in one query.

    A window function rather than a query per plate. A page holds two dozen cards and this
    runs on every load, so the obvious loop is two dozen round trips for something the
    database can rank in a single pass.
    """
    if not plate_ids:
        return {}

    ranked = (
        select(
            PlateObservation,
            func.row_number()
            .over(
                partition_by=PlateObservation.plate_id,
                # Ties go to the earliest sighting. Without a tiebreak the choice was the
                # engine's: SQLite and PostgreSQL picked different photos for equal reads.
                order_by=(PlateObservation.ocr_confidence.desc(), PlateObservation.id),
            )
            .label("rank"),
        )
        .join(Recording, Recording.id == PlateObservation.recording_id)
        .join(Plate, Plate.id == PlateObservation.plate_id)
        .where(PlateObservation.plate_id.in_(plate_ids))
        .where(published_plate_observation())
        .subquery()
    )
    observations = (
        (await session.execute(select(aliased(PlateObservation, ranked)).where(ranked.c.rank == 1)))
        .scalars()
        .all()
    )
    return {obs.plate_id: obs for obs in observations}


async def _with_representative(
    session, items: list[PlateOut], visible_rollups: dict | None = None
) -> list[PlateOut]:
    """Only publish crops and totals drawn from visible observations."""
    if not items:
        return items
    plate_ids = [item.id for item in items]
    best = await _best_observations(session, plate_ids)
    if visible_rollups is None:
        visible_rollups = {
            row.plate_id: row
            for row in (
                await session.execute(
                    _visible_plate_rollups().where(PlateObservation.plate_id.in_(plate_ids))
                )
            ).all()
        }
    for item in items:
        observation = best.get(item.id)
        if observation is not None:
            item.representative_crop_path = observation.plate_crop_path
            item.representative_vehicle_path = observation.vehicle_crop_path
        rollup = visible_rollups.get(item.id)
        # The owner can still restore a dismissed plate by ID. Never fall
        # back to historical counters when it has no published observations.
        item.observation_count = int(rollup.observations) if rollup else 0
        item.journey_count = int(rollup.journeys) if rollup else 0
        item.first_seen_at = rollup.first_seen if rollup else None
        item.last_seen_at = rollup.last_seen if rollup else None
        item.best_confidence = float(rollup.confidence) if rollup else 0.0
    return items


def _visible_plate_rollups():
    """The same visible population for list filters, ordering, and displayed totals."""
    return (
        select(
            PlateObservation.plate_id,
            func.count(PlateObservation.id).label("observations"),
            func.count(func.distinct(PlateObservation.journey_id)).label("journeys"),
            func.min(PlateObservation.captured_at).label("first_seen"),
            func.max(PlateObservation.captured_at).label("last_seen"),
            func.max(PlateObservation.ocr_confidence).label("confidence"),
        )
        .join(Recording, Recording.id == PlateObservation.recording_id)
        .join(Plate, Plate.id == PlateObservation.plate_id)
        .where(published_plate_observation())
        .group_by(PlateObservation.plate_id)
    )


async def _attach_representative(session, plate: Plate) -> PlateOut:
    """Pick the highest-confidence observation's crops to represent one plate."""
    return (await _with_representative(session, [PlateOut.model_validate(plate)]))[0]


@router.get("/plates/{plate_id}", response_model=PlateOut)
async def get_plate(plate_id: RowId, session: SessionDep):
    plate = await session.get(Plate, plate_id)
    if plate is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plate not found")
    return await _attach_representative(session, plate)


@router.get("/plates/{plate_id}/observations", response_model=Paginated[PlateObservationOut])
async def get_plate_observations(plate_id: RowId, session: SessionDep, page: PaginationDep):
    base = (
        _published_observations()
        .where(PlateObservation.plate_id == plate_id)
        .order_by(PlateObservation.captured_at.desc().nullslast(), PlateObservation.id.desc())
    )
    total = int(
        await session.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    rows = (await session.execute(base.offset(page.offset).limit(page.page_size))).all()

    return Paginated[PlateObservationOut](
        items=[_observation_out(o, f, c) for o, f, c in rows],
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


@router.patch("/plates/{plate_id}", response_model=PlateOut)
async def patch_plate(plate_id: RowId, body: PlatePatch, session: SessionDep):
    plate = await session.get(Plate, plate_id)
    if plate is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plate not found")
    if body.flagged is not None:
        plate.flagged = body.flagged
    if body.notes is not None:
        plate.notes = body.notes
    if body.dismissed is not None:
        plate.dismissed = body.dismissed
    await session.flush()
    return await _attach_representative(session, plate)


async def _recount_plate(session, plate: Plate) -> None:
    row = (
        await session.execute(
            select(
                func.count(PlateObservation.id),
                func.min(PlateObservation.captured_at),
                func.max(PlateObservation.captured_at),
                func.count(func.distinct(PlateObservation.journey_id)),
                func.max(PlateObservation.ocr_confidence),
            ).where(PlateObservation.plate_id == plate.id)
        )
    ).one()
    plate.observation_count = int(row[0] or 0)
    plate.first_seen_at = row[1]
    plate.last_seen_at = row[2]
    plate.journey_count = int(row[3] or 0)
    plate.best_confidence = float(row[4] or 0.0)


async def _move_plate_observations(session, source_id: int, target: Plate) -> None:
    """Move complete observations, merging votes only for the same known track."""
    rows = (
        await session.scalars(
            select(PlateObservation)
            .where(PlateObservation.plate_id.in_((source_id, target.id)))
            .order_by(PlateObservation.id)
            .with_for_update()
        )
    ).all()
    # ON DELETE SET NULL erases a track link. Two such sightings in a clip
    # can be at entirely different times, so their null IDs prove nothing.
    existing = {
        (row.recording_id, row.tracked_object_id): row
        for row in rows
        if row.plate_id == target.id and row.tracked_object_id is not None
    }
    moving = []
    for observation in rows:
        if observation.plate_id != source_id:
            continue
        duplicate = existing.get((observation.recording_id, observation.tracked_object_id))
        if duplicate is not None:
            if duplicate.ocr_confidence >= observation.ocr_confidence:
                duplicate.vote_count += observation.vote_count
                await session.delete(observation)
                continue
            observation.vote_count += duplicate.vote_count
            await session.delete(duplicate)
        moving.append(observation)

    # Remove losing destination rows before re-keying the winners. The unique
    # track constraint is immediate, and ORM updates normally precede deletes.
    await session.flush()
    for observation in moving:
        observation.plate_id = target.id
        observation.normalised_text = target.normalised_text


@router.post("/plates/{plate_id}/correct", response_model=PlateOut)
async def correct_plate(plate_id: RowId, body: PlateCorrectRequest, session: SessionDep):
    plate = await session.get(Plate, plate_id)
    if plate is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plate not found")
    parsed = normalise(body.text, str(get_settings_service().get_nowait("plates.region")))
    if not parsed.normalised:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Plate text is not valid")
    target = (
        await session.execute(select(Plate).where(Plate.normalised_text == parsed.normalised))
    ).scalar_one_or_none()
    if target is not None and target.id != plate.id:
        await _move_plate_observations(session, plate.id, target)
        target.flagged = target.flagged or plate.flagged
        target.dismissed = target.dismissed or plate.dismissed
        target.notes = "\n".join(filter(None, (target.notes, plate.notes))) or None
        await session.delete(plate)
        plate = target
    else:
        plate.normalised_text = parsed.normalised
        plate.display_text = parsed.display_text
        plate.pattern_name = parsed.pattern_name
        plate.region = parsed.state_hint
        await session.execute(
            PlateObservation.__table__.update()
            .where(PlateObservation.plate_id == plate.id)
            .values(normalised_text=parsed.normalised)
        )
    await _recount_plate(session, plate)
    await session.flush()
    return await _attach_representative(session, plate)


@router.post("/plates/{plate_id}/merge", response_model=PlateOut)
async def merge_plate(plate_id: RowId, body: PlateMergeRequest, session: SessionDep):
    source = await session.get(Plate, plate_id)
    target = await session.get(Plate, body.target_plate_id)
    if source is None or target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plate not found")
    if source.id == target.id:
        return await _attach_representative(session, target)
    await _move_plate_observations(session, source.id, target)
    target.flagged = target.flagged or source.flagged
    target.dismissed = target.dismissed or source.dismissed
    target.notes = "\n".join(filter(None, (target.notes, source.notes))) or None
    await session.delete(source)
    await _recount_plate(session, target)
    await session.flush()
    return await _attach_representative(session, target)


# --------------------------------------------------------------------------------------
# Vehicles
# --------------------------------------------------------------------------------------


#: Classes shown on the Vehicles page by default. Tracking follows people and bicycles too,
#: and they are legitimate detections, but a page called Vehicles should not open on a list
#: of pedestrians.
_VEHICLE_CLASSES = ("car", "truck", "bus", "motorcycle")


def _sighting_out(track: TrackedObject, plate: PlateOut | None) -> VehicleOut:
    """One tracked object rendered as a vehicle sighting."""
    return VehicleOut(
        id=track.id,
        class_label=track.class_label,
        primary_plate=plate,
        # make/model/colour stay null: nothing in this pipeline classifies them, and
        # inventing them would be worse than leaving the fields empty.
        recording_id=track.recording_id,
        first_seen_offset_s=track.first_seen_offset_s,
        lat=track.lat,
        lon=track.lon,
        first_seen_at=track.first_seen_at,
        last_seen_at=track.last_seen_at,
        observation_count=track.frame_count,
        representative_crop_path=track.crop_path,
    )


async def _plates_for_tracks(session, track_ids: list[int]) -> dict[int, PlateOut]:
    """The plate read on each track, where one was."""
    if not track_ids:
        return {}
    rows = (
        await session.execute(
            select(PlateObservation.tracked_object_id, Plate)
            .join(Plate, Plate.id == PlateObservation.plate_id)
            .join(Recording, Recording.id == PlateObservation.recording_id)
            .where(PlateObservation.tracked_object_id.in_(track_ids), published_plate_observation())
            .order_by(PlateObservation.ocr_confidence.desc(), PlateObservation.id)
        )
    ).all()
    # Highest confidence first, so the first row seen for a track is the one to keep.
    found: dict[int, PlateOut] = {}
    plates: dict[int, PlateOut] = {}
    for track_id, plate in rows:
        if track_id not in found:
            if plate.id not in plates:
                plates[plate.id] = PlateOut.model_validate(plate)
            found[track_id] = plates[plate.id]
    await _with_representative(session, list(plates.values()))
    return found


@router.get("/vehicles", response_model=Paginated[VehicleOut])
async def list_vehicles(
    session: SessionDep,
    page: PaginationDep,
    class_label: str | None = None,
    date_from: DateFilter | None = None,
    date_to: DateFilter | None = None,
    has_plate: bool | None = None,
):
    """Vehicles actually seen, which live in ``tracked_objects``.

    This used to select from ``vehicles``, a table for *identity across sightings* that
    nothing in the pipeline has ever written a row to — re-identifying a car between drives
    is not implemented, and faking it would be worse than leaving it empty. So the page was
    structurally empty: it queried a table with no writer while 1,071 real sightings sat
    one table over, and the empty state told the user detection had not run.

    The table stays, because it is where re-identification would go. The page shows what
    exists today: one row per physical vehicle followed across a recording, which is what
    the UI already described itself as showing.
    """
    # Visible recordings as a semi-join, not a join. With a join SQLite walks recordings
    # and then sorts every qualifying sighting -- 1.2 M rows on the live library -- to
    # return one page. As an IN list it walks ix_tracks_vehicle_list instead, which holds
    # the class and time this filters and sorts on, so the count and the page are both
    # answered from the index. A recording id is unique, so no row can be doubled.
    visible_recordings = select(Recording.id).where(visible_revision(Recording.detection_revision))
    stmt = select(TrackedObject).where(
        TrackedObject.crop_path.is_not(None),
        TrackedObject.recording_id.in_(visible_recordings),
    )
    stmt = stmt.where(
        TrackedObject.class_label == class_label
        if class_label
        else TrackedObject.class_label.in_(_VEHICLE_CLASSES)
    )
    # Filters, because ten thousand sightings at 24 to a page is 420 pages of Next.
    if date_from:
        stmt = stmt.where(TrackedObject.first_seen_at >= _day_start(date_from))
    if date_to:
        stmt = stmt.where(_before_end_of(TrackedObject.first_seen_at, date_to))
    if has_plate is not None:
        # Discard unlinked reads before NOT IN. A single NULL would otherwise
        # prevent every unplated sighting from matching.
        plate_tracks = (
            select(PlateObservation.tracked_object_id)
            .join(Recording, Recording.id == PlateObservation.recording_id)
            .join(Plate, Plate.id == PlateObservation.plate_id)
            .where(PlateObservation.tracked_object_id.is_not(None), published_plate_observation())
        )
        plated = TrackedObject.id.in_(plate_tracks)
        stmt = stmt.where(plated if has_plate else ~plated)

    # SQLite's driver normally leaves consecutive SELECTs outside a read
    # transaction. Pin the count and reverse offset to the same snapshot.
    if session.get_bind().dialect.name == "sqlite" and page.offset:
        async with session.begin_nested():
            total, tracks = await _vehicle_page(
                session,
                stmt,
                page,
                visible_recordings,
                unfiltered=not (class_label or date_from or date_to or has_plate is not None),
            )
    else:
        total, tracks = await _vehicle_page(session, stmt, page, visible_recordings)
    plates = await _plates_for_tracks(session, [t.id for t in tracks])
    return Paginated[VehicleOut](
        items=[_sighting_out(t, plates.get(t.id)) for t in tracks],
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


async def _vehicle_page(session, stmt, page, visible_recordings, *, unfiltered=False):
    """Walk from the nearest end on deep unfiltered SQLite pages."""
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    if page.offset >= total:
        return total, []
    width = min(page.page_size, total - page.offset)
    from_end = total - page.offset - width
    newest = (TrackedObject.first_seen_at.desc().nullslast(), TrackedObject.id.desc())
    reverse = unfiltered and from_end < page.offset
    offset = from_end if reverse else page.offset
    if unfiltered and offset <= 100_000 and total > 10_000:
        # On the broad vehicle list SQLite otherwise uses the class/recording
        # indexes and sorts a million keys before applying LIMIT. Lossless casts
        # leave the timestamp + rowid index as its ordered access path. Keep the
        # covering plan for counts, wide middle offsets and selective filters.
        stmt = select(TrackedObject).where(
            TrackedObject.crop_path.is_not(None),
            cast(TrackedObject.recording_id, BigInteger).in_(visible_recordings),
            cast(TrackedObject.class_label, String).in_(_VEHICLE_CLASSES),
        )
    order = (
        (TrackedObject.first_seen_at.asc().nullsfirst(), TrackedObject.id.asc())
        if reverse
        else newest
    )
    page_ids = stmt.with_only_columns(TrackedObject.id).order_by(*order).offset(offset).limit(width)
    tracks = await session.scalars(
        select(TrackedObject).where(TrackedObject.id.in_(page_ids)).order_by(*newest)
    )
    return total, list(tracks)


@router.get("/vehicles/{vehicle_id}", response_model=VehicleOut)
async def get_vehicle(vehicle_id: RowId, session: SessionDep):
    """One sighting. Ids here are ``tracked_objects`` ids, matching the list above."""
    track = (
        await session.execute(
            select(TrackedObject)
            .join(Recording, Recording.id == TrackedObject.recording_id)
            .where(
                TrackedObject.id == vehicle_id,
                visible_revision(Recording.detection_revision),
            )
        )
    ).scalar_one_or_none()
    if track is not None:
        plates = await _plates_for_tracks(session, [track.id])
        return _sighting_out(track, plates.get(track.id))

    vehicle = await session.get(Vehicle, vehicle_id)
    if vehicle is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vehicle not found")
    return VehicleOut.model_validate(vehicle)


# --------------------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------------------


def _first_jobs_of_each_state(states: list[JobState], limit: int):
    """Ids of every job that could be among the first *limit* rows of the job list.

    The list's ordering is a ``CASE`` on the state followed by keys that differ per state,
    which no index can serve: to return six rows the database sorted every job it holds,
    fetching each one's recording to do it. The dashboard asks for those six rows every
    ten seconds, and the history runs to hundreds of thousands.

    Within one state the ordering is simple, though -- claim order for queued work, newest
    first for everything else -- and a row cannot be in the first *limit* of the whole list
    without being in the first *limit* of its own state. So each state contributes its
    own head, read straight off an index, and the full ordering then only has those few
    rows to arrange. Which rows come back, and in what order, is unchanged.

    "Newest" is ``coalesce(finished_at, started_at, queued_at)``. Jobs that have finished
    are read from the ``(state, finished_at)`` index; the ones that have not -- running
    work, and cancellations from before ``finished_at`` was always stamped -- are few, and
    are taken separately so that neither half needs the ``coalesce`` to be sorted.
    """
    job = aliased(ProcessingJob)
    recording = aliased(Recording)
    shown = or_(job.recording_id.is_(None), recording.ignored.is_(False))

    def head(state: JobState, *criteria, order: tuple):
        rows = (
            select(job.id)
            .outerjoin(recording, recording.id == job.recording_id)
            .where(job.state == state, shown, *criteria)
            .order_by(*order)
            .limit(limit)
            .subquery()
        )
        return select(rows.c.id)

    heads = []
    for state in states:
        if state is JobState.QUEUED:
            # `claim_next`'s keys, as in the list's own ordering below.
            heads.append(
                head(
                    state,
                    order=(
                        job.priority.asc(),
                        recording.started_at.is_(None).asc(),
                        recording.started_at.asc(),
                        job.queued_at.asc(),
                        func.coalesce(job.finished_at, job.started_at, job.queued_at).desc(),
                        job.id.desc(),
                    ),
                )
            )
            continue
        heads.append(
            head(
                state,
                job.finished_at.is_not(None),
                order=(job.finished_at.desc(), job.id.desc()),
            )
        )
        heads.append(
            head(
                state,
                job.finished_at.is_(None),
                order=(func.coalesce(job.started_at, job.queued_at).desc(), job.id.desc()),
            )
        )
    return union_all(*heads)


@router.get("/jobs", response_model=Paginated[JobOut])
async def list_jobs(session: SessionDep, page: PaginationDep, state: str | None = None):
    stmt = select(ProcessingJob, Recording.filename).outerjoin(
        Recording, Recording.id == ProcessingJob.recording_id
    )
    visible_job = or_(ProcessingJob.recording_id.is_(None), Recording.ignored.is_(False))
    stmt = stmt.where(visible_job)
    if state:
        stmt = stmt.where(ProcessingJob.state == state)

    try:
        states = [JobState(state)] if state else list(JobState)
    except ValueError:
        # Not a state. Left to the query below to report, exactly as it always has.
        states = None
    if states is not None:
        stmt = stmt.where(
            ProcessingJob.id.in_(_first_jobs_of_each_state(states, page.offset + page.page_size))
        )

    # Newest-queued-first put the running job at the bottom of a 2,000-row list.
    #
    # The queue claims work oldest-first, so ordering the list newest-first placed the job
    # actually running as far from page one as it is possible to be -- structurally, not by
    # coincidence. With a backlog of any size the Queue page showed fifty identical jobs
    # that had never started, the "Currently processing" panel rendered nothing, and the
    # Running tile directly above it said 2.
    recency = func.coalesce(
        ProcessingJob.finished_at, ProcessingJob.started_at, ProcessingJob.queued_at
    )
    state_rank = case(
        (ProcessingJob.state == JobState.RUNNING, 0),
        (ProcessingJob.state == JobState.FAILED, 1),
        (ProcessingJob.state == JobState.QUEUED, 2),
        # Completed and cancelled rows are history. In particular, a second bulk request
        # can supersede hundreds of queued jobs at once; putting that history before the
        # replacement queue made the page look as though every job had been cancelled and
        # nothing was going to run, even while the workers were active above it.
        else_=3,
    )
    stmt = stmt.order_by(
        state_rank,
        # Pending work reads in the order it will be claimed, so the top of that section
        # is what runs next; everything else reads newest first.
        #
        # These are `claim_next`'s keys, in its order, and they have to be: `queued_at`
        # alone agrees with the claim only while nothing is added after the queue is built.
        # The thumbnail-first pass adds constantly -- each thumbnail job creates its
        # recording's analysis job as it finishes -- so on the live library ten recordings
        # were being listed at the bottom of a nine-hundred-row queue while the claim was
        # about to run them from the middle of it. The page said one thing and the queue
        # did another, which is the whole complaint the ordering was meant to answer.
        case((ProcessingJob.state == JobState.QUEUED, ProcessingJob.priority), else_=None).asc(),
        case(
            (ProcessingJob.state == JobState.QUEUED, Recording.started_at.is_(None)), else_=None
        ).asc(),
        case((ProcessingJob.state == JobState.QUEUED, Recording.started_at), else_=None).asc(),
        case((ProcessingJob.state == JobState.QUEUED, ProcessingJob.queued_at), else_=None).asc(),
        recency.desc(),
        ProcessingJob.id.desc(),
    )

    if states is None:
        count_stmt = (
            select(func.count(ProcessingJob.id))
            .outerjoin(Recording, Recording.id == ProcessingJob.recording_id)
            .where(visible_job, ProcessingJob.state == state)
        )
        total = int((await session.execute(count_stmt)).scalar() or 0)
    else:
        counts = await queue.visible_counts(session)
        total = counts.get(states[0], 0) if state else sum(counts.values())

    rows = (await session.execute(stmt.offset(page.offset).limit(page.page_size))).all()
    items = []
    for job, filename in rows:
        out = JobOut.model_validate(job)
        out.recording_filename = filename
        if job.state == JobState.COMPLETED:
            out.stage_devices = stage_devices(job.result)
            if out.stage_devices:
                out.inference_device = device_summary(out.stage_devices.values())
        items.append(out)

    return Paginated[JobOut](
        items=items,
        total=total,
        page=page.page,
        page_size=page.page_size,
        pages=page.pages(total),
    )


@router.get("/jobs/stats", response_model=QueueStatsOut)
async def job_stats(session: SessionDep):
    return QueueStatsOut(**await queue.stats(session))


@router.post("/jobs/pause", response_model=QueueStatsOut)
async def pause_queue(session: SessionDep):
    queue.pause()
    return QueueStatsOut(**await queue.stats(session))


@router.post("/jobs/resume", response_model=QueueStatsOut)
async def resume_queue(session: SessionDep):
    queue.resume()
    return QueueStatsOut(**await queue.stats(session))


@router.post("/jobs/retry-failed")
async def retry_failed_jobs(session: SessionDep):
    return {"retried": await queue.retry_failed(session)}


@router.post("/jobs/{job_id}/retry", response_model=JobOut)
async def retry_job(job_id: RowId, session: SessionDep):
    job = await session.get(ProcessingJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    retryable = (JobState.FAILED, JobState.CANCELLED)
    if job.state not in retryable:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Only failed or cancelled jobs can be retried."
        )
    if job.recording_id is not None:
        recording = await session.scalar(_source_rows().where(Recording.id == job.recording_id))
        if recording is None or not await _ready_sources(session, [recording]):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Recording is hidden, unavailable or has changed."
            )

    sibling = aliased(ProcessingJob)
    live = (
        select(sibling.id)
        .where(
            sibling.recording_id == ProcessingJob.recording_id,
            sibling.id != ProcessingJob.id,
            sibling.state.in_((JobState.QUEUED, JobState.RUNNING)),
        )
        .exists()
    )
    retried = await session.scalar(
        update(ProcessingJob)
        .where(
            ProcessingJob.id == job_id,
            ProcessingJob.recording_id == job.recording_id,
            ProcessingJob.state.in_(retryable),
            ~live,
        )
        .values(**queue.retry_values(datetime.now(UTC)))
        .returning(ProcessingJob)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    if retried is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The job changed or this recording already has active work."
        )
    return JobOut.model_validate(retried)


# `response_model=None` is load-bearing, not decoration. FastAPI infers the response model
# from the return annotation, and a bare `-> None` yields `NoneType` -- a class object, so
# truthy -- which trips its "204 must not have a response body" assertion *at import time*
# and takes the whole app down before it serves anything. Returning an explicit Response
# and suppressing the inferred model keeps this working across FastAPI versions.
@router.delete(
    "/jobs/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def cancel_job(job_id: RowId, session: SessionDep) -> Response:
    if not await queue.cancel(session, job_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found or already finished")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------------------


@router.get("/search", response_model=SearchResults)
async def search(session: SessionDep, q: str = Query(..., min_length=1)):
    term = q.strip()
    results = SearchResults()

    plates, _ = _published_plates(q=term)
    results.plates = await _plate_results(session, (await session.execute(plates.limit(20))).all())

    results.recordings = [
        RecordingOut.model_validate(r)
        for r in (
            await session.execute(
                select(Recording)
                .options(selectinload(Recording.camera))
                .where(Recording.filename.ilike(f"%{term}%"), Recording.ignored.is_(False))
                .order_by(Recording.started_at.desc().nullslast())
                .limit(20)
            )
        ).scalars()
    ]

    # A bare date is the most natural way to look for a drive, so try to read the term as
    # one before falling back to nothing.
    journey_stmt = (
        select(Journey)
        .where(journey_has_visible_recording())
        .order_by(Journey.started_at.desc())
        .limit(20)
    )
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y%m%d"):
        try:
            day = datetime.strptime(term, fmt)
        except ValueError:
            continue
        # Added to the base statement, not a fresh one: replacing it dropped the
        # `journey_has_visible_recording()` restriction the title branch keeps, so searching a date
        # was the one way to reach journeys every other route hides.
        journey_stmt = journey_stmt.where(
            Journey.started_at >= _day_start(day.date()),
            _before_end_of(Journey.started_at, day.date()),
        )
        break
    else:
        journey_stmt = journey_stmt.where(Journey.title.ilike(f"%{term}%"))

    results.journeys = [
        JourneyOut.model_validate(j) for j in (await session.execute(journey_stmt)).scalars()
    ]
    return results
