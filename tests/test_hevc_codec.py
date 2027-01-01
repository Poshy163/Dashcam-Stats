"""The archive gates use synthetic clips. No actual dashcam footage belongs in CI."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.media import hevc_codec as codec


def _clip(ffmpeg_path: str, path: Path, *, front: bool) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe is required to inspect real clips")
    encoders = subprocess.check_output([ffmpeg_path, "-v", "error", "-encoders"])
    if not all(x in encoders for x in (b"libx264", b"libx265")):
        pytest.skip("H.264 and HEVC software encoders required")
    args = [
        ffmpeg_path,
        "-v",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x180:rate=30:d=2",
    ]
    if front:
        # The front camera puts audio first, and the video skips some frame slots.
        args += [
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=8000:d=2",
            "-map",
            "1:a",
            "-map",
            "0:v",
            "-c:a",
            "aac",
            "-vf",
            "select='not(eq(mod(n,4),3))'",
        ]
    subprocess.run(
        [
            *args,
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            "-profile:v",
            "baseline",
            "-crf",
            "9",
            "-color_range",
            "pc",
            "-colorspace",
            "smpte170m",
            "-color_trc",
            "iec61966-2-1",
            "-color_primaries",
            "bt470bg",
            "-mpegts_copyts",
            "1",
            "-muxdelay",
            "0",
            "-f",
            "mpegts",
            str(path),
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize(("front", "cpu_retry"), [(True, False), (False, False), (True, True)])
def test_real_cpu_encode_preserves_q30_timeline_and_streams(
    ffmpeg_path: str, tmp_path: Path, front: bool, cpu_retry: bool
) -> None:
    source = tmp_path / "recorded clip.ts"
    target = tmp_path / "candidate.tmp"
    _clip(ffmpeg_path, source, front=front)
    original = source.read_bytes()
    report = (
        codec.transcode(source, target, cpu_retry=True, crf=26.7)
        if cpu_retry
        else codec.transcode(source, target)
    )
    assert source.read_bytes() == original
    assert report.source_bytes == len(original)
    assert report.output_bytes == target.stat().st_size
    assert report.frames == (45 if front else 60)
    assert (report.width, report.height) == (320, 180)
    assert report.savings >= 0.10 and report.ssim >= 0.97
    assert report.verified_digest == hashlib.sha256(target.read_bytes()).hexdigest()
    assert abs(report.duration_s - report.output_duration_s) <= 0.05
    before, after = codec._inspect(source, None), codec._inspect(target, None, encoded=True)
    assert before.video["codec_name"] == "h264" and after.video["codec_name"] == "hevc"
    assert before.video_pts == after.video_pts
    assert before.audio_packets == after.audio_packets
    assert bool(after.audio_packets) == front
    assert after.video["index"] == int(front)
    assert after.video["color_range"] == "pc"
    if front:
        assert len({b - a for a, b in zip(after.video_pts, after.video_pts[1:])}) > 1
    archived = target.rename(tmp_path / "archived.ts")
    with pytest.raises(codec.CodecRejected, match="already_hevc"):
        codec.transcode(archived, target)
    assert not target.exists()


def _probe() -> codec._Probe:
    return codec._Probe(
        {"width": 640, "height": 360, "duration_ts": 7200, "pix_fmt": "yuv420p"},
        {"index": 1, "channels": 1, "duration_ts": 7200},
        0.08,
        [0, 3600],
        [(0, "first"), (3600, "last")],
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"video_pts": [0, 3599]}, "video_timing"),
        ({"video_pts": [0]}, "video_timing"),
        ({"duration_s": 1}, "video_timing"),
        ({"video": {**_probe().video, "width": 800}}, "video_layout"),
        ({"video": {**_probe().video, "color_range": "pc"}}, "video_layout"),
        ({"audio_packets": [(0, "first"), (3600, "corrupt")]}, "audio_mismatch"),
        ({"audio_packets": [(0, "first"), (3550, "last")]}, "audio_mismatch"),
        ({"audio": {**_probe().audio, "channels": 2}}, "audio_mismatch"),
    ],
)
def test_rejects_drift(change: dict, reason: str) -> None:
    probe = _probe()
    with pytest.raises(codec.CodecRejected, match=reason):
        codec._compare(probe, replace(probe, **change))


@pytest.mark.parametrize("name", ["pre_20261229232036_camera_1.ts", "clip.mp4", "clip.ts"])
def test_does_not_encode_open_files_other_containers_or_truncated_packets(
    tmp_path: Path, name: str
) -> None:
    source, target = tmp_path / name, tmp_path / "tmp"
    original = b"x" * (187 if name == "clip.ts" else 188)
    source.write_bytes(original)
    with pytest.raises(codec.CodecRejected):
        codec.transcode(source, target)
    assert source.read_bytes() == original and not target.exists()


def test_rejects_unknown_private_streams(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = {
        "streams": [{"codec_type": "video"}, {"codec_type": "data"}],
        "format": {"format_name": "mpegts"},
    }
    monkeypatch.setattr(codec, "ffprobe_path", lambda: "unused")
    monkeypatch.setattr(codec, "_run", lambda *args, **kwargs: json.dumps(result).encode())
    with pytest.raises(codec.CodecRejected, match="unsupported_streams"):
        codec._inspect(tmp_path / "a.ts", None)


@pytest.mark.parametrize(
    "scenario", ["size_savings", "quality", "existing", "cancelled", "changed"]
)
@pytest.mark.parametrize("cpu_retry", [False, True])
def test_no_publish_or_overwrite_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, cpu_retry: bool
) -> None:
    source, target = tmp_path / "source.ts", tmp_path / "candidate.tmp"
    original = b"video" * 188
    source.write_bytes(original)

    def encode(argv, timeout, cancel, output, *, retry_hold):
        assert retry_hold is (hold if cpu_retry else None)
        assert "libx265" in argv and "-copyts" in argv and "passthrough" in argv
        assert "-hwaccel" not in argv and "-vaapi_device" not in argv
        threads, keyint = (3, 100) if cpu_retry else (2, 25)
        assert argv[argv.index("-preset") + 1] == "fast"
        assert argv[argv.index("-threads:v") + 1] == str(threads)
        assert argv[argv.index("-x265-params") + 1] == (
            f"pools=none:frame-threads={threads}:log-level=error:keyint={keyint}"
        )
        assert argv[argv.index("-crf") + 1] == ("26.7" if cpu_retry else "21")
        output.write(original if scenario == "size_savings" else b"output")
        if scenario == "cancelled":
            raise RuntimeError("cancelled")
        if scenario == "changed":
            source.write_bytes(b"new input")

    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_inspect", lambda *args, **kwargs: _probe())

    def hold():
        return False

    def quality(*args, retry_hold):
        assert retry_hold is (hold if cpu_retry else None)
        return 0.9 if scenario == "quality" else 1.0

    monkeypatch.setattr(codec, "_quality", quality)
    monkeypatch.setattr(codec, "_run", encode)
    kwargs = {"cpu_retry": True, "crf": 26.7, "retry_hold": hold} if cpu_retry else {}
    if scenario == "existing":
        target.write_bytes(b"preexisting")
        with pytest.raises(FileExistsError):
            codec.transcode(source, target, **kwargs)
        assert target.read_bytes() == b"preexisting"
    else:
        error = RuntimeError if scenario in ("cancelled", "changed") else codec.CodecRejected
        with pytest.raises(error, match=scenario):
            codec.transcode(source, target, **kwargs)
        assert not target.exists()
    assert source.read_bytes() == (b"new input" if scenario == "changed" else original)


def test_cpu_retry_cannot_use_intel(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="CPU retry"):
        codec.transcode(
            tmp_path / "source.ts",
            tmp_path / "candidate.tmp",
            cpu_retry=True,
            vaapi_device="/dev/dri/renderD128",
            run_gpu=lambda *_: pytest.fail("CPU retry invoked Intel"),
        )


def test_cancellation_reaps_a_running_child() -> None:
    calls = iter([False, True])
    with pytest.raises(RuntimeError, match="cancelled"):
        codec._run([sys.executable, "-c", "import time; time.sleep(120)"], 3, lambda: next(calls))


def test_partial_decode_is_not_a_quality_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_run", lambda *args, **kwargs: b"n:1 All:0.999999 (60.0)\n")
    with pytest.raises(codec.CodecRejected, match="frame_count"):
        codec._quality(tmp_path / "a", tmp_path / "b", 2, None)


def test_both_verification_sinks_use_the_native_video_clock(tmp_path, monkeypatch):
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    seen = []

    def compare(argv, *args, verification_stage, **kwargs):
        assert argv[argv.index("-enc_time_base:v") + 1] == "1:90000"
        assert argv[argv.index("-fps_mode:v") + 1] == "passthrough"
        assert "-xerror" in argv and argv[-2:] == ["null", "-"]
        seen.append(verification_stage)
        return b"n:1 All:0.999999 (60.0)\n"

    monkeypatch.setattr(codec, "_run", compare)
    source = tmp_path / "clip.ts"
    assert codec._quality(source, tmp_path / "candidate", 1, None) == 0.999999
    assert codec._decode_check(source, None, audio=False) == "ok"
    assert codec._decode_check(source, None, audio=True) == "ok"
    assert seen == ["quality_check_failed", "verification_failed", "verification_failed"]


def test_duplicate_source_timestamps_are_still_rejected(tmp_path, monkeypatch):
    data = {
        "format": {"format_name": "mpegts", "duration": "0.08"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "time_base": "1/90000",
                "start_pts": 0,
                "duration_ts": 7200,
                "pix_fmt": "yuv420p",
                "width": 640,
                "height": 360,
            }
        ],
        "packets": [{"stream_index": 0, "pts": 0}] * 2,
    }
    monkeypatch.setattr(codec, "ffprobe_path", lambda: "unused")
    monkeypatch.setattr(codec, "_run", lambda *a, **kw: json.dumps(data).encode())
    with pytest.raises(codec.CodecRejected, match="invalid_timing"):
        codec._inspect(tmp_path / "source.ts", None)


def test_real_close_but_distinct_pts_survive_both_verification_sinks(ffmpeg_path, tmp_path):
    """Frames 14 and 15 differ by 500 ticks and round to one nominal frame."""
    if not shutil.which("ffprobe") or b"libx264" not in subprocess.check_output(
        [ffmpeg_path, "-v", "error", "-encoders"], timeout=15
    ):
        pytest.skip("ffprobe and libx264 required")
    path = tmp_path / "jitter.ts"
    subprocess.run(
        [
            ffmpeg_path,
            "-v",
            "error",
            "-nostdin",
            "-xerror",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=25:d=2",
            "-vf",
            "settb=expr=1/90000,setpts='PTS-if(eq(N,15),3100,0)'",
            "-fps_mode:v",
            "passthrough",
            "-enc_time_base:v",
            "1:90000",
            "-c:v",
            "libx264",
            "-threads:v",
            "1",
            "-profile:v",
            "baseline",
            "-crf",
            "9",
            "-mpegts_copyts",
            "1",
            "-muxdelay",
            "0",
            "-f",
            "mpegts",
            str(path),
        ],
        check=True,
        timeout=30,
    )
    info = codec._inspect(path, None)
    assert len(info.video_pts) == 50 and info.video_pts[15] - info.video_pts[14] == 500
    assert codec._decode_check(path, None, audio=False) == "ok"
    assert codec._quality(path, path, 50, None) == pytest.approx(1.0)


def test_a_single_bad_frame_fails_even_when_the_mean_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scores = [0.999] * 9 + [0.879999]
    stats = "".join(f"n:{n} All:{value:.6f}\n" for n, value in enumerate(scores, 1))
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_run", lambda *args, **kwargs: stats.encode())
    with pytest.raises(codec.CodecRejected, match="quality"):
        codec._quality(tmp_path / "a", tmp_path / "b", len(scores), None)


def test_only_unchanged_sources_can_reuse_a_scan(tmp_path, monkeypatch):
    path = tmp_path / "clip.ts"
    path.write_bytes(b"s" * 1880)
    seen = []
    cache = codec.SourceInspection()

    def inspect(file, cancel, *, encoded=False):
        seen.append((file, encoded))
        return _probe()

    monkeypatch.setattr(codec, "_inspect", inspect)
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_quality", lambda *a, **kw: 0.99)

    def attempt(source, name):
        return codec.transcode(
            source,
            tmp_path / name,
            vaapi_device="test",
            inspection=cache,
            run_gpu=lambda args, stream: stream.write(b"v" * 940),
        )

    attempt(path, "a")
    attempt(path, "b")
    assert seen == [(path, False), (tmp_path / "a", True), (tmp_path / "b", True)]
    with pytest.raises(RuntimeError, match="cancelled"):
        cache.read(path, path.stat(), lambda: True)
    path.write_bytes(b"s" * 3760)
    attempt(path, "c")
    peer = tmp_path / "peer.ts"
    peer.write_bytes(path.read_bytes())
    attempt(peer, "d")
    assert [p for p, encoded in seen if not encoded] == [path, path, peer]


def test_changed_or_failed_inspection_is_never_reused(tmp_path, monkeypatch):
    path = tmp_path / "clip.ts"
    path.write_bytes(b"a")
    cache = codec.SourceInspection()
    calls = []

    def inspect(file, cancel):
        calls.append(file)
        if len(calls) == 1:
            path.write_bytes(b"bb")
        elif len(calls) == 2:
            raise codec.VerificationFailed("source_probe_failed")
        return _probe()

    monkeypatch.setattr(codec, "_inspect", inspect)
    with pytest.raises(RuntimeError, match="source_or_target_changed"):
        cache.read(path, path.stat(), None)
    with pytest.raises(codec.VerificationFailed):
        cache.read(path, path.stat(), None)
    assert cache.read(path, path.stat(), None) == _probe()
    assert calls == [path] * 3


@pytest.mark.parametrize(
    "stage", ["source_probe_failed", "output_probe_failed", "quality_check_failed"]
)
def test_verification_stage_does_not_expose_child_output(tmp_path, monkeypatch, stage):
    monkeypatch.setattr(codec, "ffprobe_path", lambda: sys.executable)
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: sys.executable)
    with pytest.raises(codec.VerificationFailed) as error:
        if stage == "quality_check_failed":
            codec._quality(tmp_path / "source", tmp_path / "candidate", 1, None)
        else:
            codec._inspect(tmp_path / "private", None, encoded=stage == "output_probe_failed")
    assert error.value.stage == stage
    assert str(error.value) == "verification_failed"
