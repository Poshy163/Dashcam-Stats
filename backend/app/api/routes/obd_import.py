"""OBD storage visibility and deliberate manual recovery controls."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import joinedload, load_only

from app.api.deps import PaginationDep, RowId, SessionDep
from app.api.geometry import DEFAULT_MAX_GAP_S
from app.api.visibility import visible_revision
from app.core.metrics import timed_sample_format, timed_stream
from app.db.models import (
    Camera,
    CameraRole,
    Journey,
    OBDBundle,
    OBDBundleState,
    OBDDiagnostic,
    OBDDrive,
    OBDLoggerEvent,
    OBDSample,
    Recording,
    TelemetryPoint,
    utcnow,
)
from app.ingest.obd_bundle import (
    SAFE_DRIVE_ID,
    BundleError,
    bundle_path_for,
    file_sha256,
    store_validated_bundle,
    validate_bundle,
)
from app.ingest.obd_events import (
    EVENT_KINDS,
    EVENT_LEVELS,
    get_logger_event_status,
)
from app.ingest.obd_reconciliation import (
    SIGNALS,
    reconcile_drive_projection,
    specs_for_poll_plan,
)
from app.ingest.obd_storage import (
    move_to_quarantine,
    reconcile_orphan_bundles,
    redact,
    restore_from_quarantine,
    storage_claim_lock,
)
from app.ingest.obd_transfer import get_obd_transfer_status
from app.journeys.motion import assess_motion
from app.journeys.track import single_track
from app.obd import battery
from app.obd.camera_gps import camera_gps_check, recent_frozen_drives
from app.obd.carplay_outcome import drive_carplay_outcome
from app.obd.fuel import economy_coverage, fuel_consumption
from app.obd.ignition_coverage import ignition_coverage
from app.obd.recording_gaps import missing_duration_metadata, recording_gap_context
from app.obd.timing import pid_is_missing, response_time, row_is_live

router = APIRouter(prefix="/api/obd", tags=["obd"])


async def _quarantine_row(
    row: OBDBundle, path, error: Exception, *, was_quarantined: bool = False
) -> None:
    if was_quarantined:
        # Revalidation of an existing quarantine must not rotate the only recoverable
        # copy to a .bad archive and then try to move the now-missing source again.
        row.state = OBDBundleState.QUARANTINED.value
        row.failure_kind = "integrity"
        row.last_error = redact(error)
    else:
        try:
            await asyncio.to_thread(move_to_quarantine, path)
        except (BundleError, OSError) as move_error:
            row.state = OBDBundleState.FAILED.value
            row.failure_kind = "quarantine_io"
            row.last_error = redact(move_error)
        else:
            row.state = OBDBundleState.QUARANTINED.value
            row.failure_kind = "integrity"
            row.last_error = redact(error)
    row.updated_at = utcnow()


def _bundle(row: OBDBundle) -> dict[str, object]:
    return {
        "id": row.id,
        "drive_id": row.drive_id,
        "schema_version": row.schema_version,
        "bundle_sha256": row.bundle_hash,
        "filename": row.filename,
        "size_bytes": row.size_bytes,
        "vehicle_id": row.vehicle_id,
        "drive_started_at": row.drive_started_at.isoformat(),
        "drive_finished_at": row.drive_finished_at.isoformat(),
        "sample_count": row.sample_count,
        "diagnostic_count": row.diagnostic_count,
        "metadata_trusted": row.metadata_trusted,
        "state": row.state,
        "last_error": row.last_error,
        "failure_kind": row.failure_kind,
        "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        "duplicate": row.duplicate,
        "warnings": row.validation_warnings or [],
    }


def _logger_event(row: OBDLoggerEvent) -> dict[str, object]:
    """Public app evidence; hashed producer/session identities stay server-side."""
    return {
        "id": row.id,  # Stable across page shifts, even when two producers reuse a sequence.
        "sequence": row.sequence,
        "occurred_at": row.occurred_at.isoformat(),
        "received_at": row.received_at.isoformat(),
        "kind": row.kind,
        "level": row.level,
        "outcome": row.outcome,
        "reason_code": row.reason_code,
        "drive_id": row.drive_id,
        "metrics": row.metrics_json or {},
        "app_version_name": row.app_version_name,
        "app_version_code": row.app_version_code,
        "build_git_sha": row.build_git_sha,
    }


def _drive(
    row: OBDDrive, *, include_quality: bool = False, recording_context=None
) -> dict[str, object]:
    bundle = row.bundle
    summary = row.summary_json if isinstance(row.summary_json, dict) else {}
    matched_distance = summary.get("fuel_economy_distance_km")
    matched_time = summary.get("fuel_economy_duration_s")
    result: dict[str, object] = {
        "drive_id": row.drive_id,
        "vehicle_id": row.vehicle_id,
        "started_at": row.started_at.isoformat(),
        "finished_at": row.finished_at.isoformat(),
        "original_timezone": row.original_timezone,
        "start_reason": row.start_reason,
        "stop_reason": row.stop_reason,
        "obd_protocol": row.obd_protocol,
        # Keep the existing field truthful for API clients and expose the literal legacy
        # producer value separately. manifest_json itself is never rewritten.
        "completion_status": row.lifecycle_status,
        "producer_completion_status": row.completion_status,
        "lifecycle_status": row.lifecycle_status,
        "clean_end": row.clean_end,
        "interruption_reason": row.interruption_reason,
        "first_sample_at": row.first_sample_at.isoformat() if row.first_sample_at else None,
        "last_sample_at": row.last_sample_at.isoformat() if row.last_sample_at else None,
        "last_successful_response_at": (
            row.last_successful_response_at.isoformat() if row.last_successful_response_at else None
        ),
        "finalization_observed_at": (
            row.finalization_observed_at.isoformat() if row.finalization_observed_at else None
        ),
        "connection_loss_count": row.connection_loss_count,
        "gap_count": row.gap_count,
        "longest_gap_s": row.longest_gap_s,
        "data_completeness_percentage": row.data_completeness_percentage,
        "processing_status": row.processing_status,
        "last_processing_error": row.last_processing_error,
        "summary_source": row.summary_source,
        "summary_generated_at": (
            row.summary_generated_at.isoformat() if row.summary_generated_at else None
        ),
        "duration_s": row.duration_s,
        "distance_km": row.distance_km,
        "average_speed_kmh": row.average_speed_kmh,
        "maximum_speed_kmh": row.maximum_speed_kmh,
        "average_rpm": row.average_rpm,
        "maximum_rpm": row.maximum_rpm,
        "idle_duration_s": row.idle_duration_s,
        "estimated_fuel_used_l": row.estimated_fuel_used_l,
        "average_fuel_consumption_l_100km": (
            row.average_fuel_consumption_l_100km if matched_distance is not None else None
        ),
        "fuel_economy_distance_km": matched_distance,
        "fuel_economy_fuel_l": summary.get("fuel_economy_fuel_l"),
        "fuel_economy_duration_s": matched_time,
        "fuel_economy_coverage_pct": economy_coverage(matched_distance, row.distance_km),
        "fuel_economy_time_coverage_pct": economy_coverage(matched_time, row.duration_s),
        "maximum_coolant_temperature_c": row.maximum_coolant_temperature_c,
        "maximum_engine_load_pct": row.maximum_engine_load_pct,
        "missing_data_duration_s": row.missing_data_duration_s,
        "expected_sample_count": row.expected_sample_count,
        "received_sample_percentage": row.received_sample_percentage,
        "sample_count": row.sample_count,
        "error_count": row.error_count,
        "dtcs_observed": row.dtcs_observed or [],
        # The drive exists only after validation and registration have succeeded.
        "bundle_id": bundle.id,
        "bundle_filename": bundle.filename,
        "bundle_sha256": bundle.bundle_hash,
        "bundle_available": bool(bundle.metadata_trusted and bundle.verified_at),
        "bundle_download_url": (
            f"/api/obd/drives/{row.drive_id}/bundle"
            if bundle.metadata_trusted and bundle.verified_at
            else None
        ),
        "export_status": "available" if bundle.metadata_trusted else "incomplete",
        "backup_status": "verified" if bundle.verified_at else "pending",
        "copied_at": bundle.copied_at.isoformat() if bundle.copied_at else None,
        "verified_at": bundle.verified_at.isoformat() if bundle.verified_at else None,
        "stored_at": bundle.verified_at.isoformat() if bundle.verified_at else None,
        "storage_status": bundle.state,
        "bundle_error": bundle.last_error,
        "validation_warnings": bundle.validation_warnings or [],
        **missing_duration_metadata(row),
        "recording_gap_before": None,
        **(recording_context or {}),
    }
    if include_quality:
        result["gap_analysis"] = row.gap_analysis_json
    return result


def _series_sample(row: OBDSample, specs=SIGNALS) -> dict[str, object]:
    result: dict[str, object] = {
        "sample_id": row.sample_id,
        "t": row.captured_at.isoformat(),
        "sequence": row.sequence,
        "ecu_data_status": row.ecu_data_status,
        "quality": row.quality_json,
        "engine_rpm": row.engine_rpm,
        "vehicle_speed_kmh": row.vehicle_speed_kmh,
        "coolant_temperature_c": row.coolant_temperature_c,
        "intake_air_temperature_c": row.intake_air_temperature_c,
        "engine_load_pct": row.engine_load_pct,
        "throttle_position_pct": row.throttle_position_pct,
        "timing_advance_deg": row.timing_advance_deg,
        "mass_air_flow_g_s": row.mass_air_flow_g_s,
        "short_term_fuel_trim_pct": row.short_term_fuel_trim_bank_1_pct,
        "long_term_fuel_trim_pct": row.long_term_fuel_trim_bank_1_pct,
        "oxygen_sensor_1_voltage_v": row.oxygen_sensor_1_voltage_v,
        "oxygen_sensor_2_voltage_v": row.oxygen_sensor_2_voltage_v,
        "adapter_voltage_v": row.adapter_voltage_v,
        "estimated_fuel_rate_l_h": row.estimated_fuel_rate_l_h,
        "estimated_fuel_consumption_l_100km": row.estimated_fuel_consumption_l_100km,
        "mil_on": row.mil_on,
        "dtc_count": row.dtc_count,
    }
    result["provenance"] = {
        spec.name: spec.provenance for spec in specs if getattr(row, spec.attribute) is not None
    }
    return result


_SIGNAL_OUTPUT_ALIASES = {
    "short_term_fuel_trim_bank_1_pct": "short_term_fuel_trim_pct",
    "long_term_fuel_trim_bank_1_pct": "long_term_fuel_trim_pct",
}


def _selected_series_sample(row, specs) -> dict[str, object]:
    result = {
        "sample_id": row.sample_id,
        "t": row.captured_at.isoformat(),
        "sequence": row.sequence,
        "ecu_data_status": row.ecu_data_status,
        "quality": row.quality_json,
    }
    for spec in specs:
        result[_SIGNAL_OUTPUT_ALIASES.get(spec.attribute, spec.attribute)] = getattr(
            row, spec.attribute
        )
    result["provenance"] = {
        spec.name: spec.provenance for spec in specs if getattr(row, spec.attribute) is not None
    }
    return result


def _series_time(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        raise HTTPException(422, "Series time filters must include a timezone")
    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError):
        raise HTTPException(422, "Series time filter is outside the supported range") from None


def _source_window_row(row, specs, columns, *, start, end, require_timing):
    """Mask only the sampler's view; return the immutable original row to API clients.

    A row saved after ``end`` can contain an earlier reply in the requested window.
    Other replies outside that window must not displace its extrema during sampling.
    In-window null rows remain present so a full-resolution view preserves gap evidence.
    """
    view = SimpleNamespace(**{name: getattr(row, name) for name in columns}, source_row=row)
    any_visible = False
    for spec in specs:
        pid = (
            0x10 if spec.name in {"estimated_fuel_rate", "estimated_fuel_consumption"} else spec.pid
        )
        at = (
            response_time(row.captured_at, row.quality_json, pid, require_timing=require_timing)
            if pid is not None and spec.provenance != "static"
            else row.captured_at
        )
        visible = (
            getattr(row, spec.attribute) is not None
            and at is not None
            and (start is None or at >= start)
            and (end is None or at <= end)
            and row_is_live(row.ecu_data_status, row.quality_json)
            and (pid is None or not pid_is_missing(row.quality_json, pid))
        )
        if visible:
            any_visible = True
        else:
            setattr(view, spec.attribute, None)
    row_in_window = (start is None or row.captured_at >= start) and (
        end is None or row.captured_at <= end
    )
    return view if any_visible or row_in_window else None


class _SampleBuckets:
    """Bounded first/last/min/max sampling across every selected numeric signal."""

    def __init__(self, total: int, limit: int, attributes: list[str]):
        self.attributes = attributes
        self.capacity = 2 + 2 * len(attributes)
        buckets = max(1, limit // self.capacity)
        self.width = max(1, math.ceil(total / buckets))
        self.output = []
        self.first = self.last = None
        self.extrema = {}
        self.count = 0

    def add(self, row):
        if self.count and self.count % self.width == 0:
            self.emit()
        if self.first is None:
            self.first = row
        self.last = row
        for attribute in self.attributes:
            value = getattr(row, attribute)
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            low, high = self.extrema.get(attribute, (row, row))
            self.extrema[attribute] = (
                row if value < getattr(low, attribute) else low,
                row if value > getattr(high, attribute) else high,
            )
        self.count += 1

    def emit(self):
        if self.first is not None:
            rows = {row.sequence: row for row in (self.first, self.last)}
            for pair in self.extrema.values():
                rows.update({row.sequence: row for row in pair})
            self.output.extend(rows[key] for key in sorted(rows))
        self.first = self.last = None
        self.extrema = {}


@router.get("/drives", summary="List stored drives with their rollups")
async def list_drives(session: SessionDep, page: PaginationDep) -> dict[str, object]:
    total = int((await session.execute(select(func.count(OBDDrive.id)))).scalar() or 0)
    rows = (
        (
            await session.execute(
                select(OBDDrive)
                .options(joinedload(OBDDrive.bundle))
                .order_by(OBDDrive.started_at.desc(), OBDDrive.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )
    contexts = await recording_gap_context(session, rows)
    return {
        "items": [_drive(row, recording_context=contexts[row.id]) for row in rows],
        "total": total,
        "page": page.page,
        "page_size": page.page_size,
        "pages": page.pages(total),
    }


@router.get("/drives/summary", summary="Aggregate rollups across every stored drive")
async def drives_summary(session: SessionDep) -> dict[str, object]:
    economy_duration = OBDDrive.summary_json["fuel_economy_duration_s"].as_float()
    (
        count,
        distance,
        duration,
        idle,
        fuel,
        matched_fuel,
        matched_distance,
        matched_time,
        economy_drives,
        max_speed,
        max_rpm,
        max_coolant,
        samples,
    ) = (
        await session.execute(
            select(
                func.count(OBDDrive.id),
                func.sum(OBDDrive.distance_km),
                func.sum(OBDDrive.duration_s),
                func.sum(OBDDrive.idle_duration_s),
                func.sum(OBDDrive.estimated_fuel_used_l),
                func.sum(OBDDrive.summary_json["fuel_economy_fuel_l"].as_float()),
                func.sum(OBDDrive.summary_json["fuel_economy_distance_km"].as_float()),
                func.sum(economy_duration),
                func.count(economy_duration),
                func.max(OBDDrive.maximum_speed_kmh),
                func.max(OBDDrive.maximum_rpm),
                func.max(OBDDrive.maximum_coolant_temperature_c),
                func.sum(OBDDrive.sample_count),
            )
        )
    ).one()
    # Ordered single-row selects rather than min()/max() aggregates: SQLite hands an
    # aggregate over a typed datetime column back through the driver as its raw stored
    # string, sidestepping the UtcDateTime decoder.
    first = (
        await session.execute(
            select(OBDDrive.started_at).order_by(OBDDrive.started_at.asc()).limit(1)
        )
    ).scalar()
    last = (
        await session.execute(
            select(OBDDrive.finished_at).order_by(OBDDrive.finished_at.desc()).limit(1)
        )
    ).scalar()
    total_distance = float(distance or 0.0)
    if economy_drives != count:
        # Historical drives acquire the new summary in separate startup transactions.
        matched_fuel = matched_distance = matched_time = None
    return {
        "drive_count": int(count or 0),
        "total_distance_km": total_distance,
        "total_duration_s": float(duration or 0.0),
        "total_idle_duration_s": float(idle or 0.0),
        "total_fuel_used_l": float(fuel) if fuel is not None else (None if count else 0.0),
        "fuel_economy_fuel_l": matched_fuel,
        "fuel_economy_distance_km": matched_distance,
        "fuel_economy_duration_s": matched_time,
        "fuel_economy_coverage_pct": economy_coverage(matched_distance, distance),
        "fuel_economy_time_coverage_pct": economy_coverage(matched_time, duration),
        "average_fuel_consumption_l_100km": fuel_consumption(matched_fuel, matched_distance),
        "maximum_speed_kmh": float(max_speed) if max_speed is not None else None,
        "maximum_rpm": float(max_rpm) if max_rpm is not None else None,
        "maximum_coolant_temperature_c": (float(max_coolant) if max_coolant is not None else None),
        "total_sample_count": int(samples or 0),
        "first_drive_at": first.isoformat() if first else None,
        "last_drive_at": last.isoformat() if last else None,
    }


@router.get(
    "/drives/for-journey/{journey_id}",
    summary="The OBD drive that overlaps one footage journey, if any",
)
async def drive_for_journey(journey_id: RowId, session: SessionDep) -> dict[str, object]:
    journey = await session.get(Journey, journey_id)
    if journey is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Journey was not found")
    # Candidates by span overlap, best match by overlap length. Both sides are UTC, so a
    # dashcam journey and an OBD drive of the same trip overlap for essentially its whole
    # duration; anything touching the window at all is still offered, because the logger
    # starts on voltage and the camera on power — their edges rarely agree to the second.
    candidates = (
        (
            await session.execute(
                select(OBDDrive)
                .options(joinedload(OBDDrive.bundle))
                .where(
                    OBDDrive.started_at < journey.ended_at,
                    OBDDrive.finished_at > journey.started_at,
                )
            )
        )
        .scalars()
        .all()
    )
    best = None
    best_overlap = 0.0
    for row in candidates:
        overlap = (
            min(row.finished_at, journey.ended_at) - max(row.started_at, journey.started_at)
        ).total_seconds()
        if overlap > best_overlap:
            best, best_overlap = row, overlap
    contexts = await recording_gap_context(session, [best]) if best else {}
    response = {
        "drive": _drive(best, recording_context=contexts[best.id]) if best else None,
        "overlap_s": best_overlap if best else None,
    }
    if len(candidates) == 1 and _comparable_distance(best, journey, best_overlap):
        # A single engine log spanning two camera journeys is ambiguous in reverse.
        another_journey = await session.scalar(
            select(Journey.id)
            .where(
                Journey.id != journey_id,
                Journey.started_at < best.finished_at,
                Journey.ended_at > best.started_at,
            )
            .limit(1)
        )
        if another_journey is None and not await _camera_kept_moving(session, journey, best):
            response["matched_distance_km"] = best.distance_km
    return response


def _comparable_distance(drive: OBDDrive, journey: Journey, overlap_s: float) -> bool:
    # Footage may continue for many minutes after parking. Match its start and the
    # engine log's span rather than requiring these different end times to agree.
    duration = (drive.finished_at - drive.started_at).total_seconds()
    if (
        drive.bundle.state != OBDBundleState.STORED.value
        or drive.processing_status != "ready"
        or drive.distance_km is None
        or duration <= 0
        or overlap_s < duration * 0.9
        or abs((drive.started_at - journey.started_at).total_seconds()) > 90
    ):
        return False
    signals = (drive.gap_analysis_json or {}).get("signals") or []
    return any(
        signal.get("name") == "vehicle_speed"
        and signal.get("supported") is True
        and (signal.get("expected_observation_count") or 0) >= 3
        and (signal.get("coverage_percentage") or 0) >= 80
        for signal in signals
    )


async def _camera_kept_moving(session: SessionDep, journey: Journey, drive: OBDDrive) -> bool:
    # The cameras keep recording while parked. A trailing timestamp alone cannot
    # distinguish that normal tail from an engine log that stopped during the drive.
    cutoff = drive.finished_at + timedelta(seconds=DEFAULT_MAX_GAP_S)
    if journey.ended_at <= cutoff:
        return False
    fixes = (
        await session.execute(
            select(
                TelemetryPoint.recording_id,
                TelemetryPoint.t_offset_s,
                TelemetryPoint.captured_at,
                TelemetryPoint.lat,
                TelemetryPoint.lon,
                TelemetryPoint.speed_kmh,
                TelemetryPoint.breaks_segment,
                Recording.started_at,
                Camera.role,
            )
            .join(Recording, Recording.id == TelemetryPoint.recording_id)
            .outerjoin(Camera, Camera.id == Recording.camera_id)
            .where(
                TelemetryPoint.journey_id == journey.id,
                Recording.journey_id == journey.id,
                Recording.ignored.is_(False),
                visible_revision(Recording.telemetry_revision),
                or_(Recording.ended_at.is_(None), Recording.ended_at >= cutoff),
                TelemetryPoint.has_fix.is_(True),
                TelemetryPoint.lat.is_not(None),
                TelemetryPoint.lon.is_not(None),
            )
        )
    ).all()
    if not fixes:
        return False

    def tail_is_moving():
        starts = {row.recording_id: row.started_at for row in fixes}
        fronts = {row.recording_id for row in fixes if row.role == CameraRole.FRONT}
        tail = [point for point in single_track(fixes, starts, fronts) if point.at >= cutoff]
        return assess_motion(tail).evidence["status"] == "moving"

    return await asyncio.to_thread(tail_is_moving)


async def _journey_for_drive(session, drive: OBDDrive) -> dict[str, object] | None:
    candidates = (
        (
            await session.execute(
                select(Journey).where(
                    Journey.started_at < drive.finished_at,
                    Journey.ended_at > drive.started_at,
                )
            )
        )
        .scalars()
        .all()
    )
    best = None
    best_overlap = 0.0
    for row in candidates:
        overlap = (
            min(row.ended_at, drive.finished_at) - max(row.started_at, drive.started_at)
        ).total_seconds()
        if overlap > best_overlap:
            best, best_overlap = row, overlap
    if best is None:
        return None
    return {"id": best.id, "title": best.title, "overlap_s": best_overlap}


def _series_window(
    start: datetime | None, end: datetime | None
) -> tuple[datetime | None, datetime | None]:
    start, end = _series_time(start), _series_time(end)
    if start is not None and end is not None and end < start:
        raise HTTPException(422, "Series end must be at or after start")
    return start, end


async def _diagnostic_page(
    session: SessionDep,
    drive_db_id: int,
    start: datetime | None,
    end: datetime | None,
    diagnostic_page: int,
    diagnostic_page_size: int,
) -> dict[str, object]:
    # Unlike a sample, an event has no separate reply age. Use the exact
    # inclusive window. Undated events are visible only on the whole drive.
    diagnostic_filters = [OBDDiagnostic.drive_db_id == drive_db_id]
    if start is not None:
        diagnostic_filters.append(OBDDiagnostic.observed_at >= start)
    if end is not None:
        diagnostic_filters.append(OBDDiagnostic.observed_at <= end)
    diagnostic_total = int(
        await session.scalar(
            select(func.count()).select_from(OBDDiagnostic).where(*diagnostic_filters)
        )
        or 0
    )
    diagnostics = (
        (
            await session.execute(
                select(OBDDiagnostic)
                .where(*diagnostic_filters)
                .order_by(OBDDiagnostic.observed_at.asc().nulls_last(), OBDDiagnostic.id.asc())
                .offset((diagnostic_page - 1) * diagnostic_page_size)
                .limit(diagnostic_page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "diagnostic_total": diagnostic_total,
        "diagnostic_page": diagnostic_page,
        "diagnostic_pages": max(1, -(-diagnostic_total // diagnostic_page_size)),
        "diagnostics": [
            {
                "observed_at": row.observed_at.isoformat() if row.observed_at else None,
                "kind": row.kind,
                "payload": row.payload_json,
            }
            for row in diagnostics
        ],
    }


@router.get(
    "/drives/{drive_id}/diagnostics",
    summary="Page diagnostic events without reading drive samples",
)
async def drive_diagnostics(
    drive_id: str,
    session: SessionDep,
    start: datetime | None = None,
    end: datetime | None = None,
    diagnostic_page: int = Query(1, ge=1, le=1_000_000_000),
    diagnostic_page_size: int = Query(500, ge=1, le=1000),
) -> dict[str, object]:
    start, end = _series_window(start, end)
    drive_db_id = await session.scalar(select(OBDDrive.id).where(OBDDrive.drive_id == drive_id))
    if drive_db_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    return await _diagnostic_page(
        session, drive_db_id, start, end, diagnostic_page, diagnostic_page_size
    )


@router.get(
    "/drives/{drive_id}/series",
    summary="Full-resolution samples and diagnostic events for one drive",
)
async def drive_series(
    drive_id: str,
    session: SessionDep,
    start: datetime | None = None,
    end: datetime | None = None,
    signals: str | None = Query(None, max_length=2048),
    max_points: int | None = Query(None, ge=64, le=100_000),
    diagnostic_page: int = Query(1, ge=1, le=1_000_000_000),
    diagnostic_page_size: int = Query(500, ge=1, le=1000),
) -> dict[str, object]:
    start, end = _series_window(start, end)
    drive = (
        (
            await session.execute(
                select(OBDDrive)
                .options(joinedload(OBDDrive.bundle))
                .where(OBDDrive.drive_id == drive_id)
            )
        )
        .scalars()
        .first()
    )
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    raw_poll_plan = (
        drive.manifest_json.get("poll_plan_version")
        if isinstance(drive.manifest_json, dict)
        else None
    )
    _poll_plan_version, specs = specs_for_poll_plan(raw_poll_plan)
    if signals is not None:
        names = {name.strip() for name in signals.split(",") if name.strip()}
        known = {spec.name for spec in specs}
        if not names or names - known:
            raise HTTPException(422, "Select valid signal names from signal_metadata")
        specs = tuple(spec for spec in specs if spec.name in names)
    sample_filters = [OBDSample.drive_db_id == drive.id]
    if start is not None:
        sample_filters.append(OBDSample.captured_at >= start)
    if end is not None:
        try:
            latest_row = end + timedelta(seconds=60)
        except OverflowError:
            latest_row = datetime.max.replace(tzinfo=UTC)
        sample_filters.append(OBDSample.captured_at <= latest_row)
    total_samples = int(
        await session.scalar(select(func.count()).select_from(OBDSample).where(*sample_filters))
        or 0
    )
    attributes = [spec.attribute for spec in specs]
    # No raw_json: chart points use typed columns, so loading each complete producer
    # document wastes most of the allocation before downsampling can discard it.
    columns = {
        "sample_id",
        "sequence",
        "captured_at",
        "ecu_data_status",
        "quality_json",
        "adapter_voltage_v",
        "engine_rpm",
        "mil_on",
        "dtc_count",
        *attributes,
    }
    if signals is None:
        columns.update(spec.attribute for spec in SIGNALS)
    query = (
        select(OBDSample)
        .options(load_only(*(getattr(OBDSample, name) for name in columns)))
        .where(*sample_filters)
        .order_by(OBDSample.sequence.asc())
    )
    windowed = start is not None or end is not None
    sampled = not windowed and max_points is not None and total_samples > max_points
    sampler = _SampleBuckets(total_samples, max_points, attributes) if sampled else None
    samples = []
    voltages = []
    matched_samples = 0
    result = await session.stream_scalars(query.execution_options(yield_per=512))
    try:
        async for row in timed_stream(result):
            if row.adapter_voltage_v is not None and (
                (start is None or row.captured_at >= start)
                and (end is None or row.captured_at <= end)
            ):
                voltages.append(
                    battery.VoltageSample(row.captured_at, row.adapter_voltage_v, row.engine_rpm)
                )
            if windowed:
                row = _source_window_row(
                    row,
                    specs,
                    columns,
                    start=start,
                    end=end,
                    require_timing=_poll_plan_version == 8,
                )
                if row is None:
                    continue
                matched_samples += 1
                if sampler is None and max_points is not None and matched_samples > max_points:
                    sampler = _SampleBuckets(total_samples, max_points, attributes)
                    for retained in samples:
                        sampler.add(retained)
                    samples = []
            if sampler is not None:
                sampler.add(row)
            else:
                samples.append(row)
    finally:
        await result.close()
    if sampler is not None:
        sampler.emit()
        samples = sampler.output
    if windowed:
        total_samples = matched_samples
        sampled = sampler is not None
    with timed_sample_format():
        rendered_samples = [
            (
                _selected_series_sample(getattr(row, "source_row", row), specs)
                if signals is not None
                else _series_sample(getattr(row, "source_row", row), specs)
            )
            for row in samples
        ]
    contexts = await recording_gap_context(session, [drive], include_after=True)
    return {
        "drive": _drive(drive, include_quality=True, recording_context=contexts[drive.id]),
        "journey": await _journey_for_drive(session, drive),
        "units": drive.units,
        "signal_metadata": [
            {
                "name": spec.name,
                "label": spec.label,
                "pid": f"{spec.pid:02X}" if spec.pid is not None else None,
                "tier": spec.tier,
                "expected_cadence_s": spec.cadence_s,
                "provenance": spec.provenance,
                "discrete": spec.discrete,
            }
            for spec in specs
        ],
        # Two readings out of one number: what the alternator was doing while the engine
        # ran, and -- only if it stopped inside this drive -- what the battery's own
        # resting voltage implies. See :mod:`app.obd.battery` for why they cannot be mixed.
        "battery": await asyncio.to_thread(battery.estimate, voltages),
        "samples": rendered_samples,
        "sampling": {
            "total_sample_count": total_samples,
            "returned_sample_count": len(samples),
            "downsampled": sampled,
            "method": "minmax-per-bucket" if sampled else "full-resolution",
        },
        **await _diagnostic_page(
            session, drive.id, start, end, diagnostic_page, diagnostic_page_size
        ),
    }


@router.get("/drives/{drive_id}/ignition-coverage")
async def drive_ignition_coverage(drive_id: str, session: SessionDep) -> dict:
    drive = await session.scalar(select(OBDDrive).where(OBDDrive.drive_id == drive_id))
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    return await ignition_coverage(session, drive)


@router.get(
    "/drives/{drive_id}/camera-gps",
    summary="Whether the camera's GPS stamp agrees with the engine that the car moved",
)
async def drive_camera_gps(drive_id: str, session: SessionDep) -> dict:
    drive = await session.scalar(select(OBDDrive).where(OBDDrive.drive_id == drive_id))
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    return await camera_gps_check(session, drive)


@router.get(
    "/camera-gps/recent",
    summary="Drives of the last week whose camera GPS stamp looked frozen",
)
async def recent_camera_gps(session: SessionDep) -> dict:
    return {"frozen": await recent_frozen_drives(session)}


@router.get("/drives/{drive_id}/carplay-outcome")
async def carplay_outcome(drive_id: str, session: SessionDep) -> dict:
    drive = await session.scalar(select(OBDDrive).where(OBDDrive.drive_id == drive_id))
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    return await drive_carplay_outcome(session, drive)


@router.post(
    "/drives/{drive_id}/reprocess",
    summary="Idempotently rebuild one drive's lifecycle and completeness projection",
)
async def reprocess_drive(drive_id: str, session: SessionDep) -> dict[str, object]:
    drive = (
        (
            await session.execute(
                select(OBDDrive)
                .options(joinedload(OBDDrive.bundle))
                .where(OBDDrive.drive_id == drive_id)
            )
        )
        .scalars()
        .first()
    )
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    result = await reconcile_drive_projection(session, drive)
    contexts = await recording_gap_context(session, [drive], include_after=True)
    return {
        "result": result,
        "drive": _drive(drive, include_quality=True, recording_context=contexts[drive.id]),
    }


@router.get(
    "/drives/{drive_id}/bundle",
    summary="Download the immutable verified OBD bundle",
    response_class=FileResponse,
)
async def download_drive_bundle(drive_id: str, session: SessionDep) -> FileResponse:
    drive = (
        (
            await session.execute(
                select(OBDDrive)
                .options(joinedload(OBDDrive.bundle))
                .where(OBDDrive.drive_id == drive_id)
            )
        )
        .scalars()
        .first()
    )
    if drive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD drive was not found")
    row = drive.bundle
    if not row.metadata_trusted or row.verified_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Bundle has no verified server copy")
    try:
        path = bundle_path_for(row)
        digest, size = await asyncio.to_thread(file_sha256, path)
    except (BundleError, OSError) as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The verified bundle is not currently readable",
        ) from exc
    if digest != row.bundle_hash or size != row.size_bytes:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The server copy no longer matches its verified identity",
        )
    return FileResponse(
        path,
        media_type="application/zip",
        filename=row.filename,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/status", summary="OBD logger and backup status")
async def obd_status(session: SessionDep) -> dict[str, object]:
    grouped = (
        await session.execute(select(OBDBundle.state, func.count()).group_by(OBDBundle.state))
    ).all()
    counts = {state_name: int(count) for state_name, count in grouped}
    last_stored = (
        (
            await session.execute(
                select(OBDBundle)
                .where(OBDBundle.state == OBDBundleState.STORED.value)
                .order_by(OBDBundle.verified_at.desc(), OBDBundle.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    last_completed = (
        (
            await session.execute(
                select(OBDBundle)
                .where(OBDBundle.state == OBDBundleState.STORED.value)
                .order_by(OBDBundle.drive_finished_at.desc(), OBDBundle.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    last_error = (
        (
            await session.execute(
                select(OBDBundle)
                .where(OBDBundle.last_error.is_not(None))
                .order_by(OBDBundle.updated_at.desc(), OBDBundle.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    transfer = get_obd_transfer_status().snapshot()
    return {
        **transfer,
        "event_stream": get_logger_event_status().snapshot(),
        "counts": counts,
        "last_stored_drive": _bundle(last_stored) if last_stored else None,
        "last_completed_drive": _bundle(last_completed) if last_completed else None,
        "stored_drive_count": counts.get(OBDBundleState.STORED.value, 0),
        "duplicate_count": int(
            (
                await session.execute(
                    select(func.count(OBDBundle.id)).where(OBDBundle.duplicate.is_(True))
                )
            ).scalar()
            or 0
        ),
        "failed_count": counts.get(OBDBundleState.FAILED.value, 0)
        + counts.get(OBDBundleState.QUARANTINED.value, 0),
        "last_storage_error": last_error.last_error if last_error else None,
    }


@router.get("/events", summary="List privacy-safe lifecycle events mirrored from the OBD app")
async def list_logger_events(
    session: SessionDep,
    page: PaginationDep,
    drive_id: str | None = Query(None, min_length=1, max_length=64),
    kind: str | None = Query(None, min_length=1, max_length=32),
    level: str | None = Query(None, min_length=1, max_length=8),
    since: datetime | None = Query(None),
) -> dict[str, object]:
    if drive_id is not None and not SAFE_DRIVE_ID.fullmatch(drive_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Invalid OBD drive id")
    if kind is not None and kind not in EVENT_KINDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown app event kind")
    if level is not None and level not in EVENT_LEVELS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown app event level")
    if since is not None:
        if since.tzinfo is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Event time filter must include a timezone",
            )
        try:
            since = since.astimezone(UTC)
        except (OverflowError, ValueError) as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Event time filter is outside the supported range",
            ) from exc
        if since < datetime(2020, 1, 1, tzinfo=UTC) or since > utcnow() + timedelta(days=1):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Event time filter is outside the supported range",
            )

    filters = [
        OBDLoggerEvent.drive_id == drive_id if drive_id is not None else None,
        OBDLoggerEvent.kind == kind if kind is not None else None,
        OBDLoggerEvent.level == level if level is not None else None,
        OBDLoggerEvent.occurred_at >= since if since is not None else None,
    ]
    predicates = [item for item in filters if item is not None]
    query = select(OBDLoggerEvent)
    count_query = select(func.count(OBDLoggerEvent.id))
    if predicates:
        query = query.where(*predicates)
        count_query = count_query.where(*predicates)
    total = int((await session.execute(count_query)).scalar() or 0)
    rows = (
        (
            await session.execute(
                query.order_by(OBDLoggerEvent.occurred_at.desc(), OBDLoggerEvent.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [_logger_event(row) for row in rows],
        "total": total,
        "page": page.page,
        "page_size": page.page_size,
        "pages": page.pages(total),
    }


@router.get("/bundles", summary="List durable OBD bundle records")
async def list_bundles(
    session: SessionDep,
    page: PaginationDep,
    state_filter: str | None = Query(None, alias="state"),
) -> dict[str, object]:
    query = select(OBDBundle)
    count_query = select(func.count(OBDBundle.id))
    if state_filter is not None:
        allowed = {item.value for item in OBDBundleState}
        if state_filter not in allowed:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown OBD queue state")
        query = query.where(OBDBundle.state == state_filter)
        count_query = count_query.where(OBDBundle.state == state_filter)
    total = int((await session.execute(count_query)).scalar() or 0)
    rows = (
        (
            await session.execute(
                query.order_by(OBDBundle.drive_started_at.desc(), OBDBundle.id.desc())
                .offset(page.offset)
                .limit(page.page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [_bundle(row) for row in rows],
        "total": total,
        "page": page.page,
        "page_size": page.page_size,
        "pages": page.pages(total),
    }


@router.post("/bundles/{bundle_id}/validate", summary="Revalidate one server copy")
async def validate_one(bundle_id: RowId, session: SessionDep) -> dict[str, object]:
    row = await session.get(OBDBundle, bundle_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD bundle was not found")
    if row.state in {
        OBDBundleState.WAITING_FOR_BACKUP.value,
        OBDBundleState.COPYING.value,
        OBDBundleState.VALIDATING.value,
    }:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The bundle is currently being copied or validated",
        )
    original_state = row.state
    try:
        path = bundle_path_for(row)
    except (BundleError, OSError) as exc:
        path_error: Exception | None = exc
        path = None
    else:
        path_error = None
    # Claim with a committed compare-and-swap before touching the filesystem. This keeps
    # concurrent validation requests from moving or checking the same bytes at once.
    async with storage_claim_lock():
        claimed = await session.execute(
            update(OBDBundle)
            .where(OBDBundle.id == bundle_id, OBDBundle.state == original_state)
            .values(state=OBDBundleState.VALIDATING.value, updated_at=utcnow())
        )
        if not claimed.rowcount:
            await session.rollback()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "The bundle changed state before validation could claim it",
            )
        await session.commit()
    row = await session.get(OBDBundle, bundle_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "OBD bundle was not found")
    if path_error is not None or path is None:
        row.state = OBDBundleState.FAILED.value
        row.failure_kind = "local_path"
        row.last_error = redact(path_error)
        row.updated_at = utcnow()
        return {"valid": False, "bundle": _bundle(row)}
    was_quarantined = original_state == OBDBundleState.QUARANTINED.value
    try:
        checked = await asyncio.to_thread(validate_bundle, path)
    except (BundleError, OSError) as exc:
        await _quarantine_row(row, path, exc, was_quarantined=was_quarantined)
        return {"valid": False, "bundle": _bundle(row)}
    if row.metadata_trusted and checked.bundle_sha256 != row.bundle_hash:
        await _quarantine_row(
            row,
            path,
            BundleError("Verified bundle SHA-256 changed on disk"),
            was_quarantined=was_quarantined,
        )
        return {"valid": False, "bundle": _bundle(row)}
    was_untrusted = not row.metadata_trusted
    if was_untrusted:
        try:
            # Store from the still-recoverable path first. Keep the durable queue claim
            # in VALIDATING while committing the trusted identity and raw history: the
            # filesystem promotion below cannot share this database transaction, so a
            # crash must leave recovery with either quarantine+trusted or verified+trusted.
            row = await store_validated_bundle(session, checked)
            row.state = OBDBundleState.VALIDATING.value
            row.updated_at = utcnow()
            await session.commit()
        except BundleError as exc:
            row.state = (
                OBDBundleState.QUARANTINED.value if was_quarantined else OBDBundleState.FAILED.value
            )
            row.failure_kind = "registration"
            row.last_error = redact(exc)
            return {"valid": False, "bundle": _bundle(row)}
    else:
        row.verified_at = utcnow()
        row.validation_warnings = list(checked.warnings) or None
    if was_quarantined:
        try:
            await asyncio.to_thread(restore_from_quarantine, path)
        except (BundleError, OSError) as exc:
            row.state = OBDBundleState.QUARANTINED.value
            row.failure_kind = "quarantine_io"
            row.last_error = redact(exc)
            return {"valid": False, "bundle": _bundle(row)}
        row.state = OBDBundleState.STORED.value
        row.failure_kind = None
        row.last_error = None
    elif was_untrusted:
        # The trusted history was committed above while the row remained claimed. A
        # non-quarantined rejected copy is already in the verified directory, so only
        # the final durable queue transition remains.
        row.state = OBDBundleState.STORED.value
        row.failure_kind = None
        row.last_error = None
    elif row.state == OBDBundleState.VALIDATING.value:
        row.state = original_state
        row.updated_at = utcnow()
    drive = (
        await session.execute(select(OBDDrive).where(OBDDrive.bundle_id == row.id))
    ).scalar_one_or_none()
    if drive is not None:
        await reconcile_drive_projection(
            session,
            drive,
            summary_source=checked.summary_source,
        )
    # Commit the final state after filesystem promotion. A crash while VALIDATING leaves
    # the verified bytes and trusted metadata available for deliberate revalidation.
    await session.commit()
    return {"valid": True, "bundle": _bundle(row)}


@router.post("/storage/rebuild", summary="Register orphaned OBD bundles safely")
async def rebuild_storage() -> dict[str, int]:
    return await reconcile_orphan_bundles()
