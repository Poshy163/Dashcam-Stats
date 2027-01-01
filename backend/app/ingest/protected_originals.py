"""Preserve the camera original when an incident is locked after HEVC publication."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.logging import get_logger
from app.ingest import adb
from app.ingest.models import DeltaPlan, RemoteFile
from app.media import hevc_store

log = get_logger(__name__)
DIRECTORY = ".protected-originals"


@dataclass(frozen=True, slots=True)
class Original:
    item: RemoteFile
    receipt: tuple[int, int, int]
    digest: str

    def path(self, root: Path) -> Path:
        # The basename identifies the capture and stores its full SHA-256. A
        # reused camera name can coexist with an earlier, different incident.
        if not adb.is_safe_name(self.item.name) or not re.fullmatch("[0-9a-f]{64}", self.digest):
            raise OSError("unsafe incident identity")
        return root / DIRECTORY / f"{self.item.name}.{self.digest}.original"

    def check_archive(self, root: Path) -> None:
        path = root / self.item.name
        if (
            not hevc_store.locked(path)
            or hevc_store.archiving(path)
            or hevc_store.archive_identity(path) != self.receipt
            or hevc_store.identity(path) != self.receipt[1:]
        ):
            raise OSError("incident archive changed")


def _directory(path: Path) -> tuple[int, int]:
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or (
        getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError("unsafe incident directory")
    return entry.st_dev, entry.st_ino


def _sync(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _identity(entry: os.stat_result) -> tuple[int, int, int, int, int]:
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise OSError("unsafe incident file")
    # Windows path and handle queries disagree on ctime for a rewritten file.
    changed = getattr(entry, "st_birthtime_ns", 0) if os.name == "nt" else entry.st_ctime_ns
    return entry.st_dev, entry.st_ino, entry.st_size, entry.st_mtime_ns, changed


def _verify(path: Path, original: Original) -> tuple[int, int, int, int, int]:
    before = _identity(path.lstat())
    if before[2] != original.item.size:
        raise OSError("incomplete incident file")
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "r+b") as stream:
        if _identity(os.fstat(stream.fileno())) != before:
            raise OSError("incident file changed before verification")
        os.fsync(stream.fileno())
        if (
            hashlib.file_digest(stream, "sha256").hexdigest() != original.digest
            or _identity(os.fstat(stream.fileno())) != before
            or _identity(path.lstat()) != before
        ):
            raise OSError("incident file does not match camera evidence")
    return before


def _already_saved(root: Path, original: Original) -> bool:
    path = original.path(root)
    original.check_archive(root)
    try:
        directory = _directory(path.parent)
        path.lstat()
    except FileNotFoundError:
        return False
    verified = _verify(path, original)
    # Repeat both directory flushes after a prior interrupted publication.
    _sync(path.parent)
    _sync(root)
    if _directory(path.parent) != directory or _identity(path.lstat()) != verified:
        raise OSError("incident changed after verification")
    original.check_archive(root)
    return True


async def resolve(
    address: str,
    root: Path,
    plan: DeltaPlan,
    camera: str,
    proofs: dict[str, Original],
    cancelled: Callable[[], bool],
) -> list[RemoteFile]:
    """Resolve late locks before starting a listener. Unproven items stay pending."""
    if not plan.late_locks:
        return []
    pending: list[RemoteFile] = []
    keep: list[RemoteFile] = []
    for item in plan.files:
        receipt = plan.late_locks.get(item.name)
        if receipt is None or (camera != "both" and not item.name.endswith(f"_{camera}.ts")):
            keep.append(item)
            continue
        try:
            digest = None if cancelled() else await adb.locked_digest(address, item)
            if not digest:
                raise OSError("missing verified incident digest")
            original = Original(item, receipt, digest)
            if await asyncio.to_thread(_already_saved, root, original):
                plan.backlog_files -= 1
                plan.backlog_bytes -= item.size
                continue
            proofs[item.name] = original
            keep.append(item)
        except (OSError, adb.AdbError):
            log.warning("camera incident verification pending", file=item.name)
            pending.append(item)
    plan.files = keep
    return pending


def publish(staging: Path, root: Path, original: Original) -> None:
    """Pin only a complete, matching staged inode under a new exclusive name."""
    target = original.path(root)
    staged = staging / original.item.name
    root_id, staging_id = _directory(root), _directory(staging)
    before = _verify(staged, original)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    directory = _directory(target.parent)
    _sync(root)
    with hevc_store.publication_lock(root / original.item.name):
        original.check_archive(root)
        if (
            _directory(root) != root_id
            or _directory(staging) != staging_id
            or _directory(target.parent) != directory
            or _identity(staged.lstat()) != before
        ):
            raise OSError("incident changed before publication")
        # No overwrite, even for a stale or conflicting existing preservation.
        os.link(staged, target, follow_symlinks=False)
        _sync(target.parent)
        if not os.path.samestat(staged.lstat(), target.lstat()):
            raise OSError("incident changed during publication")
        staged.unlink()
        _sync(staging)
        if _identity(target.lstat())[:4] != before[:4] or _directory(target.parent) != directory:
            raise OSError("incident publication could not be verified")
        original.check_archive(root)
