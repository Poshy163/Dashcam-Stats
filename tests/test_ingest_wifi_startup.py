"""The startup hold is opt-in and only armed while positively parked."""

import asyncio
import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.ingest import adb, wifi_startup


@pytest.fixture(autouse=True)
async def clean(monkeypatch):
    parked = SimpleNamespace(ignition_state="off", unit_online=True, online_for=lambda: 60)
    monkeypatch.setattr(wifi_startup, "get_status", lambda: parked)
    await wifi_startup.shutdown()
    yield
    await wifi_startup.shutdown()


@pytest.mark.parametrize("ignition", ["on", "unknown", None])
async def test_no_install_or_radio_request_while_driving_or_unknown(monkeypatch, ignition):
    call = AsyncMock()
    monkeypatch.setattr(
        wifi_startup, "get_status", lambda: SimpleNamespace(ignition_state=ignition)
    )
    monkeypatch.setattr(wifi_startup, "arm", call)
    wifi_startup.on_unit_present("unit:5555")
    await asyncio.sleep(0)
    call.assert_not_called()


async def test_parked_presence_debounces_per_unit(monkeypatch):
    call = AsyncMock(return_value=True)
    monkeypatch.setattr(wifi_startup, "get_status", lambda: SimpleNamespace(ignition_state="off"))
    monkeypatch.setattr(wifi_startup, "arm", call)
    monkeypatch.setattr(wifi_startup.time, "monotonic", lambda: 1000)
    wifi_startup.on_unit_present("unit:5555")
    wifi_startup.on_unit_present("unit:5555")
    await asyncio.gather(*list(wifi_startup._tasks))
    call.assert_awaited_once_with("unit:5555")


@pytest.mark.parametrize(
    "result,requested",
    [
        ("not_enabled", False),
        ("ignition_hold", False),
        ("recovery_pending", False),
        ("companion_unavailable", False),
        ("launched", False),
        ("already_running", False),
        ("verified 54 54 11", True),
        ("verified 54 54 46", False),
        ("verified 54 53 3", False),
        ("verified 53 53 3", False),
        ("verified 54 - 3", False),
        ("verified 54 54 11\nraw identifier", False),
        ("degraded 54 54 0", False),
        ("mismatch 54 54 9", False),
        ("unverified 53 - -", False),
        ("unexpected", False),
    ],
)
async def test_remote_verdict_is_not_inferred_from_success_exit(monkeypatch, result, requested):
    monkeypatch.setattr(adb, "shell", AsyncMock(return_value=result + "\n"))
    assert await wifi_startup.arm("unit:5555") is requested


async def test_connection_failure_is_not_reported_as_armed(monkeypatch):
    monkeypatch.setattr(adb, "shell", AsyncMock(side_effect=adb.AdbError("unavailable")))
    assert not await wifi_startup.arm("unit:5555")


@pytest.mark.parametrize("transition", ["driving", "offline", "new_visit"])
async def test_never_publish_an_in_flight_result_after_parked_visit_ends(monkeypatch, transition):
    async def reply(*args, **kwargs):
        status = wifi_startup.get_status()
        if transition == "driving":
            status.ignition_state = "on"
        elif transition == "offline":
            status.unit_online = False
        else:
            status.online_for = lambda: 0
        return "verified 54 54 2"

    monkeypatch.setattr(adb, "shell", reply)
    sample = Mock()
    monkeypatch.setattr(wifi_startup.radio_inventory, "on_unit_present", sample)
    assert not await wifi_startup.arm("unit:5555")
    assert wifi_startup.watcher_status()["state"] == "blocked"
    sample.assert_not_called()


async def test_watch_age_and_inventory_follow_the_current_visit(monkeypatch):
    status = SimpleNamespace(ignition_state="off", unit_online=True, online_for=lambda: 5)
    monkeypatch.setattr(wifi_startup, "get_status", lambda: status)
    monkeypatch.setattr(adb, "shell", AsyncMock(return_value="verified 54 54 13"))
    sample = Mock()
    monkeypatch.setattr(wifi_startup.radio_inventory, "on_unit_present", sample)
    assert await wifi_startup.arm("unit:5555")
    sample.assert_called_once_with("unit:5555")
    view = wifi_startup.watcher_status()
    assert view["checked_at"]
    assert view == {
        "state": "verified",
        "version_code": 54,
        "watcher_version_code": 54,
        "age_seconds": 13,
        "checked_at": view["checked_at"],
    }
    status.unit_online = False
    assert wifi_startup.watcher_status()["state"] == "stale"
    status.unit_online = True
    status.online_for = lambda: 0
    assert wifi_startup.watcher_status()["state"] == "stale"
    status.online_for = lambda: 15
    monkeypatch.setattr(adb, "shell", AsyncMock(return_value="blocked 54 - -"))
    assert not await wifi_startup.arm("unit:5555")
    sample.assert_called_once()
    assert wifi_startup.watcher_status()["state"] == "blocked"


@pytest.fixture
def run_guard(tmp_path):
    """Execute the shipped command with synthetic procfs and no device access."""
    shell = shutil.which("sh")
    if os.name == "nt":
        git_sh = Path(os.environ.get("PROGRAMFILES", "")) / "Git/bin/sh.exe"
        shell = str(git_sh) if git_sh.exists() else None
    if not shell:
        pytest.skip("POSIX shell required")
    for d in ("guard", "proc/123", "proc/sys/kernel/random", "data/app/current"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "guard/enabled").touch()
    (tmp_path / "guard/watch.pid").write_text("123")
    (tmp_path / "proc/123/cmdline").write_bytes(
        b"app_process\0/system/bin\0" + wifi_startup.CLASS.encode() + b"\0watch\0"
    )
    (tmp_path / "proc/uptime").write_text("123.00 234.00")
    (tmp_path / "proc/sys/kernel/random/boot_id").write_text(BOOT)
    for apk in ["guard/guard.apk", "data/app/current/base.apk"]:
        (tmp_path / apk).write_bytes(b"signed")
    script = (
        wifi_startup.arm_command()
        .replace(wifi_startup.ROOT, "./guard")
        .replace("/proc/", "./proc/")
        .replace("/data/app/", "./data/app/")
    )

    def run(*, version=54, when=121000, boot=BOOT, pid=123, code=54, state="ok", acc=0):
        if code is not None:
            stamp = f"v1 {pid} {boot} {code} {when} {hashlib.sha256(b'signed').hexdigest()} {state}"
            (tmp_path / "guard/watch.heartbeat").write_text(stamp)
        mocks = (
            f"mock_version={version}\nmock_acc={acc}\n"
            + r"""
settings() { echo "$mock_acc"; }
pm() {
    case "$1" in
        path) echo 'package:./data/app/current/base.apk';;
        list) echo "package:com.dashcamstats.obdlogger versionCode:$mock_version";;
    esac
}
setsid() { echo launched >> calls; echo 123 > guard/watch.pid; }
"""
        )
        completed = subprocess.run(
            [shell, "-s"],
            cwd=tmp_path,
            input=mocks + script,
            check=True,
            encoding="utf8",
            capture_output=True,
            timeout=12,
        )
        return completed.stdout.strip()

    return run


BOOT = "33333333-3333-4333-8333-333333333333"
OLD = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize(
    "options,expected",
    [
        ({}, "verified 54 54 2"),
        ({"when": 55000}, "stale 54 54 68"),
        ({"when": 124000}, "unverified 54 - -"),
        ({"state": "ok injected"}, "unverified 54 - -"),
        ({"boot": OLD}, "unverified 54 - -"),
        ({"pid": 99}, "unverified 54 - -"),
        ({"version": 55}, "mismatch 55 54 2"),
        ({"version": 53, "code": None}, "unverified 53 - -"),
        ({"state": "degraded"}, "degraded 54 54 2"),
        ({"state": "pending"}, "pending 54 54 2"),
        ({"acc": 1}, "blocked - - -"),
    ],
)
def test_real_guard_script_checks_process_boot_and_freshness(
    run_guard, tmp_path, options, expected
):
    assert run_guard(**options) == expected
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    "owner,version,expected",
    [
        (BOOT, 54, "pending 54 - -"),
        ("unknown", 54, "pending 54 - -"),
        (OLD, 53, "pending 53 - -"),
        (OLD, 54, "verified 54 54 2"),
    ],
)
def test_real_guard_script_never_removes_a_lease(run_guard, tmp_path, owner, version, expected):
    (tmp_path / "guard/watch.pid").unlink()
    lease = tmp_path / "guard/lease"
    text = f"{OLD} 90000 {owner}"
    lease.write_text(text)
    assert run_guard(version=version) == expected
    assert lease.read_text() == text
    assert (tmp_path / "calls").exists() == expected.startswith("verified")


def test_different_apk_at_same_version_is_not_replaced_on_a_live_process(run_guard, tmp_path):
    private = tmp_path / "guard/guard.apk"
    private.write_bytes(b"older")
    assert run_guard() == "mismatch 54 54 2"
    assert private.read_bytes() == b"older"
    assert not (tmp_path / "calls").exists()
