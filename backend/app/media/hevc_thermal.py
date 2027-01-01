"""Temperature control for the optional software retry, separate from Intel work."""

from __future__ import annotations

import asyncio
import time
from collections import deque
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


class CoolingHistory:
    """Measured time only. Never extrapolate across stalls, sensor loss or restarts."""

    def __init__(self) -> None:
        # The monitor samples at most once per second. Merge adjacent readings
        # in the same state so normal polling has only a few spans to sum.
        self.spans: deque[tuple[float, float, bool]] = deque(maxlen=6 * 3600 + 1)
        self.previous: tuple[float, bool] | None = None

    def observe(self, now: float, state: str) -> None:
        if state not in ("ready", "cooling"):
            self.previous = None
            return
        if self.previous:
            start, hot = self.previous
            if 0 < now - start <= _STALE_S:
                if self.spans and self.spans[-1][1:] == (start, hot):
                    start = self.spans.pop()[0]
                self.spans.append((start, now, hot))
        self.previous = (now, state == "cooling")
        while self.spans and self.spans[0][1] < now - 6 * 3600:
            self.spans.popleft()

    def windows(self, now: float) -> dict:
        result = {}
        for hours in (1, 6):
            monitored = cooling = 0.0
            cutoff = now - hours * 3600
            for start, end, hot in reversed(self.spans):
                if end <= cutoff:
                    break
                observed = end - max(cutoff, start)
                monitored += observed
                if hot:
                    cooling += observed
            result[str(hours)] = {
                "monitored_seconds": int(monitored),
                "cooling_seconds": int(cooling),
            }
        return result


history = CoolingHistory()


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
    global _sample, history
    history = CoolingHistory()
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
            history.observe(time.monotonic(), _sample.state())
            await asyncio.sleep(1)
    finally:
        _sample = Sample()
