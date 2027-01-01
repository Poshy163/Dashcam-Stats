"""Intel package sensing and child-only thermal pauses during CPU retries."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.media import hevc_codec as codec
from app.media import hevc_thermal as heat


def test_hottest_cpu_package_only_and_dynamic_hwmon(tmp_path):
    def sensor(device, name, label, value):
        path = tmp_path / "hwmon" / device
        path.mkdir(parents=True)
        (path / "name").write_text(name)
        (path / "temp1_label").write_text(label)
        (path / "temp1_input").write_text(value)
        return path

    assert heat.package_temperature(tmp_path) is None
    sensor("hwmon1", "nvme", "Composite", "96000")
    sensor("hwmon3", "coretemp", "Core 2", "98000")
    assert heat.package_temperature(tmp_path) is None
    sensor("hwmon7", "coretemp", "Package id 0", "82000")
    chip = sensor("hwmon9", "coretemp\n", "Package id 1\n", "88600\n")
    assert heat.package_temperature(tmp_path) == 88.6
    for broken in ("", "nan", "-1000", "0", "150000"):
        (chip / "temp1_input").write_text(broken)
        assert heat.package_temperature(tmp_path) is None
    (chip / "temp1_input").unlink()
    assert heat.package_temperature(tmp_path) is None


def test_x86_thermal_zone_fallback(tmp_path):
    zone = tmp_path / "thermal" / "thermal_zone3"
    zone.mkdir(parents=True)
    (zone / "type").write_text("acpitz")
    (zone / "temp").write_text("74000")
    assert heat.package_temperature(tmp_path) is None
    (zone / "type").write_text("x86_pkg_temp")
    assert heat.package_temperature(tmp_path) == 74


def test_pause_and_resume_hysteresis_and_sensor_loss(monkeypatch):
    sample = heat.Sample()
    assert sample.state() == "sensor_unavailable"
    for value, expected in [
        (86, "ready"),
        (87, "cooling"),
        (85, "cooling"),
        (None, "sensor_unavailable"),
        (83, "cooling"),
        (82, "ready"),
        (84, "ready"),
    ]:
        sample = sample.update(value, sampled_at=time.monotonic())
        monkeypatch.setattr(heat, "_sample", sample)
        assert heat.held() is (expected != "ready")
        assert heat.snapshot() == {"temperature_c": value, "thermal_state": expected}
    monkeypatch.setattr(heat, "_sample", replace(sample, sampled_at=time.monotonic() - 10))
    assert heat.held() and heat.snapshot()["temperature_c"] is None


@pytest.mark.parametrize("initially_hot", [False, True])
async def test_delayed_cool_reading_cannot_start_or_resume_retry(monkeypatch, initially_hot):
    now = 100.0

    def delayed_read():
        nonlocal now
        now += heat._STALE_S + 1
        return 82

    monkeypatch.setattr(heat, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(heat, "package_temperature", delayed_read)
    monkeypatch.setattr(heat, "_sample", heat.Sample(cooling=initially_hot))
    task = asyncio.create_task(heat.monitor(lambda: True))
    try:
        async with asyncio.timeout(5):
            while heat._sample.temperature_c is None:
                await asyncio.sleep(0.01)
        assert heat.held()
        assert heat.snapshot() == {"temperature_c": None, "thermal_state": "sensor_unavailable"}
        # A fresh reading in the hysteresis band must preserve a previous hold.
        sample = heat._sample.update(83, sampled_at=now)
        assert sample.state() == ("cooling" if initially_hot else "ready")
        assert sample.update(82, sampled_at=now).state() == "ready"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_delayed_hot_reading_requires_fresh_cool_reading():
    sample = heat.Sample().update(87, sampled_at=time.monotonic() - heat._STALE_S - 1)
    assert sample.state() == "sensor_unavailable"
    assert sample.update(83, sampled_at=time.monotonic()).state() == "cooling"


async def test_monitor_resets_on_shutdown(monkeypatch):
    monkeypatch.setattr(heat, "package_temperature", lambda: 88)
    task = asyncio.create_task(heat.monitor(lambda: True))
    try:
        async with asyncio.timeout(5):
            while heat.snapshot()["thermal_state"] != "cooling":
                await asyncio.sleep(0.01)
        assert heat.held()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert heat.snapshot()["thermal_state"] == "sensor_unavailable"


@pytest.mark.skipif(os.name != "posix", reason="Linux CPU retry child control")
@pytest.mark.parametrize("cancel", [False, True])
def test_paused_child_resumes_or_is_reaped(monkeypatch, app_config, tmp_path, cancel):
    sent = []
    orig = subprocess.Popen.send_signal
    permit = tmp_path / "resume"

    def record(self, sig):
        sent.append((self, sig))
        if sig == signal.SIGCONT:
            permit.touch()
        return orig(self, sig)

    monkeypatch.setattr(subprocess.Popen, "send_signal", record)
    holds = iter([True, True, True])
    command = [
        sys.executable,
        "-c",
        "import os, sys, time\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.05)\nprint(123)",
        str(permit),
    ]
    if cancel:
        with pytest.raises(RuntimeError, match="cancelled"):
            codec._run(command, 5, lambda: bool(sent), retry_hold=lambda: True)
        assert [s for _, s in sent] == [signal.SIGSTOP, signal.SIGKILL]
    else:
        output = codec._run(command, 5, None, retry_hold=lambda: next(holds, False))
        assert output.strip() == b"123"
        assert [s for _, s in sent] == [signal.SIGSTOP, signal.SIGCONT]
    assert sent[0][0] is sent[1][0] and sent[0][0].poll() is not None


def test_guard_cannot_be_applied_to_gpu(tmp_path):
    with pytest.raises(ValueError, match="Only software encoders"):
        codec.transcode(
            tmp_path / "in.ts", tmp_path / "out", vaapi_device="gpu", retry_hold=lambda: True
        )
