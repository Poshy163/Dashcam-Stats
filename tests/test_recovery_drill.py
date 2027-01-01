"""The CLI must exercise restore only on a private copy and report gaps honestly."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from scripts.check_recovery import sample_assets

from app.config import get_config
from app.db.backup import create_backup
from app.media import hevc_store


def invoke(path):
    script = Path(__file__).resolve().parents[1] / "backend/scripts/check_recovery.py"
    return subprocess.run(
        [sys.executable, str(script), str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "DASHCAM_DATABASE_URL": "sqlite:///must-not-be-used.db"},
    )


@pytest.mark.sqlite_only
async def test_real_restore_in_sandbox_never_stages_on_server(db_session):
    cfg = get_config()
    pending = cfg.data_dir / "backups/restore.pending.db"
    backup = create_backup()
    before = backup.read_bytes()
    result = invoke(backup)
    assert result.returncode == 0, result.stdout
    report = json.loads(result.stdout)
    assert report["database"] == "restored"
    assert report["original_revision"] == report["restored_revision"]
    assert report["sha256"] == hashlib.sha256(before).hexdigest()
    assert all(v["status"] == "not_requested" for v in report["samples"].values())
    assert backup.read_bytes() == before and not pending.exists()
    assert not Path("must-not-be-used.db").exists()


def test_refuses_live_database_and_incomplete_copy(tmp_path):
    for name in ["dashcam.db", "restore.pending.db", "broken.db"]:
        p = tmp_path / name
        p.write_bytes(b"this is not a database")
        result = invoke(p)
        assert result.returncode == 1
        assert json.loads(result.stdout)["rehearsal"] == "failed"
        assert p.read_bytes() == b"this is not a database"
        assert str(tmp_path) not in result.stdout


def test_media_comparison_requires_both_bytes_and_receipt(tmp_path):
    asset = tmp_path / "test.mp4"
    asset.write_bytes(b"candidate")
    size, ts = hevc_store.identity(asset)
    proof = json.dumps({"output_hash": hevc_store.digest(asset), "mtime_ns": ts})
    db = sqlite3.connect(":memory:")
    try:
        db.executescript("""
        CREATE TABLE recordings(id, rel_path, size_bytes, mtime_ns, protected, event_type, file_missing);
        CREATE TABLE hevc_archives(recording_id, source_bytes, output_bytes, evidence, state, updated_at);
        INSERT INTO recordings VALUES(1,'test.mp4',9,0,0,NULL,0);
        """)
        db.execute("INSERT INTO hevc_archives VALUES(1,99,?,?,'completed',1)", (size, proof))
        root = {"footage": tmp_path}
        report = sample_assets(db, root, 1)
        assert report["protected_or_event"]["status"] == "no_candidates"
        assert report["archive_and_receipt"]["status"] == "mismatch"
        receipt = hevc_store._marker(asset, "receipt")
        receipt.write_text(json.dumps([99, size, ts]))
        assert sample_assets(db, root, 1)["archive_and_receipt"]["status"] == "ok"
        asset.write_bytes(b"changed!!")
        os.utime(asset, ns=(ts, ts))
        assert sample_assets(db, root, 1)["archive_and_receipt"]["status"] == "mismatch"
        db.execute("UPDATE recordings SET rel_path='../test.mp4'")
        assert sample_assets(db, root, 1)["archive_and_receipt"]["status"] == "mismatch"
    finally:
        db.close()
