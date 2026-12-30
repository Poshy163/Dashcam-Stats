"""Making dashcam footage playable in a browser.

The camera records MPEG-TS, and no browser can play it. Chrome, Firefox and Safari ship
demuxers for MP4, WebM and Ogg only -- there is no MPEG-TS support in any of them, so a
``<video src="...ts">`` element simply fails, however healthy the stream is.

Camera originals use H.264. Space-saving archives can use HEVC in the same container.
Both can be copied losslessly to MP4 for playback and exports. Clients without HEVC
support can request a separate H.264 compatibility copy.

The result is cached rather than streamed on the fly, because a live remux cannot answer
HTTP range requests -- and without ranges the player cannot seek, which would break
clicking a detection to jump to its moment. Writing the MP4 once and serving that file
gives seeking for free.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from app.config import get_config
from app.core.logging import get_logger
from app.hardware.ffmpeg import (
    DEFAULT_DECODE_TIMEOUT,
    FFmpegError,
    _run_process,
    encode_playback,
    ffmpeg_path,
    probe,
)

log = get_logger(__name__)

#: Containers a browser can play directly. Anything else needs remuxing.
BROWSER_NATIVE_SUFFIXES = frozenset({".mp4", ".m4v", ".webm", ".ogg", ".ogv", ".mov"})

#: Per-recording locks so two viewers opening the same clip remux it once, not twice.
_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()
# Each compatibility copy decodes a complete clip. Bound concurrent CPU fallbacks too.
_transcode_lock = asyncio.Lock()


@dataclass(slots=True)
class Playable:
    path: Path
    media_type: str
    #: True when the file was remuxed rather than served from the footage directory.
    from_cache: bool
    encoder: str | None = None


def cache_dir() -> Path:
    path = get_config().cache_dir / "stream"
    path.mkdir(parents=True, exist_ok=True)
    return path


def export_dir() -> Path:
    """Where trimmed download clips are kept, beside the remuxed streams."""
    path = get_config().cache_dir / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _touch(path: Path) -> None:
    """Mark a cached file as recently used, so the LRU sweep treats it as hot.

    The stream cache has always done this on a hit; the export cache did not, and now that
    the two share one eviction pass it matters -- an export kept the mtime of the moment it
    was created, so the ones people actually download sorted oldest and were evicted first.
    """
    with contextlib.suppress(OSError):
        os.utime(path)


def _cache_dirs() -> tuple[Path, ...]:
    """Every directory the playback cache budget covers.

    ``exports`` used to be outside it entirely: ``cache_usage``, ``prune_cache`` and
    ``clear_cache`` all looked only at ``stream``, so one file per (recording, start, end)
    accumulated there for the life of the deployment with nothing anywhere deleting them,
    and ``general.stream_cache_gb`` silently applied to half the cache. Both are the same
    kind of thing -- a disposable copy of footage that is still on the share -- so they
    share one budget and one LRU sweep.
    """
    return (cache_dir(), export_dir())


def is_browser_native(path: Path) -> bool:
    return path.suffix.lower() in BROWSER_NATIVE_SUFFIXES


async def _lock_for(recording_id: int) -> asyncio.Lock:
    async with _locks_guard:
        return _locks.setdefault(recording_id, asyncio.Lock())


async def _cache_stem(source: Path, recording_id: int) -> str:
    """A conversion can keep the recording ID, source path and original timestamp."""
    stat = await asyncio.to_thread(source.stat)
    return f"{recording_id:08d}-{stat.st_ino:x}-{stat.st_size:x}-{stat.st_mtime_ns:x}"


async def _remux(source: Path, target: Path, video_codec: str | None) -> bool:
    """Keep the encoded frames and let the MP4 muxer write AVC or HEVC NALs."""
    if not video_codec:
        # A clip may be opened before the metadata stage runs.
        video_codec = (await probe(source)).video_codec
    hevc = (video_codec or "").lower() in {"hevc", "h265", "h.265", "hvc1", "hev1"}
    partial = target.with_suffix(".part.mp4")
    cmd = [
        ffmpeg_path(),
        "-hide_banner",
        "-v",
        "error",
        "-nostdin",
        "-y",
        # The camera's original H.264 timestamps can wrap. HEVC encoders can
        # produce B-frames, so retain the distinction between DTS and PTS.
        "-fflags",
        "+genpts" if hevc else "+genpts+igndts",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c",
        "copy",
        # An HEVC stream copied from MPEG-TS otherwise defaults to hev1.
        *(["-tag:v", "hvc1"] if hevc else []),
        "-movflags",
        "+faststart",
        str(partial),
    ]
    try:
        code, _, stderr = await _run_process(cmd, DEFAULT_DECODE_TIMEOUT)
        if code or not partial.is_file() or not partial.stat().st_size:
            log.warning(
                "remux failed", file=source.name, error=stderr.decode("utf-8", "replace")[-500:]
            )
            return False
        partial.replace(target)
        return True
    finally:
        partial.unlink(missing_ok=True)


async def ensure_playable(
    source: Path, recording_id: int, *, video_codec: str | None = None
) -> Playable:
    """Return something the browser can actually play.

    Native containers are served straight from the footage directory. Anything else is
    remuxed into the cache once and reused; the footage directory is never written to.
    """
    if is_browser_native(source):
        return Playable(path=source, media_type="video/mp4", from_cache=False)

    stem = await _cache_stem(source, recording_id)
    target = cache_dir() / f"{stem}.mp4"
    if target.is_file() and target.stat().st_size > 0:
        # Touch so the eviction sweep treats recently watched clips as hot.
        with contextlib.suppress(OSError):
            os.utime(target)
        return Playable(path=target, media_type="video/mp4", from_cache=True)

    lock = await _lock_for(recording_id)
    async with lock:
        # Another request may have finished while this one waited.
        if target.is_file() and target.stat().st_size > 0:
            return Playable(path=target, media_type="video/mp4", from_cache=True)

        try:
            ok = await _remux(source, target, video_codec)
        except FFmpegError as exc:
            log.warning("remux unavailable", file=source.name, error=str(exc))
            ok = False

        if not ok:
            # Serving the original is honest: the browser will refuse it, but the API
            # still behaves and the failure is visible in the logs rather than a 500.
            return Playable(path=source, media_type="video/mp2t", from_cache=False)

    await asyncio.to_thread(prune_cache, keep=target)
    return Playable(path=target, media_type="video/mp4", from_cache=True)


async def compatible_playback(source: Path, recording_id: int) -> Playable:
    """Cache a browser-compatible copy separately from full-quality stream copies."""
    stem = await _cache_stem(source, recording_id)
    directory = cache_dir()

    def cached() -> Playable | None:
        for encoder in ("h264_vaapi", "libx264"):
            path = directory / f"{stem}-{encoder}.mp4"
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_size:
                    _touch(path)
                    return Playable(path, "video/mp4", True, encoder)
        return None

    hit = cached()
    if hit is not None:
        return hit
    async with _transcode_lock:
        hit = cached()
        if hit is not None:
            return hit
        # A timed-out filesystem child can outlive its request. A fresh partial name
        # keeps its file descriptor separate from the next encode attempt.
        handle, name = tempfile.mkstemp(prefix=f"{stem}-", suffix=".part.mp4", dir=directory)
        os.close(handle)
        partial = Path(name)
        try:
            encoder = await encode_playback(source, partial)
            target = directory / f"{stem}-{encoder}.mp4"
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
        await asyncio.to_thread(prune_cache, keep=target)
        return Playable(target, "video/mp4", True, encoder)


async def ensure_export_clip(
    source: Path,
    recording_id: int,
    *,
    start_s: float = 0.0,
    end_s: float | None = None,
    video_codec: str | None = None,
) -> Path:
    """Create a cached, lossless MP4 excerpt suitable for downloading."""
    playable = await ensure_playable(source, recording_id, video_codec=video_codec)
    stem = playable.path.stem if playable.from_cache else await _cache_stem(source, recording_id)
    exports = export_dir()
    end_key = "end" if end_s is None else f"{end_s:.2f}"
    target = exports / f"{stem}-{start_s:.2f}-{end_key}.mp4"
    if target.is_file() and target.stat().st_size > 0:
        _touch(target)
        return target
    lock = await _lock_for(-recording_id)
    async with lock:
        if target.is_file() and target.stat().st_size > 0:
            _touch(target)
            return target
        partial = target.with_suffix(".part.mp4")
        cmd = [
            ffmpeg_path(),
            "-hide_banner",
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            str(start_s),
            "-i",
            str(playable.path),
        ]
        if end_s is not None:
            cmd.extend(["-t", str(max(0.01, end_s - start_s))])
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(partial),
            ]
        )
        try:
            code, _, stderr = await _run_process(cmd, DEFAULT_DECODE_TIMEOUT)
            if code or not partial.is_file() or not partial.stat().st_size:
                raise FFmpegError(stderr.decode("utf-8", "replace")[-1000:])
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
    # Swept here as well as after a remux: an export is the same kind of disposable copy
    # and shares the same budget, and this is the only moment one is created.
    await asyncio.to_thread(prune_cache, keep=target)
    return target


def cache_usage() -> tuple[int, int]:
    """``(bytes, files)`` currently held in the playback cache."""
    total = count = 0
    for directory in _cache_dirs():
        with contextlib.suppress(OSError):
            for entry in os.scandir(directory):
                if entry.is_file():
                    total += entry.stat().st_size
                    count += 1
    return total, count


def prune_cache(limit_bytes: int | None = None, *, keep: Path | None = None) -> int:
    """Evict least-recently-used clips until the cache fits.

    Remuxed copies are disposable -- the footage they came from is untouched -- so this
    only ever deletes inside ``/data/cache``. It never looks at the footage directory.

    ``keep`` is the clip the caller is about to hand to a client, and it is exempt. Both
    callers sweep the moment they finish writing one, and a single remux of a long
    recording can be larger than the whole configured budget on its own -- at which point
    the loop below cannot reach the limit no matter what it deletes, and the newest file
    is deleted along with everything else. The request that paid for that remux would then
    serve a file that no longer exists. Skipping one entry cannot break the budget any
    further: the cache was already over it before this file was written, and the next
    sweep, once nobody is holding it, collects it like any other.
    """
    if limit_bytes is None:
        from app.core.settings_service import get_settings_service

        try:
            gb = float(get_settings_service().get_nowait("general.stream_cache_gb"))
        except Exception:
            gb = 5.0
        limit_bytes = int(gb * 1024**3)

    protected = None if keep is None else os.path.normcase(os.path.abspath(keep))
    entries: list[tuple[float, str, int]] = []
    total = 0
    for directory in _cache_dirs():
        try:
            with os.scandir(directory) as files:
                for entry in files:
                    if entry.name.endswith(".part.mp4") or not entry.is_file():
                        continue
                    # Another sweep can remove an entry between enumeration and stat.
                    with contextlib.suppress(FileNotFoundError):
                        stat = entry.stat()
                        total += stat.st_size
                        if os.path.normcase(os.path.abspath(entry.path)) != protected:
                            entries.append((stat.st_mtime, entry.path, stat.st_size))
        except OSError:
            continue
    if total <= limit_bytes:
        return 0

    removed = 0
    for _, path, size in sorted(entries):
        if total <= limit_bytes:
            break
        try:
            os.unlink(path)
        except FileNotFoundError:
            total -= size
            continue
        except OSError:
            continue
        total -= size
        removed += 1

    if removed:
        log.info("pruned playback cache", removed=removed, remaining_bytes=total)
    return removed


def clear_cache() -> None:
    for directory in _cache_dirs():
        with contextlib.suppress(OSError):
            shutil.rmtree(directory)
