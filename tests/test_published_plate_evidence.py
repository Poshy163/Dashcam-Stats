"""A sighting has one visibility rule and one coherent source frame."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.db.models import (
    Plate,
    PlateObservation,
    Recording,
    RecordingState,
    TelemetryPoint,
    TrackedObject,
)
from app.db.session import session_scope
from app.pipeline.revisions import INVALIDATED_REVISION

AT = datetime(2026, 8, 4, 7, tzinfo=UTC)


def _observation(plate, recording, at, track=None, confidence=0.8, votes=1):
    return PlateObservation(
        plate_id=plate.id,
        recording_id=recording.id,
        tracked_object_id=track.id if track else None,
        captured_at=AT + timedelta(seconds=at),
        t_offset_s=at,
        raw_text=f"read-{at}",
        normalised_text=plate.normalised_text,
        ocr_confidence=confidence,
        detection_confidence=confidence / 2,
        lat=-34 - at / 1000,
        lon=138 + at / 1000,
        plate_crop_path=f"plate-{at}.jpg",
        vehicle_crop_path=f"car-{at}.jpg",
        frame_thumb_path=f"thumb-{at}.jpg",
        vote_count=votes,
        bbox={"recognition_method": "distinct-frames-v1", "supporting_frame_offsets_s": [at]},
    )


def _track(rec, key=1):
    return TrackedObject(
        recording_id=rec.id,
        track_key=key,
        class_label="car",
        first_seen_offset_s=0,
        last_seen_offset_s=55,
        crop_path=f"car-{key}.jpg",
    )


async def test_visible_reads_agree_across_lists_counts_filters_detail_search_and_export(client):
    async with session_scope() as session:
        records = [
            Recording(
                filename=f"r{i}.ts",
                rel_path=f"r{i}.ts",
                state=RecordingState.COMPLETED,
                processed_at=AT,
            )
            for i in range(4)
        ]
        plates = [
            Plate(
                normalised_text=f"S1{i}3ABC",
                display_text=f"S1{i}3ABC",
                observation_count=99,
                journey_count=50,
                best_confidence=0.99,
                flagged=(i == 0),
            )
            for i in range(3)
        ]
        plates[1].dismissed = True
        records[2].plate_revision = records[2].telemetry_revision = INVALIDATED_REVISION
        records[3].ignored = True
        records[0].state = RecordingState.DELETED
        records[0].file_missing = True
        session.add_all([*records, *plates])
        await session.flush()
        tracks = [_track(r) for r in records]
        session.add_all(tracks)
        await session.flush()
        for i, rec in enumerate(records):
            session.add(_observation(plates[i % 3], rec, i + 1, tracks[i], 0.7 + i / 20))
            session.add(TelemetryPoint(recording_id=rec.id, t_offset_s=0.0, speed_kmh=15.0))
        # An unlinked published observation must not poison NOT IN for unplated tracks.
        session.add(_observation(plates[0], records[0], 8))

    async def get(path):
        response = await client.get("/api/" + path)
        assert response.status_code == 200, response.text
        return response.json()

    assert (await get("status"))["totals"]["plates"] == 1
    visible = await get("plates?flagged=true&q=ABC&min_confidence=0.75")
    assert visible["total"] == 1
    assert (await get("plates?min_confidence=0.81"))["total"] == 0
    main = visible["items"][0]
    assert main["observation_count"] == 2 and main["best_confidence"] == 0.8
    assert main["journey_count"] == 0 and main["representative_crop_path"] == "plate-8.jpg"
    assert (await get("search?q=ABC"))["plates"] == [main]
    assert (await get("plates"))["items"] == [main]
    for plate in plates[1:]:
        info = await get(f"plates/{plate.id}")
        assert info["observation_count"] == info["journey_count"] == info["best_confidence"] == 0
        assert info["last_seen_at"] is info["representative_crop_path"] is None
        assert (await get(f"plates/{plate.id}/observations"))["total"] == 0
    assert (await get("vehicles?has_plate=true"))["total"] == 1
    assert (await get("vehicles?has_plate=false"))["total"] == 2
    for i in range(3):
        vehicle = await get(f"vehicles/{tracks[i].id}")
        assert vehicle["primary_plate"] == (main if i == 0 else None)
    for i, rec in enumerate(records):
        url = f"recordings/{rec.id}"
        data = await get(f"{url}/export.json")
        assert data["telemetry"] == await get(f"{url}/telemetry")
        assert data["plates"] == await get(f"{url}/plates")
        assert len(data["telemetry"]) == (1 if i < 2 else 0)
        assert len(data["plates"]) == (2 if i == 0 else 0)
    async with session_scope() as session:
        repair = await session.get(Recording, records[2].id)
        repair.telemetry_revision = repair.plate_revision = "reanalysed"
    assert (await get("status"))["totals"]["plates"] == 2
    assert (await get("vehicles?has_plate=true"))["total"] == 2
    exported = await get(f"recordings/{records[2].id}/export.json")
    assert len(exported["telemetry"]) == len(exported["plates"]) == 1


@pytest.mark.parametrize("action", ["correct", "merge"])
async def test_merge_keeps_unlinked_sightings_and_one_complete_frame_per_duplicate_track(
    client, action
):
    async with session_scope() as session:
        source = Plate(normalised_text="S123ABC", display_text="S123ABC")
        target = Plate(normalised_text="S456DEF", display_text="S456DEF")
        rec = Recording(filename="clip.ts", rel_path="clip.ts", state=RecordingState.COMPLETED)
        session.add_all([source, target, rec])
        await session.flush()
        a, b = _track(rec, 1), _track(rec, 2)
        session.add_all([a, b])
        await session.flush()
        session.add_all(
            [
                _observation(source, rec, 48),
                _observation(source, rec, 24),
                _observation(target, rec, 1),
                _observation(source, rec, 42, a, 0.96, 3),
                _observation(target, rec, 2, a, 0.41, 4),
                _observation(source, rec, 3, b, 0.42, 1),
                _observation(target, rec, 45, b, 0.95, 2),
            ]
        )
    body = {"target_plate_id": target.id} if action == "merge" else {"text": target.normalised_text}
    response = await client.post(f"/api/plates/{source.id}/{action}", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["observation_count"] == 5
    items = (await client.get(f"/api/plates/{target.id}/observations")).json()["items"]
    assert [item["t_offset_s"] for item in items] == [48, 45, 42, 24, 1]
    for item in items:
        at = int(item["t_offset_s"])
        assert item["recording_id"] == rec.id
        assert item["plate_crop_path"] == f"plate-{at}.jpg"
        assert item["supporting_frame_offsets_s"] == [at]
    async with session_scope() as session:
        assert await session.get(Plate, source.id) is None
        rows = (await session.scalars(select(PlateObservation))).all()
        assert len(rows) == 5
        for row in rows:
            at = int(row.t_offset_s)
            assert row.plate_id == target.id and row.normalised_text == target.normalised_text
            assert row.raw_text == f"read-{at}" and row.frame_thumb_path == f"thumb-{at}.jpg"
            assert row.vehicle_crop_path == f"car-{at}.jpg" and row.lat == -34 - at / 1000
            assert row.captured_at == AT + timedelta(seconds=at)
            assert row.vote_count == {42: 7, 45: 3}.get(at, 1)
            assert row.ocr_confidence == {42: 0.96, 45: 0.95}.get(at, 0.8)
            assert row.detection_confidence == row.ocr_confidence / 2
