"""Replay anonymous Android properties and dumps through the exact parked shell probe."""

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.routes import ingest
from app.ingest import radio_inventory as inventory

_DEVICE = """
timeout() { shift; "$@"; }
settings() { echo 0; }
getprop() {
    case "$1" in
        ro.build.version.release) echo 14 ;;
        ro.build.version.sdk) echo 34 ;;
        ro.build.version.security_patch) echo 2025-06-05 ;;
        ro.vendor.build.security_patch) echo 2024-04-05 ;;
        ro.build.display.id) echo QC_Q30_BOARD_U_Q30_MB_1025_CarCharger_user_2026060112 ;;
        vendor.wlan.driver.version) echo 5.15.123rc ;;
        vendor.wlan.firmware.version) echo 68222 ;;
        ro.vendor.wcn.gpschip) echo marlin3lite-Integ ;;
        *) echo private ;;
    esac
}
uname() { echo 5.15.123rc-private; }
dumpsys() {
    [ "$1" = -t ] && [ "$2" = 2 ] || exit 1
    case "$3" in
    bluetooth_manager)
        cat <<'BT'
  name: private
  state: ON
Bluetooth crashed 0 times
hci_controller_dumpsys_data {
  local_version_information {
    hci_version: "V_5_0",
    hci_revision: 255,
    lmp_version: "V_5_0",
    manufacturer_name: 1855,
    lmp_subversion: 2048
  }
}
remote_version_information {
    hci_revision: 999,
    address: 02:00:00:00:00:01
}
BT
        ;;
    wifi)
        cat <<'WIFI'
SSID: private
mSoftApCountryCode: US
mDriverCountryCode: GB
mWifiLogProto.numHalCrashes=0
mWifiLogProto.numHostapdCrashes=1
mWifiLogProto.numSupplicantCrashes=0
mWifiLogProto.numWificondCrashes=0
WIFI
        ;;
    esac
}
"""


def _probe(device=_DEVICE):
    shell = shutil.which("sh") or str(Path(os.getenv("PROGRAMFILES", "")) / "Git/bin/sh.exe")
    if not Path(shell).exists():
        pytest.skip("a POSIX shell is needed to replay the Android filter")
    return subprocess.run(
        [shell, "-s"],
        input=device + inventory._SCRIPT,
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


def test_parked_filter_reconstructs_only_local_inventory():
    raw = _probe()
    assert "private" not in raw and "02:00" not in raw
    assert inventory.parse_inventory(raw) == {
        "android": "14",
        "sdk": 34,
        "patch": "2025-06-05",
        "vendor_patch": "2024-04-05",
        "kernel": "5.15.123rc",
        "build": "2026060112",
        "driver": "5.15.123rc",
        "firmware": "68222",
        "chip": "marlin3lite-Integ",
        "country": "GB",
        "ap_country": "US",
        "bluetooth": "ON",
        "hci": "5.0",
        "revision": 255,
        "lmp": "5.0",
        "manufacturer": 1855,
        "subversion": 2048,
        "bt_crashes": 0,
        "ap_crashes": 1,
        "hal_crashes": 0,
        "supplicant_crashes": 0,
        "wificond_crashes": 0,
    }


def test_unknown_or_on_ignition_does_not_query():
    assert not _probe(_DEVICE.replace("settings() { echo 0", "settings() { echo 1"))
    assert not _probe(_DEVICE.replace("settings() { echo 0", "settings() { echo null"))


def test_truncated_service_dumps_and_conflicting_country_are_not_evidence():
    device = _DEVICE.replace("BT\n", "DUMP TIMEOUT\nBT\n").replace(
        "mDriverCountryCode: GB", "mDriverCountryCode: GB\nmDriverCountryCode: NZ"
    )
    sample = inventory.parse_inventory(_probe(device))
    assert sample["ap_crashes"] == 1
    assert not sample.keys() & {"bt_crashes", "hci", "country", "revision"}


@pytest.mark.parametrize(
    "extra",
    [
        "country GB\ncountry AU",
        "subversion 65536",
        "driver 192.0.2.1",
        "ssid private",
        "patch 2026-02-29",
        "revision -1",
        "bt_crashes 2 private",
        "hci " + "0" * 2048,
    ],
)
def test_closed_server_schema(extra):
    assert inventory.parse_inventory(f"inventory_v1\nandroid 13\n{extra}\ncomplete") == {}
    assert inventory.parse_inventory("inventory_v1\nandroid 13") == {}


@pytest.fixture
async def parked(monkeypatch):
    await inventory.shutdown()
    status = SimpleNamespace(
        unit_online=True,
        running=False,
        ignition_state="off",
        last_radio_recovery_pending=False,
        online_for=lambda: 90,
    )
    shell = AsyncMock(return_value="inventory_v1\nandroid 13\nbt_crashes 0\ncomplete")
    monkeypatch.setattr(inventory, "get_status", lambda: status)
    monkeypatch.setattr(inventory.adb, "shell", shell)
    monkeypatch.setattr(inventory.adb, "optional_requests_deferred", lambda _: False)
    yield status, shell
    await inventory.shutdown()


async def test_single_flight_staleness_and_cached_api(parked):
    status, shell = parked
    assert inventory.snapshot(power_fresh=True)["state"] == "unknown"
    inventory.on_unit_present("receiver")
    inventory.on_unit_present("receiver")
    await inventory._task
    inventory.on_unit_present("receiver")
    first = inventory.snapshot(power_fresh=True)
    assert first["state"] == "partial" and first["stale"] is False
    assert first["values"]["bt_crashes"] == 0
    assert first["observed_at"]
    assert inventory.snapshot(power_fresh=False)["stale"]
    status.unit_online = False
    result = await ingest.ingest_status()
    assert result["radio_inventory"]["stale"] is True
    assert result["radio_inventory"]["observed_at"] == first["observed_at"]
    assert "state" in result["startup_watcher"]
    shell.assert_awaited_once_with("receiver", inventory._SCRIPT, timeout=8.0)
    status.unit_online = True
    inventory._sample.observed -= 301
    assert inventory.snapshot(power_fresh=True)["stale"]
    inventory._sample.attempted -= 301
    shell.side_effect = inventory.adb.AdbError("private transport details")
    await inventory._collect("receiver")
    failed = inventory.snapshot(power_fresh=True)
    assert failed["state"] == "unavailable" and failed["stale"]
    assert failed["observed_at"] == first["observed_at"]
    assert "private" not in str(failed)


async def test_no_probe_when_busy_offline_or_deferred(parked, monkeypatch):
    status, shell = parked
    for key, value in (
        ("running", True),
        ("unit_online", False),
        ("ignition_state", "unknown"),
        ("ignition_state", "on"),
        ("last_radio_recovery_pending", True),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(status, key, value)
            inventory.on_unit_present("receiver")
            assert inventory._task is None
    monkeypatch.setattr(inventory.adb, "optional_requests_deferred", lambda _: True)
    inventory.on_unit_present("receiver")
    assert inventory._task is None
    shell.assert_not_called()


async def test_ignition_transition_discards_read_and_shutdown_cancels(parked):
    status, shell = parked
    started = asyncio.Event()
    ready = asyncio.Event()

    async def slow(*_args, **_kwargs):
        started.set()
        await ready.wait()
        return "inventory_v1\nbt_crashes 0\ncomplete"

    shell.side_effect = slow
    inventory.on_unit_present("receiver")
    await asyncio.wait_for(started.wait(), 1)
    status.ignition_state = "on"
    ready.set()
    await inventory._task
    assert inventory.snapshot(power_fresh=True)["values"] == {}
    status.ignition_state = "off"
    ready.clear()
    started.clear()
    inventory.on_unit_present("other")
    await asyncio.wait_for(started.wait(), 1)
    task = inventory._task
    await inventory.shutdown()
    assert task.cancelled()
