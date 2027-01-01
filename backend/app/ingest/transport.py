"""The bulk data path: one TCP socket, one tar stream, off ``adbd`` entirely.

The unit serves ``tar c <files> | nc -l -p 9000`` and this side connects and unpacks. That
is the whole transport, and it measured 34.3 MB/s against the live unit where everything
routed through ``adbd`` capped at 10 MB/s regardless of parallelism -- see the table in
:mod:`app.ingest.adb`.

Two departures from the shell pipeline that proved the idea:

* The tar stream is read by :mod:`tarfile` in ``r|`` (streaming, non-seekable) mode rather
  than piped to a ``tar`` child. That removes ``netcat`` and ``tar`` from the image's
  requirements, gives exact byte accounting off the socket instead of inferring progress
  from ``tar xv`` chatter, and makes cancellation a flag this code checks rather than a
  signal sent to a pipeline.
* It runs on a worker thread with a blocking socket. The receive loop is pure I/O at tens
  of megabytes a second and has no business sharing the event loop that serves /health.

Resumability is per file and comes for free: whatever completed before the car pulled out
of the driveway is committed, and the size-based delta re-fetches the rest next time. That
is why this stays a single stream -- per-file connections would buy nothing and reintroduce
per-file setup cost on a link where setup was the entire original problem.
"""

from __future__ import annotations

import socket
import stat
import tarfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from app.core.logging import get_logger

log = get_logger(__name__)

#: How long to keep retrying the initial connect.
#:
#: The listener is launched detached and this side connects immediately afterwards, so a
#: few hundred milliseconds of "connection refused" while the unit gets ``nc`` up is
#: normal rather than an error.
CONNECT_RETRY_S = 10.0
#: Tight, because this interval is pure dead window. The listener comes up in a few hundred
#: milliseconds and the wait is whatever is left of the current gap when it does -- so the
#: interval is the error bar on the start of every transfer. A refused connection on the LAN
#: costs a round trip and an RST, which is nothing next to the footage the gap represents.
CONNECT_RETRY_INTERVAL_S = 0.05

#: Read timeout once connected. Generous: a stall this long means the car has gone.
SOCKET_TIMEOUT_S = 30.0

_READ_SIZE = 1 << 20
# A local tar parsing buffer, independent of the camera's optional RAM relay.
_TAR_READ_SIZE = 64 * 1024

# Legacy/test callers that do not provide authoritative remote sizes are still bounded.
# Production footage and OBD callers pass a name -> size mapping, which makes the effective
# limits the exact inventory selected for that one tar stream.
DEFAULT_MAX_MEMBER_BYTES = 16 * 1024 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 256 * 1024 * 1024 * 1024
TAR_STREAM_BASE_OVERHEAD = 64 * 1024
TAR_STREAM_MEMBER_OVERHEAD = 2 * 1024


class TransferCancelled(RuntimeError):
    """The operator asked for the pull to stop, or the app is shutting down."""


class UnsafeArchiveError(RuntimeError):
    """The stream does not match the bounded flat inventory requested from the unit."""


@dataclass(slots=True)
class TransferResult:
    files: list[str] = field(default_factory=list)
    bytes_received: int = 0
    seconds: float = 0.0
    complete: bool = False
    error: str | None = None
    retryable: bool = False

    @property
    def throughput_mbs(self) -> float:
        if self.seconds <= 0 or not self.bytes_received:
            return 0.0
        return round(self.bytes_received / self.seconds / 1_000_000, 2)


class _CountingReader:
    """A file object over the socket that counts bytes and honours cancellation.

    ``tarfile`` in streaming mode only ever calls ``read``, so this is the natural place to
    both meter throughput and give the operator a way out: the flag is checked once per
    megabyte rather than per file, so Cancel takes effect mid-file.
    """

    def __init__(
        self,
        source,
        on_bytes: Callable[[int], None] | None,
        cancel: threading.Event | None,
        maximum: int,
    ) -> None:
        self._source = source
        # A full-size buffered read waits for the *next* member when the sender
        # stalls at a boundary. Consume available bytes right away instead, so a
        # completely received clip can be published before a timeout. Simple file
        # adapters without read1 still support the regular read protocol.
        self._read = getattr(source, "read1", source.read)
        self._on_bytes = on_bytes
        self._cancel = cancel
        self._maximum = maximum
        self.total = 0
        self.connection_failed = False

    def read(self, size: int = -1) -> bytes:
        if self._cancel is not None and self._cancel.is_set():
            raise TransferCancelled("the transfer was cancelled")
        try:
            chunk = self._read(_READ_SIZE if size is None or size < 0 else size)
        except OSError:
            # Record the failing side. A timeout writing an NFS destination must not
            # be mistaken for a timeout receiving bytes from the head unit.
            self.connection_failed = True
            raise
        if chunk:
            if self.total + len(chunk) > self._maximum:
                raise UnsafeArchiveError("the raw archive stream exceeds its byte limit")
            self.total += len(chunk)
            if self._on_bytes is not None:
                self._on_bytes(len(chunk))
        return chunk

    def close(self) -> None:
        self._source.close()


def _connect(host: str, port: int, deadline: float) -> socket.socket:
    last: OSError | None = None
    while time.monotonic() < deadline:
        try:
            sock = socket.create_connection((host, port), timeout=SOCKET_TIMEOUT_S)
            sock.settimeout(SOCKET_TIMEOUT_S)
            return sock
        except OSError as exc:
            last = exc
            time.sleep(CONNECT_RETRY_INTERVAL_S)
    raise OSError(f"could not connect to {host}:{port}: {last}")


def receive(
    host: str,
    port: int,
    staging: Path,
    *,
    expected: Mapping[str, int] | set[str] | None = None,
    max_member_bytes: int = DEFAULT_MAX_MEMBER_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    on_file_started: Callable[[str], None] | None = None,
    on_file_done: Callable[[str], None] | None = None,
    on_bytes: Callable[[int], None] | None = None,
    cancel: threading.Event | None = None,
) -> TransferResult:
    """Pull the tar stream into *staging*. Blocking; call from a worker thread.

    Never raises for an interrupted transfer. A window that closes mid-file is the normal
    case this whole design expects, so it comes back as ``complete=False`` with whatever
    did arrive listed in ``files`` -- the caller commits those and lets the delta pick up
    the rest.
    """
    started = time.monotonic()
    result = TransferResult()
    if max_member_bytes < 0 or max_total_bytes < 0:
        result.error = "archive byte limits must be non-negative"
        return result
    expected_names = set(expected) if expected is not None else None
    expected_sizes: dict[str, int] | None = None
    if isinstance(expected, Mapping):
        expected_sizes = dict(expected)
        if any(
            isinstance(size, bool) or not isinstance(size, int) or size < 0
            for size in expected_sizes.values()
        ):
            result.error = "the expected archive inventory contains an invalid size"
            return result
        max_total_bytes = min(max_total_bytes, sum(expected_sizes.values()))
    raw_stream_limit = (
        max_total_bytes
        + TAR_STREAM_BASE_OVERHEAD
        + TAR_STREAM_MEMBER_OVERHEAD * len(expected_names or ())
    )
    if not staging.parent.is_dir():
        # Never ``parents=True``. The staging directory lives inside the footage share, so
        # creating its parent would materialise the share's own mount point and write a
        # whole card underneath it -- invisible once the real share mounts back over the
        # top, and gone for good if delete-after-verify then cleared the camera.
        result.error = f"the footage directory {staging.parent} does not exist"
        result.seconds = time.monotonic() - started
        return result
    staging.mkdir(exist_ok=True)

    try:
        sock = _connect(host, port, started + CONNECT_RETRY_S)
    except OSError as exc:
        result.error = str(exc)
        result.retryable = True
        result.seconds = time.monotonic() - started
        return result

    reader: _CountingReader | None = None
    try:
        with sock, sock.makefile("rb", buffering=_READ_SIZE) as stream:
            reader = _CountingReader(stream, on_bytes, cancel, raw_stream_limit)
            # ``r|`` is the streaming reader: it never seeks, which is the only thing that
            # works over a socket.
            with tarfile.open(fileobj=reader, mode="r|", bufsize=_TAR_READ_SIZE) as archive:
                seen: set[str] = set()
                copied_bytes = 0
                for member in archive:
                    if not member.isfile():
                        raise UnsafeArchiveError(
                            f"the archive contains unsupported member type: {member.name}"
                        )
                    name = Path(member.name).name
                    if (
                        not name
                        or name.startswith(".")
                        or member.name != name
                        or "/" in member.name
                        or "\\" in member.name
                    ):
                        # The unit is asked for a flat list of its own recordings; anything
                        # with a path in it is not something this should be writing.
                        raise UnsafeArchiveError(
                            f"the archive contains an unsafe member path: {member.name}"
                        )
                    if expected_names is not None and name not in expected_names:
                        raise UnsafeArchiveError(
                            f"the archive contains an unrequested member: {name}"
                        )
                    if name in seen:
                        raise UnsafeArchiveError(f"the archive repeats member: {name}")
                    if member.size < 0 or member.size > max_member_bytes:
                        raise UnsafeArchiveError(f"archive member {name} exceeds its byte limit")
                    if expected_sizes is not None and member.size != expected_sizes[name]:
                        raise UnsafeArchiveError(
                            f"archive member {name} does not match its inventoried size"
                        )
                    if copied_bytes + member.size > max_total_bytes:
                        raise UnsafeArchiveError("the archive exceeds its total byte limit")
                    seen.add(name)
                    if on_file_started is not None:
                        on_file_started(name)
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        continue
                    target = staging / name
                    try:
                        handle = target.open("xb")
                    except FileExistsError:
                        # Retrying a partial must never truncate a protected inode.
                        # An interrupted publication can still have a staging link.
                        existing = target.lstat()
                        directory = staging.lstat()
                        if (
                            not stat.S_ISREG(existing.st_mode)
                            or existing.st_nlink != 1
                            or not stat.S_ISDIR(directory.st_mode)
                            or getattr(directory, "st_file_attributes", 0)
                            & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        ):
                            raise UnsafeArchiveError("unsafe staging retry target") from None
                        target.unlink()
                        handle = target.open("xb")
                    with handle:
                        member_bytes = 0
                        while chunk := extracted.read(_READ_SIZE):
                            member_bytes += len(chunk)
                            if member_bytes > member.size:
                                raise UnsafeArchiveError(
                                    f"archive member {name} exceeded its declared size"
                                )
                            handle.write(chunk)
                    if member_bytes != member.size:
                        raise UnsafeArchiveError(
                            f"archive member {name} ended before its declared size"
                        )
                    copied_bytes += member_bytes
                    result.files.append(name)
                    if on_file_done is not None:
                        on_file_done(name)
            # Reaching the end of the iteration is not proof of a complete transfer. A
            # socket that dies exactly on a 512-byte member boundary looks to tarfile like
            # the end of the archive, so the only honest test is whether everything asked
            # for actually arrived.
            missing = (expected_names or set()) - set(result.files)
            result.complete = not missing
            if missing:
                result.error = f"the stream ended with {len(missing)} file(s) still to come"
                result.retryable = True
    except TransferCancelled as exc:
        result.error = str(exc)
    except UnsafeArchiveError as exc:
        result.error = str(exc)
    except (OSError, tarfile.TarError, EOFError) as exc:
        # The expected ending when the car leaves: the socket dies mid-member. Everything
        # already written is still good and is committed by size.
        result.error = f"{type(exc).__name__}: {exc}"
        # Local disk/permission errors and rejected archives are not connection failures.
        result.retryable = (
            (reader is not None and reader.connection_failed)
            or isinstance(exc, EOFError)
            or (isinstance(exc, tarfile.ReadError) and str(exc) == "unexpected end of data")
        )
    finally:
        if reader is not None:
            result.bytes_received = reader.total
        result.seconds = time.monotonic() - started

    return result
