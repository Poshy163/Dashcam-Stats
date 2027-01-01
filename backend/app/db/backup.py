"""Online SQLite backups and restart-safe restore staging."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from app.config import get_config
from app.db.heat_index import heat_index_needs_refresh, refresh_heat_index

_RESTORE_PUBLISH_LOCK = threading.Lock()
RESTORE_DISK_RESERVE = 64 * 1024**2


class RestoreTooLarge(ValueError):
    pass


class RestoreStorageError(OSError):
    pass


class RestoreValidationUnavailable(RuntimeError):
    pass


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


@lru_cache(maxsize=32)
def _expected_schema(revision: str) -> dict:
    # A subprocess is deliberate: Alembic uses process-global contexts, and historical
    # migration bodies may touch configuration/cache files. Neither may affect this app.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "app.db.restore_schema", revision],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        raise RestoreValidationUnavailable(
            "Backup compatibility validation is temporarily unavailable"
        ) from exc


def _validate_compatibility(connection: sqlite3.Connection) -> str:
    from alembic.script import ScriptDirectory

    from app.db.restore_schema import describe_schema
    from app.db.session import alembic_config

    revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    if len(revisions) != 1:
        raise ValueError("Backup must contain exactly one supported migration revision")
    revision = revisions[0][0]
    supported = {
        entry.revision for entry in ScriptDirectory.from_config(alembic_config()).walk_revisions()
    }
    if revision not in supported:
        raise ValueError("Backup migration revision is not supported by this application version")
    actual = describe_schema(connection)
    expected_schema = _expected_schema(revision)
    for table, expected_table in expected_schema.items():
        if table not in actual:
            raise ValueError(f"Backup schema is missing required table {table}")
        for name, expected in expected_table["columns"].items():
            if actual[table]["columns"].get(name) != expected:
                raise ValueError(f"Backup schema is incompatible at {table}.{name}")
        if actual[table]["foreign_keys"] != expected_table["foreign_keys"]:
            raise ValueError(f"Backup foreign-key schema is incompatible at {table}")
        if actual[table]["map_triggers"] != expected_table["map_triggers"]:
            raise ValueError(f"Backup map invalidation triggers are incompatible at {table}")
        if [index for index in actual[table]["indexes"] if index["unique"]] != [
            index for index in expected_table["indexes"] if index["unique"]
        ]:
            raise ValueError(f"Backup unique constraints are incompatible at {table}")
        for index in expected_table["indexes"]:
            if index not in actual[table]["indexes"]:
                raise ValueError(f"Backup index or unique constraint is missing at {table}")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Backup contains invalid foreign-key references")
    if "map_source_state" in expected_schema:
        token_shape = connection.execute(
            "SELECT typeof(revision), length(revision) FROM map_source_state WHERE id = 1"
        ).fetchone()
        if token_shape != ("blob", 16):
            raise ValueError("Backup has an invalid map source revision")
    return revision


def backup_dir() -> Path:
    path = get_config().data_dir / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


# Legacy second-resolution dashcam/pre-restore files were written directly
# under their final names and could be incomplete. Only count atomic publications.
_PUBLISHED_SNAPSHOT = re.compile(
    r"(?:(?:dashcam|pre-restore|pre-migration-[\w-]+-to-[\w-]+)-"
    r"[0-9]{8}-[0-9]{6}-[0-9]{6}|before-[a-z0-9-]+)\.db"
)


def local_backup_inventory() -> dict:
    """Inventory published names by mtime, without opening, creating or verifying files."""
    config = get_config()
    if config.database_url:
        return {"status": "external"}
    directory = config.data_dir / "backups"  # backup_dir() would create it.
    count = total = 0
    latest = None
    try:
        try:
            mode = directory.lstat().st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None:
            if not stat.S_ISDIR(mode):  # Also reject a symlink to another directory.
                return {"status": "unavailable"}
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not _PUBLISHED_SNAPSHOT.fullmatch(entry.name):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue  # A pre-migration file can be renamed during plate repair.
                    if not stat.S_ISREG(info.st_mode) or not info.st_size:
                        continue
                    count += 1
                    total += info.st_size
                    if latest is None or info.st_mtime_ns > latest.st_mtime_ns:
                        latest = info
        return {
            "status": "available",
            "count": count,
            "total_bytes": total,
            "latest_modified_at": datetime.fromtimestamp(latest.st_mtime, UTC) if latest else None,
            "latest_bytes": latest.st_size if latest else None,
        }
    except (OSError, OverflowError, ValueError):
        # A partial result would be misleading. Never expose filesystem errors or paths.
        return {"status": "unavailable"}


def validate_database(
    path: Path, *, compatible: bool = False, prepare_staged_restore: bool = False
) -> str | None:
    # Validation only receives standalone snapshots, never the active WAL database.
    # Immutable reads avoid creating sidecars beside uploads and cannot change bytes.
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        if prepare_staged_restore and heat_index_needs_refresh(connection):
            # Only rewrite our private staged copy, and only after recognising the
            # schema. integrity_check recomputes expression keys using this runtime.
            _validate_compatibility(connection)
            connection.close()
            with closing(sqlite3.connect(path)) as staged:
                staged.execute("PRAGMA trusted_schema = OFF")
                refresh_heat_index(staged)
            return validate_database(path, compatible=compatible)
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise ValueError(
                f"SQLite integrity check failed: {result[0] if result else 'no result'}"
            )
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        required = {"recordings", "processing_jobs", "alembic_version"}
        missing = required - tables
        if missing:
            raise ValueError(
                f"Not a Dashcam Analyser database; missing {', '.join(sorted(missing))}"
            )
        if compatible:
            return _validate_compatibility(connection)
        return None
    except sqlite3.DatabaseError as exc:
        raise ValueError("Backup is not a valid SQLite application database") from exc
    finally:
        connection.close()


def _create_snapshot(target: Path, *, checkpoint: bool = False) -> Path:
    """Keep incomplete snapshots private, and leave room for the live database."""
    source_path = get_config().db_path
    if not source_path.is_file():
        raise FileNotFoundError("Database file does not exist")
    source = destination = None
    temporary = None
    try:
        source = sqlite3.connect(str(source_path))
        if checkpoint:
            result = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if result and result[0]:
                raise OSError("Cannot restore while the existing database is busy")
        # A stepped backup otherwise starts over when another connection
        # commits between chunks. Pin the initial WAL view without blocking
        # archive writes. Rollback-journal databases keep the original behaviour.
        if source.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            source.execute("BEGIN")
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        page_count = source.execute("PRAGMA page_count").fetchone()[0]

        def check_space(_status: int, remaining: int, _total: int) -> None:
            if shutil.disk_usage(target.parent).free < remaining * page_size + RESTORE_DISK_RESERVE:
                raise RestoreStorageError("Insufficient free space to safely create the backup")

        check_space(0, page_count, page_count)
        descriptor, name = tempfile.mkstemp(prefix="backup-", suffix=".tmp", dir=target.parent)
        temporary = Path(name)
        os.close(descriptor)
        destination = sqlite3.connect(str(temporary))
        source.backup(destination, pages=1024, progress=check_space)
        # Release the reader before validation so the WAL can checkpoint.
        # The outer finally also closes it on a failed copy.
        source.close()
        source = None
        # Pre-migration backups can run before startup has rebuilt the live index.
        refresh_heat_index(destination)
        destination.close()
        destination = None
        validate_database(temporary)
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        _sync_directory(target.parent)
        return target
    finally:
        if destination is not None:
            destination.close()
        if source is not None:
            source.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def create_backup() -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    return _create_snapshot(backup_dir() / f"dashcam-{stamp}.db")


_DOWNLOAD_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}-[0-9a-f]{64}")
_creating: dict[tuple[asyncio.AbstractEventLoop, Path], asyncio.Task] = {}


def _identity(info: os.stat_result) -> list[int]:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
        raise FileNotFoundError
    # Windows lstat and fstat disagree on ctime after atomic rename.
    changed = info.st_birthtime_ns if os.name == "nt" else info.st_ctime_ns
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed]


def _download(root: Path, key: str) -> tuple[Path, os.stat_result, dict]:
    # Only explicit, checksummed exports are addressable. Never turn a path,
    # migration backup or staged restore supplied by a client into a download.
    if not _DOWNLOAD_ID.fullmatch(key) or not stat.S_ISDIR(root.lstat().st_mode):
        raise FileNotFoundError
    stamp, digest = key.rsplit("-", 1)
    path = root / f"dashcam-{stamp}.db"
    manifest = root / f"{key}.download"
    info = path.lstat()
    marker = manifest.lstat()
    if (
        not stat.S_ISREG(marker.st_mode)
        or marker.st_size > 512
        or _identity(info) != json.loads(manifest.read_bytes())
    ):
        raise FileNotFoundError
    return (
        path,
        info,
        {
            "id": key,
            "sha256": digest,
            "size_bytes": info.st_size,
            "created_at": datetime.fromtimestamp(info.st_mtime, UTC),
        },
    )


def download_snapshot(key: str) -> tuple[Path, os.stat_result, dict]:
    return _download(get_config().data_dir / "backups", key)


def recent_downloads() -> list[dict]:
    config = get_config()
    root = config.data_dir / "backups"
    result = []
    try:
        if config.database_url or not stat.S_ISDIR(root.lstat().st_mode):
            return []
        for marker in sorted(root.glob("*.download"), reverse=True):
            try:
                result.append(_download(root, marker.stem)[2])
            except (ValueError, OverflowError, OSError):
                continue
            if len(result) >= 5:
                break
    except OSError:
        return []
    return result


def _publish_download() -> dict:
    root = backup_dir()
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise OSError("Invalid backup directory")
    path = create_backup()
    before = _identity(path.lstat())
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if before != _identity(os.fstat(stream.fileno())) or before != _identity(path.lstat()):
            raise OSError("Snapshot changed during hashing")
    key = f"{path.stem.removeprefix('dashcam-')}-{digest}"
    fd, name = tempfile.mkstemp(dir=root)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as manifest:
            manifest.write(json.dumps(before).encode("ascii"))
            manifest.flush()
            os.fsync(manifest.fileno())
        os.replace(tmp, root / f"{key}.download")
        _sync_directory(root)
    finally:
        tmp.unlink(missing_ok=True)
    return _download(root, key)[2]


async def create_download() -> dict:
    """One web process coalesces callers, including after a client disconnect."""
    key = (asyncio.get_running_loop(), get_config().data_dir)
    task = _creating.get(key)
    if task is None:
        task = asyncio.create_task(asyncio.to_thread(_publish_download))
        _creating[key] = task

        def finished(done: asyncio.Task) -> None:
            _creating.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
    return await asyncio.shield(task)


def create_pre_migration_backup(from_revision: str, to_revision: str) -> Path:
    """Create and validate an atomic snapshot before Alembic changes an existing DB."""
    safe_from = "".join(char for char in from_revision if char.isalnum() or char in "-_")
    safe_to = "".join(char for char in to_revision if char.isalnum() or char in "-_")
    if not safe_from or not safe_to:
        raise ValueError("Migration revisions are not safe backup filename components")
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    directory = backup_dir()
    target = directory / f"pre-migration-{safe_from}-to-{safe_to}-{stamp}.db"
    return _create_snapshot(target)


def ensure_plate_repair_backup(revision: str) -> Path:
    """One atomically published recovery snapshot before each plate algorithm upgrade."""
    if not revision or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in revision):
        raise ValueError("Invalid plate revision")
    target = backup_dir() / f"before-{revision}.db"
    if target.is_file():
        return target
    # Reuse the validated, fsynced online-backup implementation. Publishing a stable
    # name means restarts/sweeps do not create another gigabyte-sized backup each time.
    temporary = create_pre_migration_backup("plate-repair", revision)
    os.replace(temporary, target)
    return target


class RestoreUpload:
    """One bounded upload, with private bytes until validation and atomic publication."""

    def __init__(self, expected_size: int | None = None):
        self.limit = get_config().restore_max_bytes
        if expected_size is not None and expected_size > self.limit:
            raise RestoreTooLarge(f"Backup exceeds the {self.limit} byte restore limit")
        self.directory = backup_dir()
        self._check_space(expected_size or 0)
        fd, name = tempfile.mkstemp(prefix="restore-upload-", suffix=".tmp", dir=self.directory)
        self.path = Path(name)
        self.handle = os.fdopen(fd, "wb")
        self.size = 0
        self.expected_size = expected_size
        self.revision: str | None = None
        self.abandoned = threading.Event()

    def _check_space(self, additional: int) -> None:
        if shutil.disk_usage(self.directory).free < additional + RESTORE_DISK_RESERVE:
            raise RestoreStorageError("Insufficient free space to safely receive the backup")

    def write(self, data: bytes) -> None:
        if self.size + len(data) > self.limit:
            raise RestoreTooLarge(f"Backup exceeds the {self.limit} byte restore limit")
        self._check_space(len(data))
        self.handle.write(data)
        self.size += len(data)

    def validate(self) -> None:
        if not self.size:
            raise ValueError("Backup is empty")
        if self.expected_size is not None and self.size != self.expected_size:
            raise ValueError("Backup upload is incomplete")
        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.handle.close()
        self.revision = validate_database(self.path, compatible=True, prepare_staged_restore=True)

    def publish(self) -> Path:
        if self.revision is None:
            raise ValueError("Backup must be validated before publication")
        pending = self.directory / "restore.pending.db"
        # Concurrent complete uploads may replace each other, but can never mix bytes or
        # validate one request's file and publish another's. Last completed publish wins.
        with _RESTORE_PUBLISH_LOCK:
            if self.abandoned.is_set():
                raise ValueError("Backup upload was cancelled")
            os.replace(self.path, pending)
            _sync_directory(self.directory)
        return pending

    def close(self) -> None:
        try:
            self.handle.close()
        finally:
            self.path.unlink(missing_ok=True)


def stage_restore(data: bytes) -> Path:
    """Compatibility helper for local callers; HTTP uploads use the streaming class."""
    upload = RestoreUpload(len(data))
    try:
        upload.write(data)
        upload.validate()
        return upload.publish()
    finally:
        upload.close()


def apply_pending_restore() -> bool:
    pending = backup_dir() / "restore.pending.db"
    if not pending.is_file():
        return False
    revision = validate_database(pending, compatible=True, prepare_staged_restore=True)
    if revision is not None and "map_source_state" in _expected_schema(revision):
        # A restore starts a new cache lineage, even if someone edited this backup
        # outside the application. Rekey before atomic replacement. Closing the last
        # connection checkpoints any WAL pages back into the staged file.
        with closing(sqlite3.connect(pending)) as connection, connection:
            connection.execute("UPDATE map_source_state SET revision = randomblob(16) WHERE id = 1")
            if "map_heat_cells" in _expected_schema(revision):
                connection.execute("UPDATE map_source_state SET heat_cells_ready = 0 WHERE id = 1")
            if "route_revision" in _expected_schema(revision)["journeys"]["columns"]:
                connection.execute("UPDATE journeys SET route_revision = randomblob(16)")
                connection.execute(
                    "UPDATE map_source_state SET unassigned_route_revision = randomblob(16) WHERE id = 1"
                )
    database = get_config().db_path
    if database.is_file():
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        previous = backup_dir() / f"pre-restore-{stamp}.db"
        _create_snapshot(previous, checkpoint=True)
        for suffix in ("-wal", "-shm"):
            Path(f"{database}{suffix}").unlink(missing_ok=True)
    os.replace(pending, database)
    _sync_directory(database.parent)
    return True
