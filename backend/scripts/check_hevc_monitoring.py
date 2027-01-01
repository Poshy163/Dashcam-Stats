"""Try real archive checks on a one-second generated clip and a damaged copy.

Run in a separate process with python backend/scripts/check_hevc_monitoring.py.
No arguments, camera, database, shared media directory or GPU are used.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path


def trial(root: Path) -> None:
    os.environ.pop("DASHCAM_DATABASE_URL", None)
    os.environ.update(DASHCAM_ROLE="all", DASHCAM_DATA_DIR=str(root), DASHCAM_FOOTAGE_DIR=str(root))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.config import get_config
    from app.hardware.ffmpeg import ffmpeg_path
    from app.media import hevc_codec as codec

    config = get_config()
    if (
        config.role != "all"
        or config.data_dir != root
        or config.footage_dir != root
        or config.database_url
    ):
        raise RuntimeError("Refusing to run without isolated configuration")

    source, good, broken = root / "test.ts", root / "control.ts", root / "damaged.ts"
    deadline = time.monotonic() + 45

    def expired() -> bool:
        return time.monotonic() >= deadline

    with source.open("xb") as stream:
        codec._run(
            [
                ffmpeg_path(),
                "-nostdin",
                "-v",
                "error",
                "-filter_threads",
                "1",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x180:rate=25:d=1",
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
                "-fs",
                "1048576",
                "-f",
                "mpegts",
                "pipe:1",
            ],
            15,
            expired,
            stream,
        )
    original = source.read_bytes()
    control = codec.transcode(source, good, cancel=expired)
    if control.frames != 25 or control.ssim < 0.97:
        raise RuntimeError("Unexpected control video")
    print(f"PASS control {control.frames} frames, SSIM {control.ssim:.4f}")

    # Corrupt only the disposable copy. This goes directly to the same
    # comparison used after the archive worker's successful packet probes.
    broken.write_bytes(bytes(good.stat().st_size))
    try:
        codec._verify_quality(source, broken, control.frames, source.stat(), broken.stat(), expired)
    except codec.VerificationFailed as exc:
        report = codec.failure_summary(exc.stage, {"diagnostic": exc.diagnostic})
        if (
            report["stage"] != "comparison"
            or report["source_decode"] != "ok"
            or report["candidate_decode"] != "failed"
            or report["exit_code"] is None
            or report["elapsed_s"] is None
        ):
            raise RuntimeError("Could not isolate the damaged input") from exc
        print(
            f"PASS comparison rejected, {report['category']}, exit {report['exit_code']}, "
            f"{report['elapsed_s']:.3f}s, source ok, candidate failed"
        )
    else:
        raise RuntimeError("A damaged comparison was accepted")
    if source.read_bytes() != original:
        raise RuntimeError("The generated source changed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(
        prefix="hevc-monitor-", dir="/tmp" if os.name == "posix" else None
    ) as scratch:
        tempfile.tempdir = scratch
        trial(Path(scratch).resolve())
    if Path(scratch).exists():
        raise RuntimeError("Temporary directory still exists")
    print("PASS original unchanged, temporary files removed")
