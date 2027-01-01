"""Low-priority HEVC encoding of closed Q30 MPEG-TS recordings.

The caller owns scheduling and publication. A successful result leaves a new, verified
candidate at the requested path. The source is always opened read-only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from app.hardware.ffmpeg import archive_launch_slot, ffmpeg_path, ffprobe_path

Cancel = Callable[[], bool] | None
_MAX_LOG = 16 * 1024 * 1024
_CLOCK = 90_000
_VIDEO = (
    "index",
    "width",
    "height",
    "color_space",
    "color_primaries",
    "color_transfer",
    "sample_aspect_ratio",
)
_AUDIO = ("index", "sample_rate", "channels", "channel_layout", "profile")
_ENTRIES = (
    "packet=stream_index,pts,data_hash:packet_side_data=:program=:format=format_name,duration:"
    "stream=codec_name,codec_type,time_base,start_pts,duration_ts,pix_fmt,color_range,field_order,"
    + ",".join(dict.fromkeys((*_VIDEO, *_AUDIO)))
)


class CodecRejected(Exception):
    """A per-clip, terminal skip. Never replace the source."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CodecReport:
    source_bytes: int
    output_bytes: int
    frames: int
    ssim: float
    savings: float
    duration_s: float
    output_duration_s: float
    width: int
    height: int
    verified_digest: str


@dataclass(slots=True)
class _Probe:
    video: dict[str, Any]
    audio: dict[str, Any]
    duration_s: float
    video_pts: list[int]
    audio_packets: list[tuple[int, str]]


@dataclass(slots=True)
class SourceInspection:
    """One clip's successful input scan, shared by its sequential attempts only."""

    _key: tuple[Path, int, int, int, int, int] | None = None
    _probe: _Probe | None = None

    @staticmethod
    def _identity(path: Path, stat: os.stat_result) -> tuple[Path, int, int, int, int, int]:
        return (
            path.absolute(),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )

    def read(self, path: Path, initial: os.stat_result, cancel: Cancel) -> _Probe:
        _check_cancel(cancel)
        key = self._identity(path, initial)
        if self._key == key and self._probe is not None:
            return self._probe
        self._key = self._probe = None
        probe = _inspect(path, cancel)
        if self._identity(path, path.lstat()) != key:
            raise RuntimeError("source_or_target_changed")
        self._key, self._probe = key, probe
        return probe


# Diagnostic fields are allowlisted on write and read. Never copy command
# lines, free-form stderr, private paths or untrusted media metadata.
_FAILURES = {
    "source_probe_failed": "source_probe",
    "output_probe_failed": "candidate_probe",
    "quality_check_failed": "comparison",
    "verification_failed": "verification",
    "ffmpeg_failed": "encode",
    "ffmpeg_timeout": "encode",
    "publication_failed": "publish",
    "original_retained": "publish",
}
_CATEGORIES = {
    "corrupt_stream": (b"corrupt", b"invalid data found", b"invalid nal"),
    "decode_error": (b"decoding", b"error while decoding", b"decode slice", b"decoder"),
    "filter_error": (b"filtergraph", b"filter network", b"configure output pad"),
    "resource_limit": (b"cannot allocate memory", b"resource temporarily", b"no space left"),
    "read_error": (b"input/output error", b"permission denied", b"no such file"),
}
_KNOWN_REASONS = {
    *_CATEGORIES,
    "timeout",
    "process_exit",
    "diagnostics_emitted",
    "signal",
    "unknown",
}


def _reason(log: BinaryIO, code: int) -> str:
    if code < 0:
        return "signal"
    log.seek(0)
    excerpt = log.read(8192).lower()
    for category, patterns in _CATEGORIES.items():
        if any(text in excerpt for text in patterns):
            return category
    return "process_exit" if code else "diagnostics_emitted"


class MediaFailure(RuntimeError):
    """Keep the original scheduler signal separate from safe stage diagnostics."""

    def __init__(
        self, reason: str, stage: str, category: str, exit_code: int | None, elapsed: float | None
    ) -> None:
        super().__init__(reason)
        self.stage = stage
        self.diagnostic = {
            "stage": _FAILURES.get(stage, "archive"),
            "category": category if category in _KNOWN_REASONS else "unknown",
            "exit_code": exit_code,
            "elapsed_s": round(elapsed, 3) if elapsed is not None else None,
        }


class VerificationFailed(MediaFailure):
    """A hard verification failure, distinct from a successful low SSIM score."""

    def __init__(
        self,
        stage: str,
        category: str = "unknown",
        exit_code: int | None = None,
        elapsed: float | None = None,
    ) -> None:
        super().__init__("verification_failed", stage, category, exit_code, elapsed)


def failure_summary(detail: str | None, evidence: dict) -> dict:
    """Older archives have the reason only. Never infer successful decodes."""
    raw = evidence.get("diagnostic")
    data = raw if isinstance(raw, dict) else {}
    elapsed, code = data.get("elapsed_s"), data.get("exit_code")
    category, stage = data.get("category"), data.get("stage")
    encoder = evidence.get("encoder")
    return {
        "encoder": encoder if encoder in ("hevc_vaapi", "libx265") else None,
        "stage": stage if stage in _FAILURES.values() else _FAILURES.get(detail, "archive"),
        "category": category
        if isinstance(category, str) and category in _KNOWN_REASONS
        else "unknown",
        "exit_code": code if type(code) is int and -(2**31) <= code < 2**32 else None,
        "elapsed_s": elapsed if type(elapsed) in (int, float) and 0 <= elapsed <= 86400 else None,
        **{
            key: data.get(key) if data.get(key) in ("ok", "failed") else "unknown"
            for key in ("source_decode", "candidate_decode")
        },
    }


def _check_cancel(cancel: Cancel) -> None:
    if cancel is not None and cancel():
        raise RuntimeError("cancelled")


def _run(
    argv: list[str],
    timeout: float,
    cancel: Cancel,
    output: BinaryIO | None = None,
    *,
    verification_stage: str | None = None,
    retry_hold: Callable[[], bool] | None = None,
) -> bytes:
    """Keep child IO off pipes while polling cancellation, including in worker threads."""
    _check_cancel(cancel)
    flags = 0
    if os.name == "nt":
        flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS
    elif nice := shutil.which("nice"):
        argv = [nice, "-n", "10", *argv]
    if retry_hold is not None and (setpriv := shutil.which("setpriv")):
        # A stopped FFmpeg cannot notice a lost parent. Arrange for the kernel
        # to kill it even if the supervisor has to forcibly restart our worker.
        argv = [setpriv, "--pdeathsig", "KILL", *argv]
    with tempfile.TemporaryFile() as log, tempfile.TemporaryFile() as data, ExitStack() as startup:
        startup.enter_context(archive_launch_slot(cancel))
        # Include process creation and driver startup in stage wall time.
        started = time.monotonic()
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=output or data,
            stderr=log,
            creationflags=flags,
        ) as process:
            try:
                # Release the shared startup slot after driver initialisation.
                # The process cleanup below also covers a cancelled startup.
                startup.close()
                deadline = time.monotonic() + timeout
                paused_at = None
                while True:
                    _check_cancel(cancel)
                    if max(os.fstat(f.fileno()).st_size for f in (data, log)) > _MAX_LOG:
                        raise CodecRejected("inspection_limit")
                    if process.poll() is not None:
                        break
                    now = time.monotonic()
                    if paused_at is None and now >= deadline:
                        raise MediaFailure(
                            "ffmpeg_timeout",
                            verification_stage or "ffmpeg_failed",
                            "timeout",
                            None,
                            now - started,
                        )
                    if retry_hold is not None and retry_hold():
                        # Only our own software child is suspended. No Intel or startup
                        # lock is held. Keep checking cancellation even while stopped.
                        if paused_at is None:
                            if os.name != "posix":
                                raise RuntimeError("cancelled")
                            process.send_signal(signal.SIGSTOP)
                            paused_at = now
                        elif now - paused_at >= 600:
                            # Release the partial candidate and restore the original
                            # skip rather than keeping a stuck job or recording an error.
                            raise RuntimeError("cancelled")
                    elif paused_at is not None:
                        process.send_signal(signal.SIGCONT)
                        deadline += now - paused_at
                        paused_at = None
                    try:
                        process.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        if process.returncode or os.fstat(log.fileno()).st_size:
            # Do not log arbitrary file paths, embedded metadata or ffmpeg diagnostics.
            code = process.returncode
            category = _reason(log, code)
            elapsed = time.monotonic() - started
            if verification_stage is not None:
                raise VerificationFailed(verification_stage, category, code, elapsed)
            if output is not None:
                raise MediaFailure("ffmpeg_failed", "ffmpeg_failed", category, code, elapsed)
            raise RuntimeError("verification_failed")
        data.seek(0)
        return data.read(_MAX_LOG)


def _inspect(path: Path, cancel: Cancel, *, encoded: bool = False) -> _Probe:
    # ffprobe packet hashes let us compare every AAC access unit without opening the
    # audio in Python. The compressed video hashes necessarily change.
    raw = _run(
        [
            ffprobe_path(),
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "mpegts",
            "-show_packets",
            "-show_data_hash",
            "sha256",
            "-show_entries",
            _ENTRIES,
            "-of",
            "json=compact=1",
            str(path.absolute()),
        ],
        120,
        cancel,
        verification_stage="output_probe_failed" if encoded else "source_probe_failed",
    )
    try:
        info = json.loads(raw)
        streams = info["streams"]
        if len(streams) not in (1, 2) or info["format"]["format_name"] != "mpegts":
            raise CodecRejected("unsupported_streams")
        video = [s for s in streams if s["codec_type"] == "video"]
        audio = [s for s in streams if s["codec_type"] == "audio"]
        if len(video) != 1 or len(audio) != len(streams) - 1:
            raise CodecRejected("unsupported_streams")
        v, a = video[0], audio[0] if audio else {}
        if v["codec_name"] == "hevc" and not encoded:
            raise CodecRejected("already_hevc")
        if (
            v["codec_name"] != ("hevc" if encoded else "h264")
            or (a and a["codec_name"] != "aac")
            or v["pix_fmt"] not in ("yuv420p", "yuvj420p")
            or v.get("field_order", "unknown") not in ("progressive", "unknown")
            or any(s["time_base"] != "1/90000" for s in streams)
            or not (0 < v["width"] <= 4096 and 0 < v["height"] <= 2160)
        ):
            raise CodecRejected("unsupported_streams")
        duration = float(info["format"]["duration"])
        if not 0 < duration <= 300:
            raise CodecRejected("invalid_duration")
        video_pts: list[int] = []
        audio_packets: list[tuple[int, str]] = []
        for packet in info["packets"]:
            pts = int(packet["pts"])
            if packet["stream_index"] == v["index"]:
                video_pts.append(pts)
            elif a and packet["stream_index"] == a["index"]:
                audio_packets.append((pts, packet["data_hash"]))
            else:
                raise CodecRejected("unsupported_streams")
        # B-frames can change decode order. Presentation times, including all gaps
        # from the variable-rate Q30 front sensor, must still match tick for tick.
        video_pts.sort()
        if (
            not video_pts
            or len(set(video_pts)) != len(video_pts)
            or v["start_pts"] != video_pts[0]
            or v["duration_ts"] <= 0
        ):
            raise CodecRejected("invalid_timing")
        if a and (
            not audio_packets
            or a["start_pts"] != audio_packets[0][0]
            or a["duration_ts"] <= 0
            or abs(audio_packets[-1][0] - video_pts[-1]) > _CLOCK
        ):
            raise CodecRejected("invalid_audio")
        return _Probe(v, a, duration, video_pts, audio_packets)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise CodecRejected("invalid_output" if encoded else "invalid_source") from exc


def _full_range(video: dict[str, Any]) -> bool:
    return video.get("color_range") == "pc" or video["pix_fmt"] == "yuvj420p"


def _compare(source: _Probe, candidate: _Probe) -> None:
    left, right = source.video, candidate.video
    if any(left.get(k) != right.get(k) for k in _VIDEO) or _full_range(left) != _full_range(right):
        raise CodecRejected("video_layout")
    if (
        source.video_pts != candidate.video_pts
        or abs(source.duration_s - candidate.duration_s) > 0.05
        or abs(left["duration_ts"] - right["duration_ts"]) > _CLOCK // 20
    ):
        raise CodecRejected("video_timing")
    if source.audio_packets != candidate.audio_packets or any(
        source.audio.get(k) != candidate.audio.get(k) for k in (*_AUDIO, "duration_ts")
    ):
        raise CodecRejected("audio_mismatch")


def _quality(
    source: Path,
    target: Path,
    frames: int,
    cancel: Cancel,
    *,
    retry_hold: Callable[[], bool] | None = None,
) -> float:
    # Full CPU decode. Keep timestamps in the same clock rather than independently
    # normalising video and audio starts. Missing or duplicated frames fail closed.
    inputs = []
    for path in (source, target):
        inputs.extend(
            [
                "-threads",
                "2",
                "-protocol_whitelist",
                "file",
                "-f",
                "mpegts",
                "-i",
                str(path.absolute()),
            ]
        )
    stats = _run(
        [
            ffmpeg_path(),
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-copyts",
            *inputs,
            "-filter_complex_threads",
            "2",
            "-filter_complex",
            "[0:v][1:v]ssim=stats_file=-:shortest=1[ss]",
            "-map",
            "[ss]",
            "-map",
            "1:a?",
            "-fps_mode:v",
            "passthrough",
            # The null sink otherwise rounds Q30 timestamps to a nominal
            # frame period and reports distinct frames as duplicate DTS.
            "-enc_time_base:v",
            "1:90000",
            "-threads",
            "1",
            "-f",
            "null",
            "-",
        ],
        600,
        cancel,
        verification_stage="quality_check_failed",
        retry_hold=retry_hold,
    )
    scores = [float(s) for s in re.findall(rb"\bAll:([0-9]+\.[0-9]+)\b", stats)]
    if len(scores) != frames or any(not 0 <= score <= 1 for score in scores):
        raise CodecRejected("frame_count")
    if min(scores) < 0.88:
        raise CodecRejected("quality")
    return math.fsum(scores) / frames


def _decode_check(path: Path, cancel: Cancel, *, audio: bool) -> str:
    """Isolate a failed comparison input without retrying or altering a clip."""
    try:
        _run(
            [
                ffmpeg_path(),
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file",
                "-f",
                "mpegts",
                "-i",
                str(path.absolute()),
                "-map",
                "0:v:0",
                *(["-map", "0:a?"] if audio else []),
                "-fps_mode:v",
                "passthrough",
                "-enc_time_base:v",
                "1:90000",
                "-threads",
                "1",
                "-f",
                "null",
                "-",
            ],
            30,
            cancel,
            verification_stage="verification_failed",
        )
    except VerificationFailed as exc:
        if exc.diagnostic["category"] in {"resource_limit", "signal", "read_error"}:
            return "unknown"
        return "failed"
    except (OSError, RuntimeError, CodecRejected):
        return "unknown"
    return "ok"


def _verify_quality(
    source: Path,
    target: Path,
    frames: int,
    initial: os.stat_result,
    written: os.stat_result,
    cancel: Cancel,
    *,
    retry_hold: Cancel = None,
    diagnose_candidate: bool = True,
) -> float:
    """Check the original before re-encoding a failed pair. Always reject a failure."""
    try:
        return _quality(source, target, frames, cancel, retry_hold=retry_hold)
    except VerificationFailed as exc:
        if exc.diagnostic["category"] in ("resource_limit", "signal", "read_error"):
            raise

        def stop_checks() -> bool:
            return bool((cancel and cancel()) or (retry_hold and retry_hold()))

        for key, path, expected in (
            ("source_decode", source, initial),
            ("candidate_decode", target, written),
        ):
            if stop_checks() or (key == "candidate_decode" and not diagnose_candidate):
                break
            try:
                current = path.lstat()
            except OSError:
                continue
            if (
                os.path.samestat(expected, current)
                and expected.st_size == current.st_size
                and expected.st_mtime_ns == current.st_mtime_ns
            ):
                exc.diagnostic[key] = _decode_check(
                    path, stop_checks, audio=key == "candidate_decode"
                )
        raise


def _output_limit(source_bytes: int, min_savings: float) -> int:
    """Stop encoding at the first byte that cannot pass the savings check."""
    limit = min(source_bytes, math.floor(source_bytes * (1 - min_savings)) + 1)
    # Multiplication can round either side of a whole byte. Correct the
    # boundary using the exact same division as the final savings check.
    while limit > 1 and (source_bytes - limit + 1) / source_bytes < min_savings:
        limit -= 1
    while limit < source_bytes and (source_bytes - limit) / source_bytes >= min_savings:
        limit += 1
    return limit


def transcode(
    source: Path,
    target: Path,
    *,
    crf: float = 21,
    min_savings: float = 0.10,
    min_ssim: float = 0.97,
    cancel: Cancel = None,
    vaapi_device: str | None = None,
    qp: int = 28,
    high_effort: bool = False,
    low_power: bool = False,
    cpu_retry: bool = False,
    retry_hold: Callable[[], bool] | None = None,
    run_gpu: Callable[[list[str], BinaryIO], None] | None = None,
    inspection: SourceInspection | None = None,
) -> CodecReport:
    """Write a new HEVC candidate. The caller owns GPU arbitration and child reaping.

    Only the encode runs under the GPU gate. Both paths decode the camera's H.264
    Baseline stream on the CPU and share the same independent verification.
    """
    if not (0 <= min_savings <= 1 and 0 <= min_ssim <= 1 and 0 <= crf <= 51):
        raise ValueError("Invalid archive quality policy")
    if cpu_retry and (vaapi_device is not None or run_gpu is not None or low_power or high_effort):
        raise ValueError("CPU retry cannot use VAAPI")
    if retry_hold is not None and (vaapi_device is not None or run_gpu is not None):
        raise ValueError("Only software encoders can be thermally paused")
    if vaapi_device is not None:
        if not vaapi_device or run_gpu is None:
            raise ValueError("VAAPI requires a device and a gated runner")
        if not 1 <= qp <= 51:
            raise ValueError("Invalid VAAPI quantizer")
    if (
        source.is_symlink()
        or source.name.lower().startswith("pre_")
        or source.suffix.lower() != ".ts"
    ):
        raise CodecRejected("unsupported_source")
    initial = source.stat()
    if not initial.st_size or initial.st_size % 188:
        raise CodecRejected("invalid_source")
    before = (inspection or SourceInspection()).read(source, initial, cancel)
    if vaapi_device is not None:
        # The Q30 can mark full range via either the pixel format or the VUI.
        # Preserve sample values when converting planar 4:2:0 to NV12 for upload.
        levels = "pc" if _full_range(before.video) else "tv"
        encoder = [
            "-vf",
            f"scale=in_range={levels}:out_range={levels},format=nv12,hwupload",
            "-color_range:v",
            levels,
            "-c:v",
            "hevc_vaapi",
            "-rc_mode",
            "CQP",
            "-qp",
            str(qp),
        ]
        if low_power:
            encoder.extend(["-low_power", "1"])
        if high_effort:
            encoder.extend(["-compression_level", "1", "-bf", "3", "-b_depth", "2"])
        encoder.extend(["-g", "25"])
    else:
        # Only the independent retry queue trades longer seek intervals for
        # improved compression. Keep the ordinary CPU fallback unchanged.
        threads, keyint = (3, 100) if cpu_retry else (2, 25)
        encoder = [
            "-c:v",
            "libx265",
            "-preset",
            "fast",
            "-crf",
            str(crf),
            "-threads:v",
            str(threads),
            "-x265-params",
            # Dedicated frame threads avoid x265's per-NUMA worker pools. The latter
            # try to set affinity inside restricted Docker guests even with -threads.
            f"pools=none:frame-threads={threads}:log-level=error:keyint={keyint}",
        ]
    args = [
        ffmpeg_path(),
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-copyts",
        *(["-vaapi_device", vaapi_device] if vaapi_device is not None else []),
        "-threads",
        "2",
        "-protocol_whitelist",
        "file",
        "-f",
        "mpegts",
        "-i",
        str(source.absolute()),
        "-map",
        "0",
        "-c:a",
        "copy",
        *encoder,
        "-fps_mode:v",
        "passthrough",
        "-enc_time_base:v",
        "1:90000",
        "-avoid_negative_ts",
        "disabled",
        "-mpegts_copyts",
        "1",
        "-muxdelay",
        "0",
        "-fs",
        str(_output_limit(initial.st_size, min_savings)),
        "-f",
        "mpegts",
        "pipe:1",
    ]
    # Create exclusively and stream to this descriptor so ffmpeg can never overwrite
    # an existing path, including the source or a symlink to it.
    with target.open("x+b") as stream:
        created = os.fstat(stream.fileno())
        try:
            if vaapi_device is not None and run_gpu is not None:
                _check_cancel(cancel)
                run_gpu(args, stream)
                _check_cancel(cancel)
            else:
                _run(args, 1800, cancel, stream, retry_hold=retry_hold)
            stream.flush()
            size = os.fstat(stream.fileno()).st_size
            savings = (initial.st_size - size) / initial.st_size
            # FFmpeg's -fs can overshoot. Only sync candidates worth verifying.
            if not size or size >= initial.st_size or savings < min_savings:
                raise CodecRejected("size_savings")
            os.fsync(stream.fileno())
            written = os.fstat(stream.fileno())
            if written.st_size != size:
                raise RuntimeError("source_or_target_changed")
            after = _inspect(target, cancel, encoded=True)
            _compare(before, after)
            ssim = _verify_quality(
                source,
                target,
                len(before.video_pts),
                initial,
                written,
                cancel,
                retry_hold=retry_hold,
                diagnose_candidate=not low_power,
            )
            if ssim < min_ssim:
                raise CodecRejected("quality")
            # Every encoder binds its result to the original descriptor before
            # the caller reopens the path for metadata checks and publication.
            stream.seek(0)
            verified_digest = hashlib.file_digest(stream, "sha256").hexdigest()
            final = source.stat()
            current = os.fstat(stream.fileno())
            if (
                not os.path.samestat(initial, final)
                or initial.st_size != final.st_size
                or initial.st_mtime_ns != final.st_mtime_ns
                or not os.path.samestat(current, target.lstat())
                or current.st_size != written.st_size
                or current.st_mtime_ns != written.st_mtime_ns
                or current.st_ctime_ns != written.st_ctime_ns
            ):
                raise RuntimeError("source_or_target_changed")
            _check_cancel(cancel)
            return CodecReport(
                initial.st_size,
                size,
                len(before.video_pts),
                ssim,
                savings,
                before.duration_s,
                after.duration_s,
                before.video["width"],
                before.video["height"],
                verified_digest=verified_digest,
            )
        except BaseException:
            stream.close()
            try:
                if os.path.samestat(created, target.lstat()):
                    target.unlink()
            except FileNotFoundError:
                pass
            raise
