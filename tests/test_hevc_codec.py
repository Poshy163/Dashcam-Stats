"""The archive gates use synthetic clips. No actual dashcam footage belongs in CI."""

from __future__ import annotations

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


@pytest.mark.parametrize("front", [True, False])
def test_real_cpu_encode_preserves_q30_timeline_and_streams(
    ffmpeg_path: str, tmp_path: Path, front: bool
) -> None:
    source = tmp_path / "recorded clip.ts"
    target = tmp_path / "candidate.tmp"
    _clip(ffmpeg_path, source, front=front)
    original = source.read_bytes()
    report = codec.transcode(source, target)
    assert source.read_bytes() == original
    assert report.source_bytes == len(original)
    assert report.output_bytes == target.stat().st_size
    assert report.frames == (45 if front else 60)
    assert (report.width, report.height) == (320, 180)
    assert report.savings >= 0.10 and report.ssim >= 0.97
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
    monkeypatch.setattr(codec, "_run", lambda *args: json.dumps(result).encode())
    with pytest.raises(codec.CodecRejected, match="unsupported_streams"):
        codec._inspect(tmp_path / "a.ts", None)


@pytest.mark.parametrize(
    "scenario", ["size_savings", "quality", "existing", "cancelled", "changed"]
)
def test_no_publish_or_overwrite_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    source, target = tmp_path / "source.ts", tmp_path / "candidate.tmp"
    original = b"video" * 188
    source.write_bytes(original)

    def encode(argv, timeout, cancel, output):
        assert "libx265" in argv and "-copyts" in argv and "passthrough" in argv
        assert "-hwaccel" not in argv
        output.write(original if scenario == "size_savings" else b"output")
        if scenario == "cancelled":
            raise RuntimeError("cancelled")
        if scenario == "changed":
            source.write_bytes(b"new input")

    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_inspect", lambda *args, **kwargs: _probe())
    monkeypatch.setattr(codec, "_quality", lambda *args: 0.9 if scenario == "quality" else 1.0)
    monkeypatch.setattr(codec, "_run", encode)
    if scenario == "existing":
        target.write_bytes(b"preexisting")
        with pytest.raises(FileExistsError):
            codec.transcode(source, target)
        assert target.read_bytes() == b"preexisting"
    else:
        error = RuntimeError if scenario in ("cancelled", "changed") else codec.CodecRejected
        with pytest.raises(error, match=scenario):
            codec.transcode(source, target)
        assert not target.exists()
    assert source.read_bytes() == (b"new input" if scenario == "changed" else original)


def test_cancellation_reaps_a_running_child() -> None:
    calls = iter([False, True])
    with pytest.raises(RuntimeError, match="cancelled"):
        codec._run([sys.executable, "-c", "import time; time.sleep(120)"], 3, lambda: next(calls))


def test_partial_decode_is_not_a_quality_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "unused")
    monkeypatch.setattr(codec, "_run", lambda *args: b"n:1 All:0.999999 (60.0)\n")
    with pytest.raises(codec.CodecRejected, match="frame_count"):
        codec._quality(tmp_path / "a", tmp_path / "b", 2, None)
