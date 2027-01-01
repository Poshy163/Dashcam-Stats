"""Rehearse SQLite recovery on a disposable copy, without starting any services.

Run only on a trusted standalone backup. Optional media roots are read-only inputs,
never inferred from the database. Output contains counts, no records or credentials.
See docs/recovery-drill.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

DISABLE = (
    "ingest.enabled",
    "storage.enable_deletion",
    "storage.cleanup_enabled",
    "storage.delete_idle",
    "storage.delete_parked_journeys",
    "storage.hevc_enabled",
)


def sample_assets(db: sqlite3.Connection, roots: dict[str, Path], limit: int) -> dict:
    from app.core.paths import PathTraversalError, safe_join
    from app.media import hevc_store as store

    def check(kind: str, root: str, query: str, validate):
        if root not in roots:
            report[kind] = {"status": "not_requested"}
            return
        rows = db.execute(query + " LIMIT ?", (limit,)).fetchall()
        passed = 0
        for relative, *fields in rows:
            try:
                path = safe_join(roots[root], relative)
                if path.is_file() and validate(path, *fields):
                    passed += 1
            except (PathTraversalError, OSError, RuntimeError, ValueError, TypeError, KeyError):
                continue
        status = "no_candidates" if not rows else "ok" if passed == len(rows) else "mismatch"
        report[kind] = {"status": status, "sampled": len(rows), "matched": passed}

    def archived(path, original, size, evidence):
        proof = json.loads(evidence)
        stat = store.identity(path)
        return (
            stat == (size, proof["mtime_ns"])
            and store.archive_identity(path) == (original, *stat)
            and store.digest(path) == proof["output_hash"]
        )

    def crop(path):
        import cv2
        import numpy as np

        if not 0 < path.stat().st_size <= 16 * 1024**2:
            return False
        try:
            return (
                cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                is not None
            )
        except cv2.error:
            return False

    report = {}
    check(
        "protected_or_event",
        "footage",
        """
          SELECT rel_path, size_bytes, mtime_ns FROM recordings
          WHERE (protected OR event_type IS NOT NULL) AND NOT file_missing
          ORDER BY id DESC""",
        lambda p, size, ts: store.identity(p) == (size, ts) and not store.archive_identity(p),
    )
    check(
        "archive_and_receipt",
        "footage",
        """
          SELECT r.rel_path, a.source_bytes, a.output_bytes, a.evidence
          FROM hevc_archives a JOIN recordings r ON r.id = a.recording_id
          WHERE a.state = 'completed' AND NOT r.file_missing
          ORDER BY a.updated_at DESC, a.recording_id DESC""",
        archived,
    )
    check(
        "plate_crops",
        "media",
        """
          SELECT plate_crop_path FROM plate_observations WHERE plate_crop_path IS NOT NULL
          ORDER BY id DESC""",
        crop,
    )
    check(
        "obd_bundles",
        "bundles",
        """
          SELECT b.filename, b.size_bytes, b.bundle_hash
          FROM obd_bundles b JOIN obd_drives d ON d.bundle_id = b.id
          WHERE b.state = 'stored' ORDER BY b.id DESC""",
        lambda p, size, digest: p.stat().st_size == size and store.digest(p) == digest,
    )
    return report


def rehearse(source: Path, roots: dict[str, Path], limit: int) -> dict:
    # Standalone CLI process only. No arbitrary staging path or connection URL.
    if (
        source.is_symlink()
        or not source.is_file()
        or source.name.lower() in {"dashcam.db", "restore.pending.db"}
        or any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-journal"))
    ):
        raise ValueError("expected standalone database backup")
    for root in roots.values():
        if not root.is_dir():
            raise ValueError("unavailable sample directory")
    with tempfile.TemporaryDirectory(prefix="dashcam-rehearsal-") as directory:
        sandbox = Path(directory).resolve()
        data = sandbox / "data"
        isolated = sandbox / "empty-footage"
        isolated.mkdir()
        os.environ.pop("DASHCAM_DATABASE_URL", None)
        os.environ.update(
            DASHCAM_DATA_DIR=str(data),
            DASHCAM_FOOTAGE_DIR=str(isolated),
            DASHCAM_SPAWN_WORKER="false",
        )
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import get_config
        from app.db.backup import apply_pending_restore
        from app.db.session import upgrade_to_head

        cfg = get_config()
        if cfg.db_path != data / "dashcam.db" or cfg.footage_dir != isolated or cfg.database_url:
            raise RuntimeError("isolation check failed")
        size = source.stat().st_size
        if shutil.disk_usage(sandbox).free < size * 3 + 512 * 1024**2:
            raise OSError("insufficient scratch space")
        pending = data / "backups" / "restore.pending.db"
        pending.parent.mkdir(parents=True)
        with source.open("rb") as reader, pending.open("xb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
        with pending.open("rb") as copy:
            digest = hashlib.file_digest(copy, "sha256").hexdigest()
        if pending.stat().st_size != size or not apply_pending_restore():
            raise ValueError("restore failed")
        # Disable in the disposable copy only. No app lifespan, poller, scanner,
        # workers or scheduler run at any point in the rehearsal.
        with closing(sqlite3.connect(cfg.db_path)) as db, db:
            old = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            db.executemany(
                "UPDATE app_settings SET value='false' WHERE key=?", [(k,) for k in DISABLE]
            )
            db.execute(
                "UPDATE app_settings SET value=? WHERE key='general.footage_dir'",
                (json.dumps(str(isolated)),),
            )
        upgrade_to_head()
        with closing(sqlite3.connect(cfg.db_path)) as db:
            db.execute("PRAGMA query_only = ON")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("post-migration relationship check failed")
            counts = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "recordings",
                    "journeys",
                    "obd_drives",
                    "obd_samples",
                    "hevc_archives",
                    "plate_observations",
                    "app_settings",
                )
            }
            counts["journeys_with_recordings"] = db.execute(
                "SELECT count(*) FROM journeys j WHERE EXISTS "
                "(SELECT 1 FROM recordings r WHERE r.journey_id=j.id)"
            ).fetchone()[0]
            counts["drives_with_samples"] = db.execute(
                "SELECT count(*) FROM obd_drives d WHERE EXISTS "
                "(SELECT 1 FROM obd_samples s WHERE s.drive_db_id=d.id)"
            ).fetchone()[0]
            return {
                "database": "restored",
                "bytes": size,
                "sha256": digest,
                "original_revision": old,
                "restored_revision": db.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()[0],
                "rows": counts,
                "samples": sample_assets(db, roots, limit),
                "checked_at": datetime.now(UTC).isoformat(),
            }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    for key in ("footage", "media", "bundles"):
        parser.add_argument(f"--{key}", type=Path)
    parser.add_argument("--samples", type=int, default=3, choices=range(1, 11))
    args = parser.parse_args()
    roots = {k: getattr(args, k) for k in ("footage", "media", "bundles") if getattr(args, k)}
    try:
        report = rehearse(args.backup, roots, args.samples)
    except Exception as exc:
        print(json.dumps({"rehearsal": "failed", "error": type(exc).__name__}))
        return 1
    print(json.dumps(report, indent=2))
    return 2 if any(item["status"] == "mismatch" for item in report["samples"].values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
