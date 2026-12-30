"""Offline, non-root Intel GPU acceptance probe for the runtime image.

Run with only the target render node and its group, no network and no app volumes.
Nothing is written to the library, the model cache or the hardware health state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

WIDTH, HEIGHT, FRAMES = 320, 192, 16
FRAME_BYTES = WIDTH * HEIGHT * 3 // 2


def emit(stage: str, **values) -> None:
    print(json.dumps({"stage": stage, **values}, separators=(",", ":")), flush=True)


def run(command: list[str], data: bytes = b"") -> bytes:
    process = subprocess.run(command, input=data, capture_output=True, timeout=25, check=False)
    if process.returncode:
        detail = process.stderr.decode("utf-8", "replace").strip()[-500:]
        raise RuntimeError(f"{command[0]} exited {process.returncode}: {detail}")
    return process.stdout


def drivers(device: str) -> dict:
    path = Path(device)
    if not re.fullmatch(r"/dev/dri/renderD[0-9]+", device):
        raise ValueError("An explicit DRM render node is required")
    if not stat.S_ISCHR(path.stat().st_mode) or not os.access(path, os.R_OK | os.W_OK):
        raise PermissionError("Render node unavailable. Check --device and --group-add")
    pci = Path("/sys/class/drm") / path.name / "device"
    if (pci / "vendor").read_text().strip().lower() != "0x8086":
        raise RuntimeError("Selected render node is not Intel")
    info = run(["vainfo", "--display", "drm", "--device", device]).decode("utf-8", "replace")
    driver = re.search(r"Driver version:\s*([^\n]+)", info)
    if not driver or "intel ihd" not in driver[1].lower():
        raise RuntimeError("vainfo did not confirm the Intel iHD driver")
    packages = run(
        [
            "dpkg-query",
            "-W",
            "-f=${Package}=${Version}\\n",
            "intel-opencl-icd",
            "intel-media-va-driver-non-free",
            "libva2",
            "libigdgmm12",
        ]
    )
    return {
        "node": device,
        "kernel": (pci / "driver").resolve(strict=True).name,
        "vaapi": driver[1].strip(),
        "packages": packages.decode().splitlines(),
    }


def synthetic(codec: str) -> bytes:
    encoder = {"h264": "libx264", "hevc": "libx265"}[codec]
    extra = (
        ["-x265-params", "pools=none:frame-threads=1:log-level=error"] if codec == "hevc" else []
    )
    return run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={WIDTH}x{HEIGHT}:rate=10",
            "-frames:v",
            str(FRAMES),
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            encoder,
            "-preset",
            "ultrafast",
            "-threads",
            "1",
            *extra,
            "-f",
            codec,
            "pipe:1",
        ]
    )


def decode(codec: str, stream: bytes, device: str | None) -> bytes:
    if device is None:
        accel = ["-hwaccel", "none"]
        filters = "format=nv12"
    else:
        accel = ["-hwaccel", "vaapi", "-hwaccel_device", device, "-hwaccel_output_format", "vaapi"]
        # A software frame cannot pass hwdownload. Never retry in software on failure.
        filters = "hwdownload,format=nv12"
    raw = run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *accel,
            "-threads",
            "1",
            "-f",
            codec,
            "-i",
            "pipe:0",
            "-vf",
            filters,
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "nv12",
            "-f",
            "rawvideo",
            "pipe:1",
        ],
        stream,
    )
    if len(raw) != FRAMES * FRAME_BYTES or raw[:FRAME_BYTES] == raw[-FRAME_BYTES:]:
        raise RuntimeError(f"{codec} returned incomplete or static video ({len(raw)} bytes)")
    return raw


def video_check(codec: str, device: str) -> dict:
    stream = synthetic(codec)
    reference = decode(codec, stream, None)
    hardware = decode(codec, stream, device)
    if hardware != reference:
        raise RuntimeError(f"{codec} VAAPI differs from software decode")
    return {"codec": codec, "frames": FRAMES, "nv12_sha256": hashlib.sha256(hardware).hexdigest()}


def checked_devices(compiled) -> list[str]:
    devices = list(compiled.get_property("EXECUTION_DEVICES"))
    if not devices or any(not re.fullmatch(r"GPU(?:\.\d+)*", dev) for dev in devices):
        raise RuntimeError(f"Expected GPU-only execution, got {devices!r}")
    return devices


def exercise(request, cases: list, seconds: int) -> dict:
    import numpy as np

    started = time.monotonic()
    count = 0
    while count < len(cases) or time.monotonic() - started < seconds:
        source, expected = cases[count % len(cases)]
        (actual,) = request.infer({0: source}).values()
        if not np.array_equal(actual, expected):
            raise RuntimeError(f"Incorrect GPU output on inference {count + 1}")
        count += 1
    return {"inferences": count, "seconds": round(time.monotonic() - started, 3)}


def compute_check(seconds: int) -> dict:
    import numpy as np
    import openvino as ov
    from openvino import opset13 as ops

    core = ov.Core()
    available = list(core.available_devices)
    if not any(re.fullmatch(r"GPU(?:\.\d+)*", dev) for dev in available):
        raise RuntimeError(f"No OpenVINO GPU available among {available!r}")
    # Small integer products keep every intermediate exactly representable in FP16
    # and FP32. Alternating inputs catch stale output and prohibit constant folding.
    rng = np.random.default_rng(173)
    weights = rng.integers(-2, 3, (256, 256)).astype(np.float32)
    x = rng.integers(-1, 2, (256, 256)).astype(np.float32)
    cases = [(a, np.maximum(a @ weights, 0)) for a in (x, -x)]
    source = ops.parameter(x.shape, np.float32)
    result = ops.relu(ops.matmul(source, ops.constant(weights), False, False))
    model = ov.Model([result], [source], "intel_smoke")
    compiled = core.compile_model(model, "GPU", {"CACHE_DIR": "", "PERFORMANCE_HINT": "LATENCY"})
    devices = checked_devices(compiled)
    names = [str(core.get_property(dev, "FULL_DEVICE_NAME")) for dev in devices]
    if any("intel" not in name.lower() for name in names):
        raise RuntimeError(f"Expected Intel graphics, got {names!r}")
    emit("openvino", version=ov.__version__, available=available, execution=devices, names=names)
    evidence = exercise(compiled.create_infer_request(), cases, seconds)
    if checked_devices(compiled) != devices:
        raise RuntimeError("Execution devices changed during the probe")
    return evidence


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="/dev/dri/renderD128")
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args(argv)
    if not 1 <= args.seconds <= 300:
        parser.error("--seconds must be between 1 and 300")
    try:
        if sys.platform != "linux" or os.geteuid() == 0:
            raise RuntimeError("Run as a non-root Linux user with the render group")
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        sys.dont_write_bytecode = True
        os.environ.update(
            NEO_CACHE_PERSISTENT="0", OPENVINO_TELEMETRY_DISABLE="1", LIBVA_DRIVER_NAME="iHD"
        )
        emit("drivers", uid=os.geteuid(), **drivers(args.device))
        for codec in ("h264", "hevc"):
            emit("vaapi", **video_check(codec, args.device))
        # Bound a native driver hang even if Python cannot regain control.
        signal.alarm(args.seconds + 90)
        try:
            evidence = compute_check(args.seconds)
        finally:
            signal.alarm(0)
        emit("complete", ok=True, **evidence)
        return 0
    except Exception as error:
        emit("error", ok=False, error=type(error).__name__, detail=str(error)[:640])
        return 1


if __name__ == "__main__":
    sys.exit(main())
