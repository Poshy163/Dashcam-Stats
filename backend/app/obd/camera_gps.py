"""Does the camera's GPS stamp agree with the engine that the car moved?

Every journey's track, distance and speeds come from the GPS line the camera burns into
each frame. From 29 to 30 Nov 2026 that line froze: it read "0 km/h" and its position moved
about once a minute, so every drive in those two days measured 0 km, was classed as a
parked session and quietly vanished from the Journeys list. Android's own GNSS was healthy
the whole time -- the camera app had stopped refreshing its overlay -- and nothing noticed
for two days.

The OBD logger measures the same drives independently through the engine's speed sensor.
When the engine says the car spent minutes moving and the stamp almost never shows a speed,
the stamp is what is wrong. This compares the two over each drive and says so.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import and_, column, func, select, values

from app.core.logging import get_logger
from app.core.settings_service import get_settings_service
from app.db.models import (
    Int64,
    OBDDrive,
    OBDSample,
    Recording,
    StageState,
    TelemetryPoint,
    UtcDateTime,
)

log = get_logger(__name__)

#: Engine speed that counts as driving rather than creeping in a queue.
OBD_MOVING_KMH = 15.0
#: Stamp speed that counts as moving. Low, so that OCR rounding cannot hide real movement.
OVERLAY_MOVING_KMH = 5.0
#: Less engine-measured driving than this is too little to judge the stamp by.
MIN_OBD_MOVING_S = 120.0
#: Fewer stamp readings with a speed than this cannot carry a verdict either.
MIN_OVERLAY_READINGS = 60
#: The logger samples every few seconds; a longer silence is a gap, not driving.
MAX_SAMPLE_GAP_S = 10.0
#: The stamp is frozen when its moving share is below this fraction of the engine's. A
#: healthy stamp tracks the engine closely (both near 60 % on a typical drive); a frozen one
#: sits at or near zero. Tunnels and lost fixes remove readings, not speed, so they do not
#: pull a healthy drive anywhere near this.
FROZEN_RATIO = 0.2
#: Where among the moving readings the reported top speed is taken.
TOP_PERCENTILE = 0.95
#: Clips are one minute long; this catches one that began before the logger did.
CLIP_LEAD = timedelta(minutes=2)


def _top_speed(speeds: list[float]) -> float | None:
    """The 95th percentile of the readings that show movement, not the single highest.

    One misread digit is enough to turn 29 into 294: the first drive this check saw after
    going live reported a 294 km/h top speed on a 2.7 km run that never passed 70. The verdict
    never depended on it, but the drive page printed it.
    """
    moving = sorted(s for s in speeds if s >= OVERLAY_MOVING_KMH)
    if not moving:
        return max(speeds) if speeds else None
    return moving[int(TOP_PERCENTILE * (len(moving) - 1))]


def _status(
    obd_moving_s: float,
    obd_moving_share: float,
    readings: int,
    overlay_moving_share: float,
    pending: int,
) -> str:
    if obd_moving_s < MIN_OBD_MOVING_S:
        return "not_moving"
    if pending:
        # Judging on the clips processed so far compares the parked first minute against
        # the whole drive's engine speed and calls a healthy stamp frozen.
        return "pending"
    if readings < MIN_OVERLAY_READINGS:
        return "no_footage"
    if overlay_moving_share < FROZEN_RATIO * obd_moving_share:
        return "frozen"
    return "ok"


async def _engine_seconds(session, drive_ids: list[int]) -> dict[int, float]:
    """Stream one ordered batch, never carrying moving time across a drive boundary."""
    seconds = dict.fromkeys(drive_ids, 0.0)
    previous: tuple[int, datetime, float | None] | None = None
    samples = await session.stream(
        select(OBDSample.drive_db_id, OBDSample.captured_at, OBDSample.vehicle_speed_kmh)
        .where(OBDSample.drive_db_id.in_(drive_ids))
        .order_by(OBDSample.drive_db_id, OBDSample.captured_at, OBDSample.id)
        .execution_options(yield_per=1024)
    )
    try:
        async for drive_id, at, speed in samples:
            if (
                previous is not None
                and previous[0] == drive_id
                and speed is not None
                and previous[2] is not None
                and speed >= OBD_MOVING_KMH
                and previous[2] >= OBD_MOVING_KMH
            ):
                seconds[drive_id] += min((at - previous[1]).total_seconds(), MAX_SAMPLE_GAP_S)
            previous = (drive_id, at, speed)
    finally:
        await samples.close()
    return seconds


async def camera_gps_check(session, drive: OBDDrive) -> dict:
    """Compare the engine's moving time with the camera stamp's speeds over one drive.

    ``status`` is ``ok``, ``frozen``, ``pending`` (clips still being read), ``no_footage``,
    ``not_moving`` (too little driving to judge) or ``unknown`` (no time window).
    """
    start: datetime | None = drive.first_sample_at or drive.started_at
    end: datetime | None = drive.last_sample_at or drive.finished_at
    result: dict[str, object] = {
        "status": "unknown",
        "window_start": start.isoformat() if start else None,
        "window_end": end.isoformat() if end else None,
        "obd_moving_s": 0.0,
        "obd_moving_share": 0.0,
        "overlay_readings": 0,
        "overlay_moving_readings": 0,
        "overlay_moving_share": 0.0,
        "overlay_top_speed_kmh": None,
        "overlay_positions": 0,
        "recordings": 0,
        "pending_recordings": 0,
    }
    if start is None or end is None or end <= start:
        return result
    window_s = (end - start).total_seconds()

    obd_moving_s = (await _engine_seconds(session, [drive.id]))[drive.id]

    clips = (
        await session.execute(
            select(Recording.id, Recording.telemetry_state).where(
                Recording.started_at >= start - CLIP_LEAD,
                Recording.started_at <= end,
                Recording.ignored.is_(False),
            )
        )
    ).all()
    clip_ids = [row.id for row in clips]
    pending = sum(
        1 for row in clips if row.telemetry_state in (StageState.PENDING, StageState.RUNNING)
    )

    readings = moving = 0
    speeds: list[float] = []
    positions: set[tuple[float, float]] = set()
    for chunk in range(0, len(clip_ids), 500):
        rows = await session.execute(
            select(TelemetryPoint.speed_kmh, TelemetryPoint.lat, TelemetryPoint.lon).where(
                TelemetryPoint.recording_id.in_(clip_ids[chunk : chunk + 500]),
                TelemetryPoint.has_fix.is_(True),
                TelemetryPoint.captured_at >= start,
                TelemetryPoint.captured_at <= end,
            )
        )
        for speed, lat, lon in rows:
            if lat is not None and lon is not None:
                positions.add((round(lat, 4), round(lon, 4)))
            if speed is None:
                continue
            readings += 1
            moving += speed >= OVERLAY_MOVING_KMH
            speeds.append(speed)

    obd_share = min(1.0, obd_moving_s / window_s) if window_s else 0.0
    overlay_share = moving / readings if readings else 0.0
    result.update(
        status=_status(obd_moving_s, obd_share, readings, overlay_share, pending),
        obd_moving_s=round(obd_moving_s, 1),
        obd_moving_share=round(obd_share, 3),
        overlay_readings=readings,
        overlay_moving_readings=moving,
        overlay_moving_share=round(overlay_share, 3),
        overlay_top_speed_kmh=_top_speed(speeds),
        overlay_positions=len(positions),
        recordings=len(clip_ids),
        pending_recordings=pending,
    )
    return result


#: How far back the scheduled check and the recent summary look.
RECENT = timedelta(days=7)
# Four bind parameters per drive. Stay within even SQLite's old 999-variable limit.
_BATCH = 128
_CACHE_LIMIT = 512


class _Drive(NamedTuple):
    id: int
    drive_id: str
    started_at: datetime
    distance_km: float | None
    start: datetime
    end: datetime
    bundle_id: int
    created_at: datetime
    summary_generated_at: datetime | None
    sample_count: int
    stored_samples: int
    moving_samples: int
    last_sample_id: int | None


class _Stamp(NamedTuple):
    readings: int = 0
    moving: int = 0
    pending: bool = False
    newest_recording: int | None = None
    processed_at: datetime | None = None


# Only the latest week's most recent settled drives. Keep small immutable summaries,
# never sessions, mapped objects, raw positions, manifests or sample arrays.
_settled: dict[str, tuple[_Drive, _Stamp, str]] = {}


async def _stamps(session, drives: list[_Drive]) -> dict[int, _Stamp]:
    """One row per drive, even for overlapping windows or two simultaneous cameras.

    Use actual counts on each scan. A repair may change speeds or reject positions
    without changing the recording's revision. The detailed endpoint alone needs
    individual positions or percentile speeds.
    """
    windows = (
        values(
            column("drive", Int64),
            column("lead", UtcDateTime),
            column("begin_at", UtcDateTime),
            column("end_at", UtcDateTime),
        )
        .data([(d.id, d.start - CLIP_LEAD, d.start, d.end) for d in drives])
        .cte("windows")
    )
    # Keep the fix check in the aggregates. On SQLite, putting it in the join
    # can scan the entire drive's time range again for every matching clip.
    fix = TelemetryPoint.has_fix.is_(True)
    pending = Recording.telemetry_state.in_((StageState.PENDING, StageState.RUNNING))
    rows = await session.execute(
        select(
            windows.c.drive,
            func.count(TelemetryPoint.speed_kmh).filter(fix),
            func.count().filter(fix, TelemetryPoint.speed_kmh >= OVERLAY_MOVING_KMH),
            func.count().filter(pending) > 0,
            func.max(Recording.id),
            func.max(Recording.processed_at),
        )
        .select_from(windows)
        .join(
            Recording,
            and_(
                Recording.started_at.between(windows.c.lead, windows.c.end_at),
                Recording.ignored.is_(False),
            ),
        )
        # A pending clip has no points yet. Keep it in the group even then.
        .outerjoin(
            TelemetryPoint,
            and_(
                TelemetryPoint.recording_id == Recording.id,
                TelemetryPoint.captured_at.between(windows.c.begin_at, windows.c.end_at),
            ),
        )
        .group_by(windows.c.drive)
    )
    return {drive_id: _Stamp(*counts) for drive_id, *counts in rows}


#: Drives already warned about, kept in settings so a restart does not warn again. Every
#: restart used to re-log the whole week's frozen drives; two deploys in one night logged the
#: same eight warnings three times.
WARNED_KEY = "telemetry.camera_gps_warned"


def _warned() -> set[str]:
    try:
        raw = get_settings_service().get_nowait(WARNED_KEY)
    except Exception:
        return set()
    return set(str(raw or "").split())


async def _remember_warned(drive_ids: set[str]) -> None:
    try:
        await get_settings_service().set(WARNED_KEY, " ".join(sorted(drive_ids)), internal=True)
    except Exception as exc:
        # Losing this only means one repeated warning after the next restart.
        log.debug("could not record the warned drives", error=type(exc).__name__)


async def recent_frozen_drives(session, *, now: datetime | None = None) -> list[dict]:
    """Every drive of the last week whose stamp the engine contradicts, newest first.

    Compare each finished drive with its own matching footage. A pending stamp
    always gets another check. Warnings survive restarts, independently of caching.
    """
    cutoff = (now or datetime.now(UTC)) - RECENT
    # OBD bundles are immutable, but a drive can be re-imported or its effective
    # window adjusted. Include the bundle and sample evidence, not just its public ID.
    rows = await session.execute(
        select(
            OBDDrive.id,
            OBDDrive.drive_id,
            OBDDrive.started_at,
            OBDDrive.distance_km,
            func.coalesce(OBDDrive.first_sample_at, OBDDrive.started_at),
            func.coalesce(OBDDrive.last_sample_at, OBDDrive.finished_at),
            OBDDrive.bundle_id,
            OBDDrive.created_at,
            OBDDrive.summary_generated_at,
            OBDDrive.sample_count,
            func.count(OBDSample.id),
            func.count().filter(OBDSample.vehicle_speed_kmh >= OBD_MOVING_KMH),
            func.max(OBDSample.id),
        )
        .outerjoin(OBDSample, OBDSample.drive_db_id == OBDDrive.id)
        .where(OBDDrive.finished_at.is_not(None), OBDDrive.started_at >= cutoff)
        .group_by(OBDDrive.id)
        .order_by(OBDDrive.started_at.desc(), OBDDrive.id.desc())
    )
    drives = [_Drive(*row) for row in rows]
    frozen = []
    warned = _warned()
    newly_warned = False
    settled = {}
    for offset in range(0, len(drives), _BATCH):
        batch = [d for d in drives[offset : offset + _BATCH] if d.end > d.start]
        if not batch:
            continue
        stamps = await _stamps(session, batch)
        cached = {}
        for drive in batch:
            stamp = stamps.setdefault(drive.id, _Stamp())
            entry = _settled.get(drive.drive_id)
            if entry and entry[:2] == (drive, stamp):
                cached[drive.id] = entry[2]
        # Neither a pending stamp nor a stamp with insufficient readings can
        # trigger an alert. Both are checked from the live groups next time.
        missing = [
            d.id
            for d in batch
            if d.id not in cached
            and not stamps[d.id].pending
            and stamps[d.id].readings >= MIN_OVERLAY_READINGS
        ]
        seconds = await _engine_seconds(session, missing) if missing else {}
        for drive in batch:
            stamp = stamps[drive.id]
            verdict = cached.get(drive.id)
            if verdict is None:
                if drive.id not in seconds:
                    continue
                moving_s = seconds[drive.id]
                moving_share = min(1.0, moving_s / (drive.end - drive.start).total_seconds())
                overlay_share = stamp.moving / stamp.readings
                verdict = _status(moving_s, moving_share, stamp.readings, overlay_share, 0)
                if verdict == "frozen" and drive.drive_id not in warned:
                    warned.add(drive.drive_id)
                    newly_warned = True
                    log.warning(
                        "the camera's GPS stamp looked frozen while the engine said the car "
                        "was moving",
                        drive_id=drive.drive_id,
                        started_at=drive.started_at.isoformat(),
                        obd_moving_s=round(moving_s, 1),
                        overlay_moving_share=round(overlay_share, 3),
                    )
            if len(settled) < _CACHE_LIMIT:
                settled[drive.drive_id] = (drive, stamp, verdict)
            if verdict == "frozen":
                frozen.append(
                    {
                        "drive_id": drive.drive_id,
                        "started_at": drive.started_at.isoformat(),
                        "distance_km": drive.distance_km,
                    }
                )
    _settled.clear()
    _settled.update(settled)
    if newly_warned:
        # Only the week's drives: older ones can never be listed, so never warned again.
        await _remember_warned(warned & {drive.drive_id for drive in drives})
    return frozen


def forget_verdicts() -> None:
    """Testing hook: drop the per-process verdict cache."""
    _settled.clear()
