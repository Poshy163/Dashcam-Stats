"""The inventory only reads metadata from atomically published local snapshots."""

import os
from datetime import UTC, datetime

import pytest

from app.config import AppConfig
from app.db import backup


@pytest.fixture
def folder(tmp_path, monkeypatch):
    config = AppConfig(data_dir=tmp_path, database_url=None)
    monkeypatch.setattr(backup, "get_config", lambda: config)
    return tmp_path / "backups"


def test_published_snapshot_metadata_ignores_unrelated_files_and_uploads(folder):
    assert backup.local_backup_inventory() == {
        "status": "available",
        "count": 0,
        "total_bytes": 0,
        "latest_modified_at": None,
        "latest_bytes": None,
    }
    assert not folder.exists()
    folder.mkdir()
    stamp = "20261231-035959-999999"
    for i, name in enumerate(
        [
            f"dashcam-{stamp}.db",
            f"pre-restore-{stamp}.db",
            f"pre-migration-0037-to-0038-{stamp}.db",
            "before-plates-v4.db",
        ],
        1,
    ):
        path = folder / name
        path.write_bytes(b"x" * i)
        os.utime(path, (1000 + i, 1000 + i))
    for name in [
        "backup-part.tmp",
        "restore-upload-example.tmp",
        "restore.pending.db",
        "dashcam-20261231-035959.db",
        "dashcam-secret.db",
        "new.db",
        f"dashcam-{stamp}.db-wal",
    ]:
        (folder / name).write_bytes(b"not a snapshot")
    (folder / "before-empty.db").touch()
    (folder / "before-directory.db").mkdir()
    assert backup.local_backup_inventory() == {
        "status": "available",
        "count": 4,
        "total_bytes": 10,
        "latest_modified_at": datetime.fromtimestamp(1004, UTC),
        "latest_bytes": 4,
    }


def test_inventory_does_not_follow_links(folder):
    folder.mkdir()
    target = folder.parent / "other.db"
    target.write_bytes(b"private")
    try:
        (folder / "before-link.db").symlink_to(target)
    except OSError:
        pytest.skip("Cannot create links on this filesystem")
    assert backup.local_backup_inventory()["count"] == 0
    real = folder.rename(folder.parent / "real")
    folder.symlink_to(real, target_is_directory=True)
    assert backup.local_backup_inventory() == {"status": "unavailable"}


def test_inventory_failure_does_not_leak_details_or_claim_zero(folder, monkeypatch):
    folder.mkdir()

    def denied(path):
        raise PermissionError("private path")

    monkeypatch.setattr(backup.os, "scandir", denied)
    assert backup.local_backup_inventory() == {"status": "unavailable"}
    monkeypatch.setattr(
        backup, "get_config", lambda: AppConfig(database_url="postgresql://local/db")
    )
    assert backup.local_backup_inventory() == {"status": "external"}


async def test_database_diagnostics_report_completed_snapshot(client, app_config):
    if app_config.database_url:
        result = (await client.get("/api/system/database")).json()
        assert result["local_backups"] == {"status": "external"}
        return
    path = backup.create_backup()
    result = (await client.get("/api/system/database")).json()["local_backups"]
    assert result["status"] == "available"
    assert result["count"] >= 1
    assert result["latest_bytes"] == path.stat().st_size
    assert result["latest_modified_at"]
    assert path.name not in str(result)
