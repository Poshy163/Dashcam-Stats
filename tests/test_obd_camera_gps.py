"""The camera's GPS stamp is checked against the engine's own record of the drive.

From 29 to 30 Nov 2026 the stamp read "0 km/h" on every drive while the engine logged up to
46 km at a time; every journey measured 0 km and vanished from the list as a parked
session, and nothing said so for two days.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, insert, select, update

from app.db.models import (
    OBDBundle,
    OBDDrive,
    OBDSample,
    Recording,
    RecordingState,
    StageState,
    TelemetryPoint,
)
from app.obd import camera_gps

BASE = datetime(2026, 11, 30, 5, 5, tzinfo=UTC)
MINUTES = 10


@pytest.fixture(autouse=True)
def _fresh_verdicts():
    camera_gps.forget_verdicts()
    yield
    camera_gps.forget_verdicts()


async def _drive(session, name: str, *, start: datetime = BASE, moving: bool = True) -> OBDDrive:
    finish = start + timedelta(minutes=MINUTES)
    bundle = OBDBundle(
        drive_id=name,
        bundle_hash=(name * 64)[:64],
        schema_version=1,
        filename=f"{name}.zip",
        vehicle_id="synthetic-vehicle",
        logger_id="synthetic-logger",
        logger_version="0.3.3",
        drive_started_at=start,
        drive_finished_at=finish,
    )
    session.add(bundle)
    await session.flush()
    drive = OBDDrive(
        bundle_id=bundle.id,
        drive_id=name,
        vehicle_id=bundle.vehicle_id,
        started_at=start,
        finished_at=finish,
        completion_status="complete",
        clean_end=True,
        units={},
        manifest_json={},
        summary_json={},
        distance_km=6.0 if moving else 0.0,
    )
    session.add(drive)
    await session.flush()
    for n in range(MINUTES * 12):  # every 5 s
        # The first and last minute idle, as at lights; the rest at road speed.
        speed = 50.0 if moving and 12 <= n < MINUTES * 12 - 12 else 0.0
        session.add(
            OBDSample(
                drive_db_id=drive.id,
                sample_id=f"{name}-{n}",
                sequence=n,
                captured_at=start + timedelta(seconds=5 * n),
                ecu_data_status="live",
                vehicle_speed_kmh=speed,
                quality_json={"transport": "ok", "parser": "ok", "missing_pids": []},
                raw_json={},
            )
        )
    await session.flush()
    return drive


async def _footage(
    session,
    name: str,
    *,
    start: datetime = BASE,
    frozen: bool,
    pending_from: int | None = None,
) -> None:
    """One clip a minute for both cameras, stamped once a second."""
    for minute in range(MINUTES):
        for camera in ("camera_0", "camera_1"):
            clip_start = start + timedelta(minutes=minute)
            pending = pending_from is not None and minute >= pending_from
            clip = Recording(
                rel_path=f"{name}_{minute}_{camera}.ts",
                filename=f"{name}_{minute}_{camera}.ts",
                size_bytes=1024,
                started_at=clip_start,
                ended_at=clip_start + timedelta(seconds=60),
                duration_s=60.0,
                state=RecordingState.QUEUED if pending else RecordingState.COMPLETED,
                telemetry_state=StageState.PENDING if pending else StageState.DONE,
            )
            session.add(clip)
            await session.flush()
            if pending:
                continue
            for second in range(60):
                moving = 1 <= minute < MINUTES - 1
                speed = 0.0 if frozen or not moving else 48.0
                # A frozen stamp still creeps about once a minute; a live one every second.
                step = minute if frozen else minute * 60 + second
                session.add(
                    TelemetryPoint(
                        recording_id=clip.id,
                        t_offset_s=float(second),
                        captured_at=clip_start + timedelta(seconds=second),
                        lat=-34.9 + step * 0.0001,
                        lon=138.6,
                        has_fix=True,
                        speed_kmh=speed,
                    )
                )
    await session.flush()


async def test_a_healthy_stamp_agrees_with_the_engine(db_session):
    drive = await _drive(db_session, "healthy")
    await _footage(db_session, "healthy", frozen=False)
    check = await camera_gps.camera_gps_check(db_session, drive)
    assert check["status"] == "ok"
    assert check["obd_moving_s"] >= 400
    assert check["overlay_moving_share"] > 0.5


async def test_a_frozen_stamp_is_called_frozen(db_session):
    drive = await _drive(db_session, "frozen")
    await _footage(db_session, "frozen", frozen=True)
    check = await camera_gps.camera_gps_check(db_session, drive)
    assert check["status"] == "frozen"
    assert check["overlay_top_speed_kmh"] == 0.0
    assert check["overlay_positions"] <= MINUTES


async def test_no_verdict_while_clips_are_still_being_read(db_session):
    """Only the parked first minute processed: judging now would call a healthy stamp
    frozen, which is exactly what tonight's first two clips would have looked like."""
    drive = await _drive(db_session, "pending")
    await _footage(db_session, "pending", frozen=False, pending_from=1)
    check = await camera_gps.camera_gps_check(db_session, drive)
    assert check["status"] == "pending"
    assert check["pending_recordings"] == 2 * (MINUTES - 1)


async def test_a_drive_that_never_moved_is_not_judged(db_session):
    drive = await _drive(db_session, "parked", moving=False)
    await _footage(db_session, "parked", frozen=True)
    assert (await camera_gps.camera_gps_check(db_session, drive))["status"] == "not_moving"


async def test_a_drive_with_no_footage_says_so(db_session):
    drive = await _drive(db_session, "nofootage")
    assert (await camera_gps.camera_gps_check(db_session, drive))["status"] == "no_footage"


async def test_recent_frozen_drives_are_listed_and_warned_about_once(db_session, monkeypatch):
    warnings = []
    monkeypatch.setattr(
        camera_gps.log, "warning", lambda message, **context: warnings.append(context)
    )
    later = BASE + timedelta(hours=3)
    await _drive(db_session, "good", start=later)
    await _footage(db_session, "good", start=later, frozen=False)
    await _drive(db_session, "bad")
    await _footage(db_session, "bad", frozen=True)
    await db_session.commit()  # the warned list is written through its own connection
    now = BASE + timedelta(hours=5)

    first = await camera_gps.recent_frozen_drives(db_session, now=now)
    assert [row["drive_id"] for row in first] == ["bad"]
    second = await camera_gps.recent_frozen_drives(db_session, now=now)
    assert [row["drive_id"] for row in second] == ["bad"]
    assert [w["drive_id"] for w in warnings] == ["bad"], "one warning per drive, not per scan"


async def test_one_misread_digit_does_not_set_the_top_speed(db_session):
    """29 read as 294 on the first live drive; the page printed a 294 km/h top speed."""
    drive = await _drive(db_session, "misread")
    await _footage(db_session, "misread", frozen=False)
    clip_id = await db_session.scalar(
        select(Recording.id).where(Recording.filename == "misread_5_camera_0.ts")
    )
    point = TelemetryPoint(
        recording_id=clip_id,
        t_offset_s=30.5,
        captured_at=BASE + timedelta(minutes=5, seconds=30, milliseconds=500),
        lat=-34.9,
        lon=138.6,
        has_fix=True,
        speed_kmh=294.0,
    )
    db_session.add(point)
    await db_session.flush()
    check = await camera_gps.camera_gps_check(db_session, drive)
    assert check["status"] == "ok"
    assert check["overlay_top_speed_kmh"] == 48.0


async def test_a_restart_does_not_warn_about_the_same_drive_again(db_session, monkeypatch):
    """Two deploys in one night logged the same eight warnings three times."""
    from app.core.settings_service import get_settings_service

    warnings = []
    monkeypatch.setattr(
        camera_gps.log, "warning", lambda message, **context: warnings.append(context)
    )
    await _drive(db_session, "restart")
    await _footage(db_session, "restart", frozen=True)
    await db_session.commit()
    now = BASE + timedelta(hours=2)

    assert [r["drive_id"] for r in await camera_gps.recent_frozen_drives(db_session, now=now)] == [
        "restart"
    ]
    camera_gps.forget_verdicts()  # what a restart does to the in-process cache
    assert [r["drive_id"] for r in await camera_gps.recent_frozen_drives(db_session, now=now)] == [
        "restart"
    ]
    assert [w["drive_id"] for w in warnings] == ["restart"], "warned again after a restart"
    stored = get_settings_service().get_nowait(camera_gps.WARNED_KEY)
    assert stored.split() == ["restart"]


async def test_the_warned_list_only_keeps_the_weeks_drives(db_session, monkeypatch):
    from app.core.settings_service import get_settings_service

    monkeypatch.setattr(camera_gps.log, "warning", lambda message, **context: None)
    await get_settings_service().set(camera_gps.WARNED_KEY, "long-gone-drive", internal=True)
    await _drive(db_session, "fresh")
    await _footage(db_session, "fresh", frozen=True)
    await db_session.commit()
    await camera_gps.recent_frozen_drives(db_session, now=BASE + timedelta(hours=2))
    assert get_settings_service().get_nowait(camera_gps.WARNED_KEY).split() == ["fresh"]


async def test_old_drives_are_left_out(db_session):
    await _drive(db_session, "old")
    await _footage(db_session, "old", frozen=True)
    now = BASE + camera_gps.RECENT + timedelta(days=1)
    assert await camera_gps.recent_frozen_drives(db_session, now=now) == []


async def test_the_endpoints(db_session, client):
    await _drive(db_session, "api-frozen")
    await _footage(db_session, "api-frozen", frozen=True)
    await db_session.commit()

    response = await client.get("/api/obd/drives/api-frozen/camera-gps")
    assert response.status_code == 200
    assert response.json()["status"] == "frozen"
    assert (await client.get("/api/obd/drives/missing/camera-gps")).status_code == 404

    recent = await client.get("/api/obd/camera-gps/recent")
    assert recent.status_code == 200
    # Relative to the real clock the fixture drive may be outside the week; the shape holds.
    assert isinstance(recent.json()["frozen"], list)


async def _one_clip(session, name, start=BASE, *, moving=False, seconds=60):
    clip = Recording(
        rel_path=f"{name}.ts",
        filename=f"{name}.ts",
        started_at=start,
        state=RecordingState.COMPLETED,
        telemetry_state=StageState.DONE,
    )
    session.add(clip)
    await session.flush()
    await session.execute(
        insert(TelemetryPoint),
        [
            {
                "recording_id": clip.id,
                "t_offset_s": i,
                "captured_at": start + timedelta(seconds=i),
                "has_fix": True,
                "speed_kmh": 40 if moving else 0,
            }
            for i in range(seconds)
        ],
    )
    return clip


async def test_recent_queries_are_batched_and_the_verdict_cache_is_bounded(db_session, monkeypatch):
    now = BASE + timedelta(hours=6)
    for i in range(5):
        start = BASE + timedelta(hours=i)
        await _drive(db_session, f"batch-{i}", start=start)
        await _one_clip(db_session, f"batch-{i}", start=start, moving=True)
    await db_session.commit()

    statements = []

    def count(_conn, _cursor, statement, *_):
        if statement.strip().upper().startswith(("SELECT", "WITH")):
            statements.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert await camera_gps.recent_frozen_drives(db_session, now=now) == []
        assert len(statements) == 3
        statements.clear()
        assert await camera_gps.recent_frozen_drives(db_session, now=now) == []
        assert len(statements) == 2
        statements.clear()
        monkeypatch.setattr(camera_gps, "_BATCH", 2)
        monkeypatch.setattr(camera_gps, "_CACHE_LIMIT", 3)
        camera_gps.forget_verdicts()
        assert await camera_gps.recent_frozen_drives(db_session, now=now) == []
        assert len(statements) == 7
        assert list(camera_gps._settled) == ["batch-4", "batch-3", "batch-2"]
        assert await camera_gps.recent_frozen_drives(db_session, now=now + camera_gps.RECENT) == []
        assert not camera_gps._settled
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def test_recent_rechecks_new_footage_repairs_and_changed_drive(db_session, monkeypatch):
    warnings = []
    monkeypatch.setattr(
        camera_gps.log, "warning", lambda message, **context: warnings.append(context)
    )
    drive = await _drive(db_session, "recheck")
    now = BASE + timedelta(hours=2)

    async def frozen():
        await db_session.commit()
        return [
            row["drive_id"] for row in await camera_gps.recent_frozen_drives(db_session, now=now)
        ]

    assert await frozen() == []
    clip = await _one_clip(db_session, "appeared")
    assert await frozen() == ["recheck"]
    second = await _one_clip(db_session, "second", moving=True)
    second.telemetry_state = StageState.RUNNING
    assert await frozen() == []
    assert "recheck" not in camera_gps._settled
    second.telemetry_state = StageState.DONE
    assert await frozen() == []
    second.ignored = True
    assert await frozen() == ["recheck"]

    # Repair in place, without changing the clip revision or its number of points.
    fix = update(TelemetryPoint).where(TelemetryPoint.recording_id == clip.id)
    await db_session.execute(fix.values(speed_kmh=34))
    assert await frozen() == []
    await db_session.execute(fix.values(speed_kmh=0))
    assert await frozen() == ["recheck"]
    drive.first_sample_at = BASE + timedelta(seconds=1)
    assert await frozen() == []  # only 59 readings lie inside the new window
    drive.first_sample_at = BASE
    assert await frozen() == ["recheck"]
    await db_session.execute(
        update(OBDSample).where(OBDSample.drive_db_id == drive.id).values(vehicle_speed_kmh=0)
    )
    assert await frozen() == []
    assert [w["drive_id"] for w in warnings] == ["recheck"]


async def test_overlapping_drive_windows_match_detail_and_have_stable_ties(db_session):
    # A clip starting two minutes early is included, but only in-window fixes count.
    same = [await _drive(db_session, f"same-{i}") for i in range(2)]
    later = await _drive(db_session, "one-second-later", start=BASE + timedelta(seconds=1))
    await _one_clip(db_session, "lead", BASE - timedelta(minutes=2), seconds=180)
    await db_session.commit()
    for drive in same:
        assert (await camera_gps.camera_gps_check(db_session, drive))["status"] == "frozen"
    assert (await camera_gps.camera_gps_check(db_session, later))["status"] == "no_footage"
    recent = await camera_gps.recent_frozen_drives(db_session, now=BASE + timedelta(hours=1))
    assert [row["drive_id"] for row in recent] == ["same-1", "same-0"]
