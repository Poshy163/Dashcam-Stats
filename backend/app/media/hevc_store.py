"""Crash-safe HEVC file publication. A receipt is never a camera deletion receipt.

The recording name stays stable. An extra hard link pins the original inode until
the new file is durable and its matching database row has committed. A crash before
that commit is rolled back, one after it finishes releasing the original.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.config import get_config
from app.db.session import _acquire_file_lock, _release_file_lock


@contextmanager
def publication_lock(path: Path | None = None, *, cpu_slot: int | None = None) -> Iterator[None]:
    """Short, non-blocking cross-process lock for the web and worker containers."""
    key = (
        ("encoder" if cpu_slot is None else f"cpu-retry-{cpu_slot}")
        if path is None
        else hashlib.sha256(os.fsencode(str(path.absolute()))).hexdigest()[:2]
    )
    locks = get_config().data_dir / "run" / "publication-locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / key).open("a+b") as handle:
        _acquire_file_lock(handle, 0)
        try:
            yield
        finally:
            _release_file_lock(handle)


def _exists(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise OSError("unsafe HEVC marker")
    return True


def _sync(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _marker(path: Path, suffix: str) -> Path:
    # Same directory for atomic replacement on network mounts. None of these
    # hidden names has a recognised footage extension.
    key = hashlib.sha256(os.fsencode(path.name)).hexdigest()
    return path.parent / f".hevc-{key}.{suffix}"


def archiving(path: Path) -> bool:
    return _exists(_marker(path, "original"))


def locked(path: Path) -> bool:
    return _exists(_marker(path, "locked"))


def mark_locked(path: Path) -> None:
    with publication_lock(path):
        marker = _marker(path, "locked")
        if not _exists(marker):
            with marker.open("xb") as stream:
                os.fsync(stream.fileno())
            _sync(path.parent)


def archive_identity(path: Path) -> tuple[int, int, int] | None:
    """Original byte count and verified replacement stat, for backup planning only."""
    receipt = _marker(path, "receipt")
    try:
        if not _exists(receipt):
            return None
        with os.fdopen(
            os.open(
                receipt,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0),
            ),
            "rb",
        ) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError("invalid HEVC receipt")
            raw = f.read(513)
    except FileNotFoundError:
        return None
    try:
        values = json.loads(raw)
        if (
            len(raw) > 512
            or not isinstance(values, list)
            or len(values) != 3
            or any(type(n) is not int or n <= 0 for n in values)
            or values[0] <= values[1]
        ):
            raise ValueError
        return values[0], values[1], values[2]
    except (ValueError, UnicodeError) as exc:
        raise OSError("invalid HEVC receipt") from exc


def identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("expected a regular media file")
    return info.st_size, info.st_mtime_ns


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@dataclass(frozen=True)
class Swap:
    path: Path
    token: str

    @property
    def target(self) -> Path:
        if uuid.UUID(self.token).hex != self.token:
            raise ValueError("invalid staging token")
        return self.path.parent / f".hevc-{self.token}.partial"

    @property
    def backup(self) -> Path:
        return _marker(self.path, "original")

    def discard(self) -> None:
        if _exists(self.target):
            self.target.unlink()

    def publish(self, source: tuple[int, int], encoded: tuple[int, int]) -> None:
        # Caller holds the publication lock and has already persisted its intent.
        if (
            identity(self.path) != source
            or identity(self.target) != encoded
            or locked(self.path)
            or archive_identity(self.path) is not None
        ):
            raise OSError("archive source or output changed")
        if self.path.lstat().st_nlink != 1 or self.target.lstat().st_nlink != 1:
            raise OSError("unexpected link count")
        os.link(self.path, self.backup, follow_symlinks=False)
        _sync(self.path.parent)
        if not os.path.samefile(self.path, self.backup) or identity(self.backup) != source:
            raise OSError("original changed during publication")
        os.replace(self.target, self.path)
        _sync(self.path.parent)
        if identity(self.path) != encoded:
            raise OSError("published stat differs")

    def rollback(self, original_hash: str, encoded_hash: str) -> None:
        if archiving(self.path):
            if digest(self.backup) != original_hash:
                raise OSError("original requires manual review")
            if os.path.samefile(self.path, self.backup):
                self.backup.unlink()
            elif _exists(self.path) and digest(self.path) == encoded_hash:
                os.replace(self.backup, self.path)
            else:
                raise OSError("conflicting file at archive destination")
            _sync(self.path.parent)
        self.discard()

    def finish(self, expected: tuple[int, int, int]) -> None:
        if identity(self.path) != expected[1:] or locked(self.path):
            raise OSError("retaining original for review")
        receipt = _marker(self.path, "receipt")
        prior = archive_identity(self.path)
        if prior is None:
            temp = self.target
            self.discard()
            with temp.open("xb") as f:
                f.write(json.dumps(expected).encode())
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, receipt)
            _sync(self.path.parent)
        elif prior != expected:
            raise OSError("conflicting archive receipt")
        if archiving(self.path):
            self.backup.unlink()
            _sync(self.path.parent)
