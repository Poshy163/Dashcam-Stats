"""Temperature control for the optional software retry, separate from Intel work."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PAUSE_C = 87
RESUME_C = 82
_STALE_S = 5


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def _temperatures(paths: list[Path]) -> float | None:
    if not paths:
        return None
    try:
        readings = [int(_text(path)) for path in paths]
    except ValueError:
        return None
    if not all(0 < value <= 125_000 for value in readings):
        return None
    return max(readings) / 1000


def package_temperature(root: Path = Path("/sys/class")) -> float | None:
    """Use CPU packages only. Never confuse a cooler SSD or ACPI zone with the CPU."""
    packages = []
    for chip in (root / "hwmon").glob("hwmon*"):
        if _text(chip / "name") != "coretemp":
            continue
        for label in chip.glob("temp*_label"):
            if _text(label).startswith("Package id "):
                packages.append(label.with_name(label.name.removesuffix("label") + "input"))
    if packages:
        return _temperatures(packages)
    return _temperatures(
        [
            zone / "temp"
            for zone in (root / "thermal").glob("thermal_zone*")
            if _text(zone / "type") == "x86_pkg_temp"
        ]
    )


@dataclass(frozen=True, slots=True)
class Sample:
    temperature_c: float | None = None
    cooling: bool = False
    sampled_at: float = float("-inf")

    def state(self) -> str:
        if self.temperature_c is None or time.monotonic() - self.sampled_at > _STALE_S:
            return "sensor_unavailable"
        return "cooling" if self.cooling else "ready"

    def update(self, value: float | None, *, sampled_at: float) -> Sample:
        # A late hot reading can require cooling. Only a fresh reading can end it.
        cooling = self.cooling
        if value is not None:
            if value >= PAUSE_C:
                cooling = True
            elif value <= RESUME_C and time.monotonic() - sampled_at <= _STALE_S:
                cooling = False
        return Sample(value, cooling, sampled_at)


# The monitor is the sole writer. FFmpeg's waiting thread only reads immutable samples.
_sample = Sample()


def held() -> bool:
    return _sample.state() != "ready"


def snapshot() -> dict:
    sample = _sample
    state = sample.state()
    return {
        "thermal_state": state,
        "temperature_c": None if state == "sensor_unavailable" else sample.temperature_c,
    }


async def monitor(enabled: Callable[[], bool]) -> None:
    global _sample
    try:
        while True:
            if enabled():
                # Include executor delays, sensor I/O and event loop stalls in the age.
                sampled_at = time.monotonic()
                try:
                    value = await asyncio.to_thread(package_temperature)
                except OSError:
                    value = None
                _sample = _sample.update(value, sampled_at=sampled_at)
            else:
                _sample = Sample()
            await asyncio.sleep(1)
    finally:
        _sample = Sample()
