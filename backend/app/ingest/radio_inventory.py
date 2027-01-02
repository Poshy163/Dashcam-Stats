"""Read-only, parked receiver inventory. Never schedule work from the status endpoint."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from app.ingest import adb
from app.ingest.status import get_status

_SCRIPT = Path(__file__).with_suffix(".sh").read_text(encoding="utf-8")
_REFRESH_S = 300
_RETRY_S = 60
_TIMEOUT_S = 8.0
_TEXT = {
    "android": r"[0-9]{1,2}(?:\.[0-9])?",
    "kernel": r"[0-9]{1,2}\.[0-9]{1,3}\.[0-9]{1,4}(?:rc[0-9]{0,3})?",
    "build": r"20[0-9]{8}",
    "patch": r"20[0-9]{2}-[0-9]{2}-[0-9]{2}",
    "vendor_patch": r"20[0-9]{2}-[0-9]{2}-[0-9]{2}",
    "driver": r"[0-9]{1,2}\.[0-9]{1,3}\.[0-9]{1,5}(?:rc[0-9]{0,3})?",
    "firmware": r"[0-9]{1,12}",
    "chip": r"marlin3(?:lite)?-Integ",
    "country": r"[A-Z]{2}",
    "ap_country": r"[A-Z]{2}",
    "bluetooth": r"ON|OFF",
    "hci": r"[0-9]\.[0-9]",
    "lmp": r"[0-9]\.[0-9]",
}
_COUNTERS = {"bt_crashes", "hal_crashes", "ap_crashes", "supplicant_crashes", "wificond_crashes"}
_LIMITS = {
    "sdk": 99,
    "revision": 65535,
    "manufacturer": 65535,
    "subversion": 65535,
    **dict.fromkeys(_COUNTERS, 2**31 - 1),
}
_REQUIRED = {"android", "driver", "firmware", "hci", "revision", "subversion", *_COUNTERS}


def parse_inventory(raw: str) -> dict[str, str | int]:
    """Fail closed on truncated, ambiguous or unexpected shell responses."""
    if len(raw) > 1024:
        return {}
    rows = raw.splitlines()
    if len(rows) < 3 or rows[0] != "inventory_v1" or rows[-1] != "complete":
        return {}
    values: dict[str, str | int] = {}
    for row in rows[1:-1]:
        key, _, value = row.partition(" ")
        if key in values:
            return {}
        if key in _TEXT and re.fullmatch(_TEXT[key], value):
            if key in {"patch", "vendor_patch"}:
                try:
                    date.fromisoformat(value)
                except ValueError:
                    return {}
            values[key] = value
        elif key in _LIMITS and re.fullmatch(r"[0-9]{1,10}", value) and int(value) <= _LIMITS[key]:
            values[key] = int(value)
        else:
            return {}
    return values


@dataclass
class _Sample:
    address: str = ""
    attempted: float | None = None
    observed: float | None = None
    observed_at: str | None = None
    values: dict[str, str | int] = field(default_factory=dict)
    failed: bool = False


_sample = _Sample()
_task: asyncio.Task[None] | None = None


def _same_visit(at: float | None) -> bool:
    return at is not None and get_status().online_for() >= time.monotonic() - at


def snapshot(*, power_fresh: bool) -> dict[str, object]:
    """Retain the last sample across visits, never imply a live radio self-test."""
    if _sample.failed:
        state = "unavailable"
    elif not _sample.values:
        state = "unknown"
    else:
        state = "available" if _sample.values.keys() >= _REQUIRED else "partial"
    return {
        "state": state,
        "observed_at": _sample.observed_at,
        "stale": (
            not power_fresh
            or _sample.failed
            or _sample.observed is None
            or time.monotonic() - _sample.observed >= _REFRESH_S
            or not _same_visit(_sample.observed)
            or not get_status().unit_online
            or get_status().ignition_state != "off"
            or get_status().running
        ),
        "values": dict(_sample.values),
    }


def _eligible(address: str) -> bool:
    status = get_status()
    return (
        status.unit_online
        and status.ignition_state == "off"
        and not status.running
        and not status.last_radio_recovery_pending
        and not adb.optional_requests_deferred(address)
    )


async def _collect(address: str) -> None:
    if not _eligible(address):
        return
    _sample.attempted = time.monotonic()
    try:
        values = parse_inventory(await adb.shell(address, _SCRIPT, timeout=_TIMEOUT_S))
    except (adb.AdbError, OSError, TimeoutError):
        # Suppress raw shell/transport diagnostics: these can contain private identifiers.
        values = {}
    if not values or not _eligible(address) or not _same_visit(_sample.attempted):
        _sample.failed = True
        return
    _sample.failed = False
    _sample.values = values
    _sample.observed = time.monotonic()
    _sample.observed_at = datetime.now(UTC).isoformat()


def on_unit_present(address: str) -> None:
    """Called by the parked guard check. A backup never waits on this probe."""
    global _sample, _task
    if _task is not None and not _task.done():
        return
    if _sample.address != address:
        _sample = _Sample(address)
    if not _eligible(address):
        return
    interval = _RETRY_S if _sample.failed else _REFRESH_S
    if (
        _sample.attempted is not None
        and time.monotonic() - _sample.attempted < interval
        and _same_visit(_sample.attempted)
    ):
        return
    _task = asyncio.create_task(_collect(address), name="ingest-radio-inventory")


async def shutdown() -> None:
    global _sample, _task
    if _task is not None:
        _task.cancel()
        await asyncio.gather(_task, return_exceptions=True)
        _task = None
    _sample = _Sample()
