"""Regrouping journeys must not rebuild years of settled history to fix one evening.

On 30 Nov 2026 the live server ran 21 whole-library rebuilds (25,405 recordings, 6-8
minutes each), back to back for as long as the queue was busy: every new file triggered
one, and every recording the queue finished out of order left a fragment that triggered
the next. Only the latest drive or two had actually changed. ``stale_since`` says where the
stored grouping first disagrees with a fresh clustering, and the scan rebuilds from there.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.db.models import Journey, Recording, RecordingState
from app.journeys.builder import JourneyBuilder

BASE = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)
DRIVE_LENGTH = 2  # one-minute clips per drive


def _clip(session, name: str, start: datetime) -> Recording:
    recording = Recording(
        rel_path=f"{name}.ts",
        filename=f"{name}.ts",
        size_bytes=1024,
        started_at=start,
        ended_at=start + timedelta(seconds=60),
        duration_s=60.0,
        state=RecordingState.COMPLETED,
    )
    session.add(recording)
    return recording


def _drive_start(index: int) -> datetime:
    return BASE + timedelta(hours=3 * index)


async def _library(session, drives: int) -> list[list[Recording]]:
    """``drives`` separate drives three hours apart, each two back-to-back clips."""
    out = []
    for index in range(drives):
        start = _drive_start(index)
        out.append(
            [
                _clip(session, f"d{index}c{n}", start + timedelta(seconds=60 * n))
                for n in range(DRIVE_LENGTH)
            ]
        )
    await session.flush()
    return out


async def _journey_of(session, recording_id: int) -> int | None:
    return await session.scalar(select(Recording.journey_id).where(Recording.id == recording_id))


async def test_a_settled_library_has_nothing_to_rebuild(db_session):
    builder = JourneyBuilder()
    await _library(db_session, 3)
    assert await builder.stale_since(db_session) == _drive_start(0), "nothing grouped yet"
    await builder.rebuild(db_session)
    assert await builder.stale_since(db_session) is None
    assert await builder.needs_recluster(db_session) is False


async def test_a_new_clip_opens_the_window_one_drive_back_and_leaves_the_rest_alone(
    db_session,
):
    builder = JourneyBuilder()
    drives = await _library(db_session, 4)
    await builder.rebuild(db_session)
    settled = {r.id: await _journey_of(db_session, r.id) for d in drives for r in d}

    # The tail of the last drive arrives after the rest was grouped.
    tail = _clip(db_session, "d3c2", _drive_start(3) + timedelta(seconds=120))
    await db_session.flush()

    since = await builder.stale_since(db_session)
    assert since == _drive_start(2), (
        "the window should open on the drive before the one that changed, not at the "
        "start of the library"
    )
    touched = await builder.rebuild(db_session, since=since)
    assert touched == 2, "only the last two drives should have been regrouped"

    assert await _journey_of(db_session, tail.id) == settled[drives[3][0].id]
    for drive in drives[:2]:
        for recording in drive:
            assert await _journey_of(db_session, recording.id) == settled[recording.id]
    assert await builder.stale_since(db_session) is None, "the partial rebuild must settle"


async def test_two_drives_sharing_one_journey_open_the_window_before_the_first(db_session):
    """A stale cluster can hold a journey that an earlier cluster also holds -- two drives
    wrongly sharing one. The window has to start before the *earlier* of the two, or the
    rebuild would leave half of that journey behind its cutoff."""
    builder = JourneyBuilder()
    drives = await _library(db_session, 5)
    await builder.rebuild(db_session)
    shared = await _journey_of(db_session, drives[2][0].id)
    for recording in drives[3]:
        recording.journey_id = shared
    await db_session.flush()

    since = await builder.stale_since(db_session)
    assert since == _drive_start(1), "the window must open one drive before drive 2"
    await builder.rebuild(db_session, since=since)

    # Either drive may keep the shared row; what matters is that they no longer share it.
    assert await _journey_of(db_session, drives[2][0].id) != await _journey_of(
        db_session, drives[3][0].id
    )
    assert await builder.stale_since(db_session) is None


async def test_a_drive_split_across_journeys_is_regrouped_from_its_own_start(db_session):
    builder = JourneyBuilder()
    drives = await _library(db_session, 3)
    await builder.rebuild(db_session)
    stray = Journey(started_at=drives[2][1].started_at, ended_at=drives[2][1].ended_at)
    db_session.add(stray)
    await db_session.flush()
    drives[2][1].journey_id = stray.id
    await db_session.flush()

    assert await builder.stale_since(db_session) == _drive_start(1)
    await builder.rebuild(db_session, since=_drive_start(1))
    assert await _journey_of(db_session, drives[2][0].id) == await _journey_of(
        db_session, drives[2][1].id
    )
    assert await builder.stale_since(db_session) is None


async def test_the_scan_rebuilds_from_the_change_not_the_whole_library(db_session, monkeypatch):
    """The wiring: new footage must not trigger a whole-library rebuild any more."""
    from app.db.session import session_scope
    from app.scanner.discovery import ScanSummary
    from app.workers.scheduler import Scheduler

    builder = JourneyBuilder()
    await _library(db_session, 4)
    await builder.rebuild(db_session)
    _clip(db_session, "d3c2", _drive_start(3) + timedelta(seconds=120))
    await db_session.commit()

    calls: list[datetime | None] = []
    original = JourneyBuilder.rebuild

    async def recording_rebuild(self, session, *, since=None):
        calls.append(since)
        return await original(self, session, since=since)

    monkeypatch.setattr(JourneyBuilder, "rebuild", recording_rebuild)
    await Scheduler()._post_scan_maintenance(ScanSummary(new=1, seen=9))

    assert calls == [_drive_start(2)], f"expected one partial rebuild, got {calls}"
    async with session_scope() as session:
        assert await JourneyBuilder().stale_since(session) is None


async def test_a_quiet_scan_rebuilds_nothing(db_session, monkeypatch):
    from app.scanner.discovery import ScanSummary
    from app.workers.scheduler import Scheduler

    await _library(db_session, 3)
    await JourneyBuilder().rebuild(db_session)
    await db_session.commit()

    calls: list[datetime | None] = []

    async def no_rebuild(self, session, *, since=None):
        calls.append(since)
        return 0

    monkeypatch.setattr(JourneyBuilder, "rebuild", no_rebuild)
    await Scheduler()._post_scan_maintenance(ScanSummary(new=0, changed=2, seen=6))
    assert calls == []
