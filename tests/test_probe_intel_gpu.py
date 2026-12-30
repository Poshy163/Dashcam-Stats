"""The Intel acceptance probe must reject silent software fallback and bad output."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "backend/scripts/probe_intel_gpu.py"
spec = importlib.util.spec_from_file_location("probe_intel_gpu", SCRIPT)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
NODE = "/dev/dri/renderD128"


@pytest.mark.parametrize("codec", ["h264", "hevc"])
def test_synthetic_reference_is_real_moving_video(codec, ffmpeg_path):
    encoded = probe.synthetic(codec)
    assert encoded
    raw = probe.decode(codec, encoded, None)
    assert len(raw) == 16 * 320 * 192 * 3 // 2
    assert raw[: probe.FRAME_BYTES] != raw[-probe.FRAME_BYTES :]


def test_hardware_path_requires_vaapi_surfaces_and_byte_exact_output(monkeypatch):
    monkeypatch.setattr(probe, "synthetic", lambda codec: b"input")
    monkeypatch.setattr(probe, "FRAME_BYTES", 3)
    reference = bytes(range(probe.FRAMES * 3))
    hardware = reference
    commands = []

    def run(command, data):
        commands.append(command)
        assert data == b"input"
        assert command[command.index("-i") + 1] == "pipe:0"
        assert command[-1] == "pipe:1"
        if command[command.index("-hwaccel") + 1] == "none":
            return reference
        assert command[command.index("-hwaccel") + 1] == "vaapi"
        assert command[command.index("-hwaccel_device") + 1] == NODE
        assert command[command.index("-hwaccel_output_format") + 1] == "vaapi"
        assert command[command.index("-vf") + 1] == "hwdownload,format=nv12"
        return hardware

    monkeypatch.setattr(probe, "run", run)
    assert probe.video_check("hevc", NODE)["frames"] == 16
    for invalid in (b"", reference[:-1], bytes(len(reference)), b"x" + reference[1:]):
        hardware = invalid
        with pytest.raises(RuntimeError):
            probe.video_check("hevc", NODE)
    assert len(commands) == 10


def test_ffmpeg_error_never_retries_in_software(monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", b"VAAPI failed"))
    monkeypatch.setattr(probe.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="VAAPI failed"):
        probe.decode("h264", b"stream", NODE)
    assert run.call_count == 1
    assert run.call_args.kwargs["timeout"] == 25


@pytest.mark.parametrize("devices", [[], ["CPU"], ["GPU", "CPU"], ["AUTO:GPU"], ["GPUfake"]])
def test_actual_execution_must_be_gpu_only(devices):
    compiled = Mock()
    compiled.get_property.return_value = devices
    with pytest.raises(RuntimeError, match="GPU-only"):
        probe.checked_devices(compiled)
    compiled.get_property.assert_called_once_with("EXECUTION_DEVICES")


def test_known_inferences_alternate_and_reject_stale_or_nonfinite_output(monkeypatch):
    a, b = np.array([1.0, 0.0]), np.array([0.0, 1.0])
    cases = [(a, a), (b, b)]
    for bad in (a, np.array([0.0, np.nan]), np.zeros((1, 2))):
        stale = Mock()
        stale.infer.side_effect = [{0: a}, {0: bad}]
        with pytest.raises(RuntimeError, match="inference 2"):
            probe.exercise(stale, cases, 1)
    times = iter([0, 0.5, 0.75, 1.0, 1.0])
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: next(times)))
    assert probe.exercise(SimpleNamespace(infer=lambda data: data), cases, 1) == {
        "inferences": 4,
        "seconds": 1.0,
    }


def test_compile_requests_only_gpu_and_checks_actual_outputs(monkeypatch):
    core = Mock()
    core.available_devices = ["CPU", "GPU.0"]
    core.get_property.return_value = "Intel Integrated Graphics"
    compiled = core.compile_model.return_value
    compiled.get_property.return_value = ["GPU.0"]
    ops = Mock()
    ops.constant.side_effect = lambda weights: weights
    fake = SimpleNamespace(Core=lambda: core, opset13=ops, Model=Mock(), __version__="2025.4.1")
    monkeypatch.setitem(sys.modules, "openvino", fake)
    values = []

    def infer(data):
        values.append(data[0])
        weights = ops.matmul.call_args.args[1]
        return {0: np.maximum(data[0] @ weights, 0)}

    compiled.create_infer_request.return_value.infer.side_effect = infer
    times = iter([0, 30, 30])
    monkeypatch.setattr(probe, "time", SimpleNamespace(monotonic=lambda: next(times)))
    assert probe.compute_check(30)["inferences"] == 2
    assert np.array_equal(values[0], -values[1])
    assert core.compile_model.call_args.args[1] == "GPU"
    assert core.compile_model.call_args.args[2]["CACHE_DIR"] == ""
    assert compiled.get_property.call_count == 2


def test_probe_refuses_root_and_out_of_bounds_durations(monkeypatch, capsys):
    monkeypatch.setattr(probe, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(probe, "os", SimpleNamespace(geteuid=lambda: 0))
    assert probe.main([]) == 1
    assert "non-root" in capsys.readouterr().out
    for seconds in ("0", "-1", "301"):
        with pytest.raises(SystemExit, match="2"):
            probe.main(["--seconds", seconds])
