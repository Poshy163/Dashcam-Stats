"""Exercise the archive's GPU boundary without requiring a GPU in CI."""

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

import pytest

from app.media import hevc_codec as codec

DEVICE = "/dev/dri/renderD129"
ORIGINAL = b"s" * (188 * 10)


def _probe(**video):
    return codec._Probe(
        dict(index=1, width=1920, height=1080, duration_ts=14400, **video),
        {"index": 0, "duration_ts": 14400},
        0.16,
        [90000, 93600, 100800],
        [(90000, "a"), (97200, "b")],
    )


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "clip.ts"
    source.write_bytes(ORIGINAL)
    monkeypatch.setattr(codec, "ffmpeg_path", lambda: "ffmpeg")
    monkeypatch.setattr(codec, "_run", lambda *a: pytest.fail("ungated FFmpeg launch"))
    return source, tmp_path / "candidate.partial"


@pytest.mark.parametrize("low_power", [False, True])
@pytest.mark.parametrize("high_effort", [False, True])
@pytest.mark.parametrize(
    ("video", "levels"),
    [
        ({"pix_fmt": "yuvj420p"}, "pc"),
        ({"pix_fmt": "yuv420p", "color_range": "pc"}, "pc"),
        ({"pix_fmt": "yuv420p", "color_range": "tv"}, "tv"),
    ],
)
def test_gpu_preserves_range_stream_order_and_timing(
    files, monkeypatch, video, levels, high_effort, low_power
):
    source, target = files
    calls = []

    def inspect(path, cancel, *, encoded=False):
        calls.append("candidate" if encoded else "source")
        assert path == (target if encoded else source)
        return _probe(**video)

    def encode(args: list[str], stream: BinaryIO):
        calls.append("encode")
        assert args.index("-vaapi_device") < args.index("-i")
        assert "-copyts" in args and "-hwaccel" not in args and "-crf" not in args
        assert args[-1] == "pipe:1"
        if low_power:
            assert args[args.index("-low_power") + 1] == "1"
        else:
            assert "-low_power" not in args
        retry = ["-compression_level", "1", "-bf", "3", "-b_depth", "2"]
        if high_effort:
            gop = args.index("-g")
            assert args[gop - len(retry) : gop] == retry
        else:
            assert not set(retry[::2]).intersection(args)
        for name, value in {
            "-vaapi_device": DEVICE,
            "-vf": f"scale=in_range={levels}:out_range={levels},format=nv12,hwupload",
            "-color_range:v": levels,
            "-c:v": "hevc_vaapi",
            "-rc_mode": "CQP",
            "-qp": "26",
            "-g": "25",
            "-map": "0",
            "-c:a": "copy",
            "-fps_mode:v": "passthrough",
            "-enc_time_base:v": "1:90000",
            "-mpegts_copyts": "1",
            "-fs": str(len(ORIGINAL)),
        }.items():
            assert args[args.index(name) + 1] == value
        stream.write(b"h" * 940)

    def verify(left, right, frames, cancel, *, retry_hold):
        assert retry_hold is None
        assert (left, right, frames) == (source, target, 3)
        calls.append("verify")
        return 0.98

    monkeypatch.setattr(codec, "_inspect", inspect)
    monkeypatch.setattr(codec, "_quality", verify)
    report = codec.transcode(
        source,
        target,
        vaapi_device=DEVICE,
        qp=26,
        run_gpu=encode,
        high_effort=high_effort,
        low_power=low_power,
    )
    assert calls == ["source", "encode", "candidate", "verify"]
    assert report.ssim == 0.98 and report.savings == 0.5
    assert report.verified_digest == (hashlib.sha256(b"h" * 940).hexdigest() if low_power else None)
    assert source.read_bytes() == ORIGINAL
    assert target.read_bytes() == b"h" * 940


def test_device_cannot_bypass_gpu_gate(files):
    with pytest.raises(ValueError, match="gated runner"):
        codec.transcode(*files, vaapi_device=DEVICE)
    assert not files[1].exists()


def test_low_power_verification_rejects_changes_under_the_open_descriptor(files, monkeypatch):
    source, target = files
    before = _probe(pix_fmt="yuv420p")
    monkeypatch.setattr(codec, "_inspect", lambda *args, **kwargs: before)

    def changed(*args, **kwargs):
        with target.open("ab") as other:
            other.write(b"changed")
        return 0.99

    monkeypatch.setattr(codec, "_quality", changed)
    with pytest.raises(RuntimeError, match="source_or_target_changed"):
        codec.transcode(
            *files,
            vaapi_device=DEVICE,
            low_power=True,
            run_gpu=lambda args, stream: stream.write(b"h" * 940),
        )
    assert source.read_bytes() == ORIGINAL and not target.exists()


@pytest.mark.parametrize(
    "reason", ["size_savings", "quality", "video_timing", "audio_mismatch", "cancelled", "driver"]
)
def test_failed_gpu_candidate_is_removed(files, monkeypatch, reason):
    source, target = files
    before = _probe(pix_fmt="yuv420p")
    after = before
    if reason == "video_timing":
        after = replace(before, video_pts=[90000, 93600, 100801])
    if reason == "audio_mismatch":
        after = replace(before, audio_packets=[(90000, "a"), (97200, "changed")])
    monkeypatch.setattr(codec, "_inspect", lambda *a, encoded=False: after if encoded else before)
    monkeypatch.setattr(codec, "_quality", lambda *a, **kw: 0.96 if reason == "quality" else 0.99)
    cancelled = False

    def encode(args, stream):
        nonlocal cancelled
        assert args[args.index("-qp") + 1] == "28"
        stream.write(ORIGINAL if reason == "size_savings" else b"h" * 940)
        if reason == "driver":
            raise RuntimeError(reason)
        cancelled = reason == "cancelled"

    error = RuntimeError if reason in ("driver", "cancelled") else codec.CodecRejected
    with pytest.raises(error, match=reason):
        codec.transcode(*files, vaapi_device=DEVICE, run_gpu=encode, cancel=lambda: cancelled)
    assert source.read_bytes() == ORIGINAL
    assert not target.exists()
