"""The map revision moves with map inputs and not otherwise, on SQLite and PostgreSQL alike.

SQLite's triggers are finer-grained (tests/test_map_source_revision.py); these are the rules
both dialects keep, which is what lets ``app.api.map_cache`` serve repeat requests from its
cache on either.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import update

from app.api import map_cache
from app.db.models import Recording, RecordingState, TelemetryPoint
from app.db.session import session_scope


async def _revision() -> bytes:
    async with session_scope() as session:
        revision = await map_cache.source_revision(session)
    assert isinstance(revision, bytes) and len(revision) == 16
    return revision


async def test_the_revision_follows_positions_and_visibility_only(db_session):
    async with session_scope() as session:
        recording = Recording(
            rel_path="r.ts", filename="r.ts", size_bytes=1, state=RecordingState.COMPLETED
        )
        session.add(recording)
    start = await _revision()

    async with session_scope() as session:
        session.add(
            TelemetryPoint(
                recording_id=recording.id,
                t_offset_s=0.0,
                captured_at=datetime(2026, 12, 1, 1, tzinfo=UTC),
                lat=-34.9,
                lon=138.6,
                has_fix=True,
                speed_kmh=40.0,
            )
        )
    after_point = await _revision()
    assert after_point != start

    # A column no map layer reads.
    async with session_scope() as session:
        await session.execute(
            update(Recording).where(Recording.id == recording.id).values(vehicle_count=3)
        )
    assert await _revision() == after_point

    # Hiding the recording changes what the map may draw.
    async with session_scope() as session:
        await session.execute(
            update(Recording).where(Recording.id == recording.id).values(ignored=True)
        )
    assert await _revision() != after_point


async def test_a_rolled_back_change_leaves_the_revision_alone(db_session):
    before = await _revision()
    try:
        async with session_scope() as session:
            await session.execute(update(Recording).values(ignored=True))
            raise RuntimeError("abandon the transaction")
    except RuntimeError:
        pass
    assert await _revision() == before
