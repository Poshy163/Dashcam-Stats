"""Coverage for navigation, filtered history totals and storage reporting."""

from types import SimpleNamespace

from sqlalchemy import event

from app.api.routes import system
from app.db.models import Recording, RecordingState
from app.db.session import get_engine
from app.ingest.models import RunState
from app.ingest.status import get_status
from app.media import hevc_archive


async def test_activity_is_scoped_and_does_not_read_full_history(client, monkeypatch):
    monkeypatch.setattr(system.remote, "pool_status", lambda: {"healthy": True})
    monkeypatch.setattr(system.remote, "scheduler_healthy", lambda: True)
    monkeypatch.setattr(hevc_archive, "status", lambda *_: 1 / 0)
    monkeypatch.setattr(hevc_archive, "_archive_totals", lambda *_: 1 / 0)
    monkeypatch.setattr(system, "current_usage", lambda *_: 1 / 0)
    ingest = get_status()
    monkeypatch.setattr(ingest, "current_file", "/private/filename")
    monkeypatch.setattr(ingest, "state", RunState.RUNNING)
    monkeypatch.setattr(ingest, "unit_online", True)
    engine = get_engine().sync_engine
    reads = []

    def observe(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        response = await client.get("/api/activity")
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert response.status_code == 200
    data = response.json()
    assert data["worker_available"] is True
    assert data["backup"]["state"] == "running"
    assert data["backup"]["unit_online"] is True
    assert "filename" not in response.text
    assert data["archive"]["running"] == 0
    assert "history" not in data["archive"] and "eligible" not in data["archive"]
    assert not any("GROUP BY" in q.upper() for q in reads)
    assert sum("hevc_archive" in q.lower() for q in reads) <= 1


async def test_failed_worker_never_reports_active_or_idle_archive(client, monkeypatch):
    monkeypatch.setattr(system.remote, "pool_status", lambda: {"healthy": False})
    monkeypatch.setattr(hevc_archive, "activity", lambda *_: 1 / 0)
    data = (await client.get("/api/activity")).json()
    assert not data["worker_available"] and data["archive"] is None
    assert "state" in data["backup"]


async def test_volume_is_independent_of_index_and_limit(client, temp_dirs, monkeypatch):
    _, footage = temp_dirs
    monkeypatch.setattr(system, "is_mount_point", lambda p: p == footage.resolve())
    monkeypatch.setattr(system.shutil, "disk_usage", lambda _p: SimpleNamespace(free=0, total=1000))
    result = (await client.get("/api/status")).json()["storage"]
    assert result["volume_free_bytes"] == 0
    assert result["volume_total_bytes"] == 1000
    assert result["used_bytes"] == 0
    assert result["limit_bytes"] > result["volume_total_bytes"]
    assert result["reserve_bytes"] == 5_000_000_000
    monkeypatch.setattr(system, "is_mount_point", lambda _: False)
    assert system._volume_space(True) == (None, None)

    def missing(_path):
        raise FileNotFoundError

    monkeypatch.setattr(system.shutil, "disk_usage", missing)
    assert system._volume_space(False) == (None, None)
    assert list(footage.iterdir()) == []


async def test_available_and_history_counts_follow_filters_before_paging(client, db_session):
    for name, state, absent in [
        ("trip-a", RecordingState.COMPLETED, False),
        ("trip-b", RecordingState.DELETED, False),
        ("trip-c", RecordingState.COMPLETED, True),
        ("other", RecordingState.COMPLETED, True),
    ]:
        db_session.add(Recording(filename=name, rel_path=name, state=state, file_missing=absent))
    await db_session.commit()
    for mode, expected in [("all", 3), ("missing", 2), ("available", 1)]:
        data = (
            await client.get(f"/api/recordings?search=trip&page_size=1&availability={mode}")
        ).json()
        assert (data["total"], data["pages"]) == (expected, expected)
        assert (data["available_count"], data["history_count"]) == (1, 2)
        assert len(data["items"]) == 1
        if mode == "available":
            assert data["items"][0]["filename"] == "trip-a"
