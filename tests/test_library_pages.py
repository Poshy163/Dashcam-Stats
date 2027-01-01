"""Pagination over tied timestamps, disappearing matches and selective plate queries."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.db.models import (
    IngestRun,
    Plate,
    PlateObservation,
    Recording,
    RecordingState,
    RetentionRun,
    TrackedObject,
)
from app.db.session import get_engine, session_scope

WHEN = datetime(2026, 12, 10, tzinfo=UTC)


async def page(client, path, number, **filters):
    response = await client.get(path, params={"page": number, "page_size": 2, **filters})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    "model, path", [(IngestRun, "/api/ingest/history"), (RetentionRun, "/api/retention/history")]
)
async def test_run_history_resolves_equal_times_by_newest_id(client, model, path):
    async def pages():
        first, last = await page(client, path, 1), await page(client, path, 2)
        return [row["id"] for body in (first, last) for row in body["items"]]

    async with session_scope() as session:
        session.add_all(model(id=i, started_at=WHEN) for i in [2, 3, 1])
    assert await pages() == [3, 2, 1]
    async with session_scope() as session:
        session.add(model(id=4, started_at=WHEN))
    assert await pages() == [4, 3, 2, 1]
    assert not (await page(client, path, 3))["items"]


async def test_vehicle_page_is_ordered_after_id_lookup_and_nulls_come_last(client):
    async with session_scope() as session:
        rec = Recording(rel_path="a.ts", filename="a.ts", state=RecordingState.COMPLETED)
        session.add(rec)
        await session.flush()
        for index, at in enumerate([WHEN, None, WHEN, WHEN, None], start=1):
            session.add(
                TrackedObject(
                    id=index,
                    recording_id=rec.id,
                    track_key=index,
                    class_label="car",
                    first_seen_offset_s=0,
                    last_seen_offset_s=1,
                    first_seen_at=at,
                    crop_path=f"vehicles/{index}.jpg",
                )
            )
    ids = []
    for number in [1, 2, 3, 4]:
        result = await page(client, "/api/vehicles", number, class_label="car", has_plate=False)
        assert result["total"] == 5
        ids.extend(row["id"] for row in result["items"])
    assert ids == [4, 3, 1, 5, 2]


@pytest.mark.parametrize("sort", ["alpha", "last_seen_desc"])
async def test_selective_plate_pages_reuse_all_visible_sightings(client, sort):
    async with session_scope() as session:
        public = Recording(rel_path="public", filename="public", state=RecordingState.COMPLETED)
        hidden = Recording(
            rel_path="hidden", filename="hidden", state=RecordingState.COMPLETED, ignored=True
        )
        session.add_all([public, hidden])
        await session.flush()
        for index, name in enumerate(["ABC3", "ABC1", "ABC2", "ABC4", "ABC5", "BCD6", "ABC7"]):
            plate = Plate(
                display_text=name,
                normalised_text=name,
                flagged=name != "ABC4",
                dismissed=name == "ABC7",
            )
            session.add(plate)
            await session.flush()
            # ABC5 only qualifies on a hidden read. Low-confidence visible
            # observations of qualifying plates must contribute to the rollup.
            for rec, offset, score in [
                (public, 0, 0.4),
                (public, 1, 0.8 if name == "ABC5" else 0.91),
                (hidden, 2, 0.99),
            ]:
                session.add(
                    PlateObservation(
                        plate_id=plate.id,
                        recording_id=rec.id,
                        t_offset_s=offset,
                        captured_at=WHEN + timedelta(seconds=index * 5 + offset),
                        raw_text=name,
                        normalised_text=name,
                        ocr_confidence=score,
                        detection_confidence=0.9,
                        plate_crop_path=f"crop/{name}-{offset}",
                    )
                )

    sql = []

    def capture(_connection, _cursor, statement, _params, _context, _many):
        if "plate_observations" in statement:
            sql.append(" ".join(statement.split()).lower())

    engine = get_engine().sync_engine
    names = []
    for number in (1, 2, 3):
        sql.clear()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            body = await page(
                client, "/api/plates", number, sort=sort, q="abc", flagged=True, min_confidence=0.9
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        assert body["total"] == 3
        assert "exists" in sql[0] and "group by" not in sql[0]
        if number < 3:
            assert sum("group by plate_observations.plate_id" in query for query in sql) == 1
            assert "plate_observations.plate_id in (select" in sql[1]
        else:
            assert len(sql) == 1
        for item in body["items"]:
            name = item["display_text"]
            names.append(name)
            assert item["observation_count"] == 2
            assert item["best_confidence"] == 0.91
            assert item["representative_crop_path"] == f"crop/{name}-1"
    assert names == (["ABC1", "ABC2", "ABC3"] if sort == "alpha" else ["ABC2", "ABC1", "ABC3"])


@pytest.mark.sqlite_only
async def test_vehicle_tail_uses_nearest_end_across_nulls_and_insertions(client):
    from sqlalchemy import insert

    async with session_scope() as session:
        rec = Recording(
            rel_path="visible.ts", filename="visible.ts", state=RecordingState.COMPLETED
        )
        session.add(rec)
        await session.flush()
        await session.execute(
            insert(TrackedObject),
            [
                {
                    "id": n,
                    "recording_id": rec.id,
                    "track_key": n,
                    "class_label": "car",
                    "first_seen_offset_s": 0,
                    "last_seen_offset_s": 1,
                    "first_seen_at": None if n <= 3 else WHEN,
                    "crop_path": "visible.jpg",
                }
                for n in range(1, 10004)
            ],
        )

    async def ids(n):
        return [item["id"] for item in (await page(client, "/api/vehicles", n))["items"]]

    assert await ids(2) == [10001, 10000]
    assert await ids(5001) == [3, 2]
    assert await ids(5002) == [1]
    assert await ids(5003) == []
    async with session_scope() as session:
        session.add(
            TrackedObject(
                id=10004,
                recording_id=rec.id,
                track_key=10004,
                class_label="truck",
                first_seen_offset_s=0,
                last_seen_offset_s=1,
                first_seen_at=WHEN,
                crop_path="another.jpg",
            )
        )
    assert await ids(5001) == [4, 3]
    assert await ids(5002) == [2, 1]
