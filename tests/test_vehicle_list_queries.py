"""The Vehicles page's filters, and the index that keeps it from reading every sighting.

On the live library ``/api/vehicles`` counted and sorted all 1.2 M tracked objects on every
request -- 10 s on a cold page cache, half a second warm. Migration 0036 and the semi-join
in ``list_vehicles`` answer both statements from ``ix_tracks_vehicle_list``. The results
were compared byte for byte against the previous query on a copy of that library; these
tests pin the parts a small fixture can: the filters' meaning, and the plan's shape.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.db.models import Plate, PlateObservation, Recording, RecordingState, TrackedObject
from app.db.session import get_engine, session_scope

BASE = datetime(2026, 11, 20, 2, tzinfo=UTC)


@pytest.fixture
async def library(db_session):
    """Two visible recordings and one hidden one, with and without plate reads."""
    async with session_scope() as session:
        plate = Plate(normalised_text="S123ABC", display_text="S123ABC")
        session.add(plate)
        recordings = {}
        for name, ignored in (("seen", False), ("also", False), ("hidden", True)):
            recording = Recording(
                rel_path=f"{name}.ts",
                filename=f"{name}.ts",
                state=RecordingState.COMPLETED,
                ignored=ignored,
            )
            session.add(recording)
            recordings[name] = recording
        await session.flush()

        tracks = {}
        for index, (recording, label, plated) in enumerate(
            (
                ("seen", "car", True),
                ("seen", "car", False),
                ("seen", "truck", False),
                ("seen", "person", True),
                ("also", "bus", True),
                ("hidden", "car", True),
                ("hidden", "car", False),
            )
        ):
            at = BASE + timedelta(minutes=index)
            track = TrackedObject(
                recording_id=recordings[recording].id,
                track_key=index,
                class_label=label,
                first_seen_offset_s=0.0,
                last_seen_offset_s=1.0,
                first_seen_at=at,
                last_seen_at=at,
                crop_path=f"tracks/{index}.jpg",
            )
            session.add(track)
            await session.flush()
            tracks[(recording, label, plated)] = track.id
            if plated:
                session.add(
                    PlateObservation(
                        plate_id=plate.id,
                        recording_id=recordings[recording].id,
                        tracked_object_id=track.id,
                        t_offset_s=0.5,
                        captured_at=at,
                        raw_text="S123ABC",
                        normalised_text="S123ABC",
                        ocr_confidence=0.9,
                        detection_confidence=0.9,
                    )
                )
        # A sighting with no picture is not on the page, whatever else is true of it.
        session.add(
            TrackedObject(
                recording_id=recordings["seen"].id,
                track_key=99,
                class_label="car",
                first_seen_offset_s=0.0,
                last_seen_offset_s=1.0,
                first_seen_at=BASE + timedelta(hours=1),
                crop_path=None,
            )
        )
    return tracks


async def _ids(client, **params) -> list[int]:
    response = await client.get("/api/vehicles", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == len(body["items"])
    return [item["id"] for item in body["items"]]


async def test_has_plate_splits_the_visible_vehicles_and_nothing_else(client, library):
    plated = await _ids(client, has_plate="true")
    unplated = await _ids(client, has_plate="false")
    everything = await _ids(client)

    # Newest first, hidden recordings and people excluded on both sides of the split.
    assert plated == [library[("also", "bus", True)], library[("seen", "car", True)]]
    assert unplated == [library[("seen", "truck", False)], library[("seen", "car", False)]]
    assert sorted(plated + unplated) == sorted(everything)


async def test_an_explicit_class_still_reaches_people_and_plate_filters_combine(client, library):
    assert await _ids(client, class_label="person") == [library[("seen", "person", True)]]
    assert await _ids(client, class_label="person", has_plate="false") == []
    assert await _ids(client, class_label="car", has_plate="true") == [
        library[("seen", "car", True)]
    ]


@pytest.mark.sqlite_only
async def test_the_page_and_its_count_are_served_from_the_vehicle_index(client, library):
    """Without this shape the page reads every sighting in the library twice.

    A fixture this small gets a cheap plan whatever the SQL says, so the plan alone
    cannot catch the regression. On the live library both shapes even *name* the index:
    the join version drives from ``recordings`` and then sorts the full row of every
    qualifying sighting (about 1 s warm, 10 s cold), while the semi-join sorts index
    entries and reads fifty rows. So the statement's shape is pinned as well as the index.
    """
    statements: list[tuple[str, tuple]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "FROM tracked_objects" in statement:
            statements.append((statement, tuple(parameters or ())))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert (await client.get("/api/vehicles")).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert len(statements) == 2, [s for s, _ in statements]
    for statement, _ in statements:
        flat = " ".join(statement.split())
        assert "JOIN recordings" not in flat, flat
        assert "tracked_objects.recording_id IN (SELECT recordings.id" in flat, flat
    async with session_scope() as session:
        connection = await session.connection()
        for statement, parameters in statements:
            plan = " | ".join(
                row[3]
                for row in (
                    await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
                ).all()
            )
            assert "ix_tracks_vehicle_list" in plan, plan
            assert "SCAN tracked_objects" not in plan, plan
