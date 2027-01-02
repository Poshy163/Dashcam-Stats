"""Per-ignition CarPlay milestones. Missing telemetry never establishes a failed connection."""

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import OBDCarPlayObservation as Observation
from app.db.models import OBDDrive, OBDLoggerEvent

_ACTIONS = {"early_retry", "waiting_connect", "waiting_cycle"}


async def _window(
    session: AsyncSession, drive: OBDDrive
) -> tuple[str, datetime, datetime, int | None] | None:
    event = OBDLoggerEvent
    anchor = or_(
        event.kind == "obd.poll_health",
        and_(event.kind == "drive.lifecycle", event.reason_code == "engine_detected"),
    )
    anchors = (
        await session.execute(
            select(event.source_id_hash, event.session_id_hash)
            .where(event.drive_id == drive.drive_id, anchor)
            .distinct()
            .limit(2)
        )
    ).all()
    if len(anchors) != 1:
        return None
    source, boot = anchors[0]
    # Read only this logger session. Inspect sequence continuity around ACC broadcasts,
    # including before OBD starts, and collapse repeated ACC-on messages from one wake.
    session_filter = (event.source_id_hash == source, event.session_id_hash == boot)
    last_off = await session.scalar(
        select(event.occurred_at)
        .where(
            *session_filter,
            event.kind == "app.service",
            event.outcome == "observed",
            event.reason_code == "acc_off",
            event.occurred_at < drive.started_at,
        )
        .order_by(event.occurred_at.desc())
        .limit(1)
    )
    lower = drive.started_at - timedelta(days=1)
    if last_off is not None:
        lower = max(lower, last_off)
    # Inspect the first later row as well. A sequence gap there invalidates a tail
    # which would otherwise silently span a lost power transition.
    following = await session.scalar(
        select(event.occurred_at)
        .where(*session_filter, event.occurred_at > drive.finished_at)
        .order_by(event.occurred_at)
        .limit(1)
    )
    events = await session.stream(
        select(event.occurred_at, event.sequence, event.kind, event.outcome, event.reason_code)
        .where(
            *session_filter,
            event.occurred_at.between(lower, following or drive.finished_at),
        )
        .order_by(event.sequence)
        .execution_options(yield_per=512)
    )
    ignition = previous = None
    stop = drive.finished_at
    off_sequence = None
    try:
        async for row in events:
            at = row.occurred_at
            if previous is not None and (
                row.sequence != previous.sequence + 1 or at < previous.occurred_at
            ):
                if previous.occurred_at >= drive.started_at:
                    stop = previous.occurred_at
                    break
                ignition = None
            if at > drive.finished_at:
                break
            if row.kind == "app.service" and row.outcome == "observed":
                if row.reason_code == "acc_off":
                    if at >= drive.started_at:
                        stop = at
                        off_sequence = row.sequence
                        break
                    ignition = None
                elif row.reason_code == "acc_on" and ignition is None and at <= drive.started_at:
                    ignition = at
            previous = row
    finally:
        await events.close()
    if ignition is None or stop <= drive.started_at:
        return None
    later_session = await session.scalar(
        select(event.occurred_at)
        .where(
            event.source_id_hash == source,
            event.session_id_hash != boot,
            event.occurred_at.between(ignition, stop),
        )
        .order_by(event.occurred_at)
        .limit(1)
    )
    if later_session is not None:
        if later_session <= drive.started_at:
            return None
        stop = later_session
        off_sequence = None
    # A second recording beginning within this interval can represent a restart or
    # interrupted export. Never reuse an earlier recording's startup milestones.
    prior_drive = await session.scalar(
        select(OBDDrive.id)
        .where(
            OBDDrive.id != drive.id,
            OBDDrive.vehicle_id == drive.vehicle_id,
            OBDDrive.started_at < stop,
            OBDDrive.finished_at > ignition,
        )
        .limit(1)
    )
    return None if prior_drive else (source, ignition, stop, off_sequence)


def _startup_journal(
    observations: list[Any], ignition: datetime, result: dict[str, Any]
) -> list[Any]:
    """Join on source + ignition cutoff + independent elapsed-time estimate of the edge.

    .40 keeps the old "stalled" events.log tag even for a silent probe. Both logs
    are written in order by the same watcher, milliseconds apart. Prefer the more
    specific record, including when the legacy copy was collected in an earlier run.
    """
    checks: list[tuple[datetime, str, str]] = []
    legacy: list[tuple[datetime, str, str]] = []
    signals: dict[datetime, list[str]] = {}
    samples = []
    missed = set()
    other = []
    for at, kind, age in observations:
        if not kind.startswith(("watch_", "probe_", "signal_", "projection_", "missed_")):
            if at >= ignition:
                if kind.startswith("check_"):
                    _, stage, reason = kind.split("_", 2)
                    legacy.append((at, stage, reason))
                else:
                    other.append((at, kind, age))
            continue
        # The shell samples ACC every 250 ms vs approximately 5 seconds in the
        # logger. An app sample is made on the same feed as the ignition event.
        tolerance = 8 if kind.startswith(("watch_", "probe_", "signal_")) else 3
        if age is None or abs((at - ignition).total_seconds() - age / 1000) > tolerance:
            continue
        if kind == "watch_on":
            result["watcher_observed"] = True
        elif kind.startswith("probe_") and at >= ignition:
            _, stage, reason = kind.split("_", 2)
            checks.append((at, stage, reason))
            result["watcher_observed"] = True
        elif kind.startswith("signal_"):
            signals.setdefault(at, []).append(kind.removeprefix("signal_"))
        elif kind.startswith("projection_"):
            _, state, *slot = kind.split("_")
            samples.append(
                {
                    "at": at,
                    "after_ignition_s": round((at - ignition).total_seconds(), 3),
                    "active": {"1": True, "0": False}.get(state),
                    "checkpoint_s": int(slot[0]) if slot else None,
                }
            )
        elif kind.startswith("missed_"):
            missed.add(int(kind.removeprefix("missed_")))
    result["projection_samples"] = sorted(samples, key=lambda s: s["at"])[:64]
    result["missed_checkpoints_s"] = sorted(missed)
    merged = list(checks)
    for at, stage, reason in legacy:
        if not any(
            other_reason == reason
            and (stage == other_stage or (stage, other_stage) == ("stalled", "silent"))
            and abs((other_at - at).total_seconds()) <= 1
            for other_at, other_stage, other_reason in checks
        ):
            merged.append((at, stage, reason))
    for at, stage, reason in sorted(merged)[:16]:
        result["recovery_checks"].append(
            {
                "at": at,
                "after_ignition_s": round((at - ignition).total_seconds(), 3),
                "stage": stage,
                "reason": reason,
                "signals": sorted(signals.get(at, [])),
            }
        )
    if merged:
        result["watcher_observed"] = True
    return other


async def drive_carplay_outcome(session: AsyncSession, drive: OBDDrive) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unknown",
        "ignition_at": None,
        "observed_until": None,
        "hotspot": None,
        "saved_phone_lease": None,
        "phone_handshake": None,
        "socket_waits": [],
        "phone_handoff": None,
        "video_session": None,
        "helper": None,
        "recovery_checks": [],
        "retry_due": None,
        "watcher_observed": None,
        "projection_samples": [],
        "missed_checkpoints_s": [],
    }
    window = await _window(session, drive)
    if window is None:
        return result
    source, ignition, stop, off_sequence = window
    result.update(ignition_at=ignition, observed_until=stop)
    observations = list(
        (
            await session.execute(
                select(Observation.occurred_at, Observation.kind, Observation.duration_ms).where(
                    Observation.source_id_hash == source,
                    Observation.occurred_at >= ignition - timedelta(seconds=8),
                    Observation.occurred_at < stop,
                )
            )
        ).all()
    )

    observations = _startup_journal(observations, ignition, result)

    def milestone(at: datetime) -> dict[str, Any]:
        return {"at": at, "after_ignition_s": round((at - ignition).total_seconds(), 3)}

    names = {"iap": "phone_handshake", "lease": "saved_phone_lease", "hotspot": "hotspot"}
    video = []
    handshakes: list[datetime] = []
    handoffs = [at for at, kind, _ in observations if kind == "phone_handoff"]
    other_phones = [at for at, kind, _ in observations if kind == "other_iap"]
    leases = [at for at, kind, _ in observations if kind == "lease"]
    late_requests = [
        at for at, kind, _ in observations if kind in {"waiting_connect", "waiting_cycle"}
    ]
    # A release may lag ACC-off by 31–38 s. Only extend a known ACC-off boundary.
    # Search the full lifetime for intervening wakes even beyond the grace period.
    output_limit = stop + timedelta(seconds=45 if off_sequence is not None else 0)
    last_release = max(
        (
            at + timedelta(milliseconds=duration)
            for at, kind, duration in observations
            if kind in {"decoder", "video_output"} and duration is not None
        ),
        default=stop,
    )
    next_wake = None
    if last_release > stop:
        next_wake = await session.scalar(
            select(OBDLoggerEvent.occurred_at)
            .where(
                OBDLoggerEvent.source_id_hash == source,
                OBDLoggerEvent.kind == "app.service",
                OBDLoggerEvent.outcome == "observed",
                OBDLoggerEvent.reason_code == "acc_on",
                OBDLoggerEvent.occurred_at.between(stop, last_release),
            )
            .order_by(OBDLoggerEvent.occurred_at)
            .limit(1)
        )
        if off_sequence is not None:
            tail = await session.execute(
                select(OBDLoggerEvent.sequence, OBDLoggerEvent.occurred_at)
                .where(
                    OBDLoggerEvent.source_id_hash == source,
                    OBDLoggerEvent.occurred_at > stop,
                    OBDLoggerEvent.occurred_at <= min(output_limit, last_release),
                )
                .order_by(OBDLoggerEvent.occurred_at, OBDLoggerEvent.sequence)
            )
            previous_at = stop
            for expected, row in enumerate(tail, off_sequence + 1):
                if row.sequence != expected:
                    output_limit = previous_at
                    break
                previous_at = row.occurred_at

    def release_scope(release: datetime) -> str:
        if next_wake is not None and release >= next_wake:
            return "cross_ignition"
        if release > output_limit:
            return "outside_window"
        return "shutdown" if release > stop else "during_drive"

    for at, kind, duration in sorted(observations, key=lambda row: row[0]):
        if kind in names and result[names[kind]] is None:
            result[names[kind]] = milestone(at)
        if kind == "lease" and result["hotspot"] is None:
            result["hotspot"] = milestone(at)
        if kind == "iap":
            handshakes.append(at)
        elif kind in {"minute_eof", "minute_error"} and duration is not None:
            # A truncated history, another peer or an intervening ignition breaks
            # attribution. Never promote timing to a confirmed failure or handoff.
            if (
                handshakes
                and 55_000 <= duration <= 65_000
                and at - handshakes[-1] == timedelta(milliseconds=duration)
                and not any(handshakes[-1] <= other <= at for other in other_phones)
                and len(result["socket_waits"]) < 8
            ):
                result["socket_waits"].append(
                    {
                        **milestone(at),
                        "event": kind.removeprefix("minute_"),
                        "duration_s": duration / 1000,
                    }
                )
        elif kind == "phone_handoff" and result["phone_handoff"] is None:
            if handshakes and at - handshakes[-1] <= timedelta(seconds=15):
                result["phone_handoff"] = milestone(at)
        elif kind == "late_due" and duration is not None:
            due = at + timedelta(milliseconds=duration)
            if ignition <= due <= ignition + timedelta(seconds=200):
                result["retry_due"] = {**milestone(due), "outside_window": due >= stop}
        elif kind in _ACTIONS and result["helper"] is None:
            result["helper"] = {**milestone(at), "action": kind}
        elif kind in {"decoder", "video_output"} and duration is not None:
            if release_scope(at + timedelta(milliseconds=duration)) in {
                "cross_ignition",
                "outside_window",
            }:
                kind = "decoder"
            video.append((at, kind, duration))
    # A codec may release as ACC switches off. Its stored time is the start calculated
    # from the completed lifetime, never the parked collection time or a displayed frame.
    if video:
        # Prefer the earliest Apple handoff with a decoder (the proven enrollment timing),
        # then a decoder with measured output, then a session lacking an output counter.
        def rank(row: tuple[datetime, str, int]) -> tuple[int, bool, datetime]:
            at, kind, _ = row
            nearby_iap = [peer for peer in handshakes if -1 <= (at - peer).total_seconds() <= 12]
            new_lease = any(-1 <= (at - lease).total_seconds() <= 90 for lease in leases)
            # The waiting helper can act once the lease is 60 seconds old. Accept the
            # existing lease if the saved phone then handshakes, with no other Apple peer
            # between that grant and decoder startup. The request is not proof of recovery.
            late_chain = any(
                60 <= (request - lease).total_seconds() <= 200
                and any(request <= peer <= request + timedelta(seconds=30) for peer in nearby_iap)
                and not any(lease <= other <= at + timedelta(seconds=3) for other in other_phones)
                for request in late_requests
                for lease in leases
            )
            apple = (
                (new_lease or late_chain)
                and bool(nearby_iap)
                and any(-3 <= (at - handoff).total_seconds() <= 12 for handoff in handoffs)
                and not any(-3 <= (at - other).total_seconds() <= 12 for other in other_phones)
            )
            return (int(kind != "video_output"), not apple, at)

        at, kind, duration = min(video, key=rank)
        release = at + timedelta(milliseconds=duration)
        result["video_session"] = {
            **milestone(at),
            "output_confirmed": kind == "video_output",
            "duration_s": duration / 1000,
            "release_scope": release_scope(release),
            "release_after_stop_s": round((release - stop).total_seconds(), 3),
        }
        if kind == "video_output":
            result["status"] = "zlink_video" if rank((at, kind, duration))[1] else "carplay_video"
        else:
            result["status"] = (
                "decoder_observed" if rank((at, kind, duration))[1] else "carplay_session"
            )
    elif handshakes:
        result["status"] = "phone_handshake"
    elif result["saved_phone_lease"]:
        result["status"] = "saved_phone_joined"
    return result
