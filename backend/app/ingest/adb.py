"""The ADB control channel — and only the control channel.

ADB is used here for four tiny things: connect, ask the unit's state, resolve where the TF
card is mounted, and list what is on it. The recordings themselves never travel through it.

That division is the entire reason this feature is viable. Measured against the live unit:

    adb pull, 4 parallel streams      ~4.0 MB/s
    adb exec-out, single              ~8.3 MB/s
    adb exec-out -P8                 ~10.0 MB/s     <- adbd's ceiling, whatever you do
    tar | nc over a plain socket     ~34.3 MB/s     <- what transport.py uses

The card reads at 60 MB/s and the WiFi link is good for ~50 MB/s, so ``adbd`` was the only
thing in the way: everything routed through that one daemon funnels into it. The unit has
no battery, so it is only powered while the car is running in the driveway -- a window of
roughly one to two minutes. At 10 MB/s that window moves 1.2 GB; at 34 MB/s it moves 4 GB,
which is the difference between keeping up and never catching up.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import shutil
import time
from dataclasses import dataclass, field, replace

from app.core.logging import get_logger
from app.ingest.models import RemoteFile, UnitInfo, UnitState

log = get_logger(__name__)

#: The port adb registers a network device on when the address does not name one.
DEFAULT_ADB_PORT = 5555

#: Control calls are all sub-second against a healthy unit; this only bounds a hung link.
CONTROL_TIMEOUT_S = 20.0

# Optional UI/diagnostic requests yield after a timeout. Safety commands, inventory,
# and radio/logger restoration always retain their normal path through shell().
OPTIONAL_BACKOFF_S = 60.0
_optional_until: dict[str, float] = {}


def optional_requests_deferred(address: str) -> bool:
    return time.monotonic() < _optional_until.get(normalised_address(address), 0.0)


#: Resolution order for the footage directory.
#:
#: The TF card's volume id changes whenever the card is reformatted -- the manual asks for
#: that monthly, and it has already rolled EBDF-E4DD -> 0726-1708 once. ``/storage/Tfcard``
#: is a symlink the platform recreates at every mount, so it survives the reformat; the
#: glob is the fallback for a unit that does not create it.
#: Internal shared storage is last on purpose. The removable card is where this camera
#: records by default and is what the probe should find on an unmodified unit; the internal
#: path is the fallback for one that has been pointed at its own flash instead. It needs
#: naming explicitly because the glob above it cannot reach it -- the user directory is
#: ``/storage/emulated/0/DCIM/Video``, and ``/storage/*/DCIM/Video`` only descends one
#: level, matching ``/storage/emulated/DCIM/Video``, which does not exist.
SOURCE_PROBE = (
    "for d in /storage/Tfcard/DCIM/Video /storage/sdcard0/DCIM/Video /storage/*/DCIM/Video "
    "/storage/emulated/0/DCIM/Video /sdcard/DCIM/Video; "
    'do [ -d "$d" ] && { echo "$d"; break; }; done'
)


class AdbError(RuntimeError):
    """An ADB control call failed. Never raised for "the unit is simply not here"."""


class TransportPreserved(AdbError):
    """A maintenance proof owns the existing channel; discovery must not tear it down."""


@dataclass
class _TransportControl:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    preservations: int = 0


_transport_controls: dict[str, _TransportControl] = {}


def _transport_control(address: str) -> _TransportControl:
    return _transport_controls.setdefault(normalised_address(address), _TransportControl())


class TransportPreservation:
    """Idempotent ownership of a channel, independent of backup admission/lease TTLs."""

    def __init__(self, control: _TransportControl) -> None:
        self._control: _TransportControl | None = control

    def release(self) -> None:
        if self._control is not None:
            self._control.preservations -= 1
            self._control = None


async def preserve_transport(address: str, *, timeout: float = 3.0) -> TransportPreservation:
    """Wait for any existing reconnect before starting an uninterrupted proof sequence."""
    control = _transport_control(address)
    try:
        async with asyncio.timeout(timeout), control.lock:
            control.preservations += 1
            return TransportPreservation(control)
    except TimeoutError:
        raise AdbError(
            "ADB discovery is still reconnecting; maintenance was not started."
        ) from None


def transport_preserved(address: str) -> bool:
    return _transport_control(address).preservations > 0


class CardNotFound(AdbError):
    """The unit answered, but no DCIM/Video directory could be located on it.

    Its own class because the operator needs to be told something quite different from
    "the car is not here": the unit is present and authorised, and the card is missing,
    unmounted or freshly reformatted.
    """


#: Filenames the camera actually produces, and the only ones ever put into a shell command.
#:
#: Names from the card are attacker-adjacent input as far as this code is concerned -- they
#: are whatever happens to be on a removable card -- and they end up as argv inside
#: ``sh -c``. Anything with a space, a quote or a glob character in it would word-split or
#: expand: ``rm -f a b.ts`` deletes two files, and a single ``*`` deletes the card. So they
#: are validated against the camera's own format and quoted, rather than either alone.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


#: A plain web address, and the only thing ever put into ``am start -d``.
#:
#: This one is the operator's own setting rather than whatever is on a removable card, which
#: makes it *less* hostile and not safe to leave unchecked: it still ends up inside a
#: single-quoted string that the unit's shell parses, and one stray quote there would close
#: the string and hand the remainder to ``sh``. Checking it against the shape a LAN address
#: actually has is cheaper than escaping, and it fails loudly instead of quietly starting
#: something else.
_SAFE_URL = re.compile(
    r"^https?://[A-Za-z0-9._~-]+(:\d{1,5})?(/[A-Za-z0-9._~/%-]*)?(\?[A-Za-z0-9._~/%=&-]*)?$"
)


def is_safe_name(name: str) -> bool:
    return bool(_SAFE_NAME.fullmatch(name)) and ".." not in name


def is_safe_url(url: str) -> bool:
    return len(url) <= 300 and bool(_SAFE_URL.match(url))


def _checked(name: str) -> str:
    if not is_safe_name(name):
        raise AdbError(f"refusing to put an unexpected filename into a shell command: {name!r}")
    return name


def _bare_list(names: list[str]) -> str:
    """Validated names for use *inside* an already single-quoted ``sh -c`` string.

    Quoting here would be worse than useless: the surrounding string is already
    single-quoted, so an inner ``'`` would close it rather than protect anything. The
    allowlist is what makes this safe, which is why it raises rather than escaping.
    """
    return " ".join(_checked(name) for name in names)


def _quoted_list(names: list[str]) -> str:
    """Validated *and* quoted names, for a top-level command."""
    return " ".join(f"'{_checked(name)}'" for name in names)


@dataclass(slots=True)
class AdbResult:
    returncode: int
    stdout: str
    stderr: str


def adb_path() -> str:
    found = shutil.which("adb")
    if not found:
        raise AdbError("adb is not installed in this image")
    return found


async def _adb(*args: str, timeout: float = CONTROL_TIMEOUT_S) -> AdbResult:
    cmd = [adb_path(), *args]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        if len(args) >= 2 and args[0] == "-s":
            _optional_until[normalised_address(args[1])] = time.monotonic() + OPTIONAL_BACKOFF_S
        # The adb client can exit in the instant between wait_for timing out and
        # kill(). uvloop reports that ordinary race as ProcessLookupError; never let it
        # replace the bounded AdbError (or, during application startup, abort lifespan).
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        raise AdbError(f"adb {' '.join(args[:2])} timed out after {timeout:.0f}s") from None
    except asyncio.CancelledError:
        # Cancelling only stops this side *waiting*. The adb client keeps running and the
        # command it carries still lands on the unit, which for anything that has to be
        # undone is the worst possible outcome: a cancelled `disable` can arrive after the
        # `enable` meant to reverse it, leaving the radio off while this side believes it
        # restored. Killing the client hangs up the remote shell with it, so a command
        # that has not run yet never does -- and one that already ran necessarily ran
        # before whatever is issued next.
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        raise
    return AdbResult(
        proc.returncode or 0,
        out.decode("utf-8", "replace").strip(),
        err.decode("utf-8", "replace").strip(),
    )


async def shell(address: str, command: str, *, timeout: float = CONTROL_TIMEOUT_S) -> str:
    result = await _adb("-s", address, "shell", command, timeout=timeout)
    if result.returncode != 0:
        raise AdbError(result.stderr or f"adb shell failed ({result.returncode})")
    # The unit's shell is Android's: every line arrives with a carriage return attached.
    return result.stdout.replace("\r", "")


async def probe_shell(address: str) -> bool:
    """Bounded read-only proof of shell responsiveness; never reconnect a live listener."""
    try:
        return (await shell(address, "echo dashcam-control-ready", timeout=3.0)).strip() == (
            "dashcam-control-ready"
        )
    except AdbError:
        return False


#: How long to wait for the unit's ADB port to answer during the presence tick.
#:
#: Short on purpose. On the home LAN a unit that is there answers in single-digit
#: milliseconds, and one that is not is an ARP miss -- so this is really "how long to wait
#: before concluding the car is out".
PRESENCE_TIMEOUT_S = 0.4


def normalised_address(address: str) -> str:
    """An adb address with its port, which is the only form adb itself will match.

    ``is_listening`` supplies a default port when the setting has none, so
    ``192.168.1.122`` passes the cheap presence check -- while every other call hands the
    raw string to adb, which registers the device as ``192.168.1.122:5555`` and then
    answers ``device '192.168.1.122' not found`` for ``-s 192.168.1.122``. The poller
    therefore took the expensive branch on every tick, spent four process spawns, concluded
    OFFLINE and repeated, for as long as the setting stayed that way -- behind a UI that
    said "Car not here". One spelling everywhere removes the disagreement.
    """
    address = (address or "").strip()
    if not address or ":" in address:
        return address
    return f"{address}:{DEFAULT_ADB_PORT}"


async def is_listening(address: str) -> bool:
    """Whether anything answers on the unit's ADB port, without involving adb at all.

    The presence tick used to be three ``adb`` process spawns -- disconnect, connect,
    get-state -- every few seconds, all day, whether or not the car was within a kilometre.
    This is one socket, and making the tick cheap is what makes it affordable to look often
    enough to matter: the whole window is sixty to a hundred and twenty seconds, and at
    34 MB/s every second spent not noticing the car is ~34 MB of footage that stays on the
    card until tomorrow.

    Deliberately not a substitute for :func:`describe`. An open port says something is
    listening, not that it is authorised or that its card is mounted, so this only decides
    whether asking the expensive question is worth it.
    """
    host, _, port = address.partition(":")
    # An empty host is not "localhost" here, whatever asyncio would make of it. An
    # unconfigured address must read as "no unit", not as a connection to this container.
    if not host.strip():
        return False
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, int(port or "5555")),
            timeout=PRESENCE_TIMEOUT_S,
        )
    except (TimeoutError, OSError, ValueError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


async def reconnect(address: str, *, timeout: float = CONTROL_TIMEOUT_S) -> None:
    """Re-establish an unresponsive control channel when no maintenance proof owns it.

    Not optional and not paranoia. The unit reboots with the car, and the transport on this
    side goes stale while still *looking* connected -- ``get-state`` answers ``device`` for
    a socket that no longer reaches anything. Disconnecting first costs one round trip and
    removes a whole class of "it worked yesterday" failure.

    ``timeout`` is exposed for callers that are retrying against a budget of their own. The
    default is the full control timeout, which is right for the once-per-cycle use; a caller
    polling for a restarted daemon needs each attempt to fail *fast* enough that it gets more
    than one, and inheriting a twenty-second ceiling would spend an entire driveway window
    inside a single attempt.
    """
    control = _transport_control(address)
    async with control.lock:
        if control.preservations:
            raise TransportPreserved("Maintenance owns the existing ADB transport.")
        await _adb("disconnect", address, timeout=timeout)
        await _adb("connect", address, timeout=timeout)


#: How long adbd is given to answer a root request.
#:
#: A production build refuses in milliseconds; a debuggable one restarts, and the restart
#: is what takes the time. Generous, because this is issued once per run and the answer
#: decides whether the hotspot can be quieted for the whole window.
ROOT_TIMEOUT_S = 10.0


async def root(address: str) -> str:
    """Ask adbd to restart as root. Returns what it said, and never raises for a refusal.

    A refusal is the *expected* answer on most units and is emphatically not an error:
    ``adb root`` exits non-zero on a production build, and letting that surface as a
    failed control call would turn "this unit does not allow it" -- the ordinary case --
    into a failed transfer. Both streams are returned because the client writes the
    interesting sentence to whichever it feels like depending on version.
    """
    control = _transport_control(address)
    async with control.lock:
        if control.preservations:
            raise TransportPreserved("Maintenance owns the existing ADB transport.")
        result = await _adb("-s", address, "root", timeout=ROOT_TIMEOUT_S)
    return f"{result.stdout} {result.stderr}".strip()


async def state(address: str) -> UnitState:
    result = await _adb("-s", address, "get-state")
    text = f"{result.stdout} {result.stderr}".lower()
    if result.returncode == 0 and "device" in result.stdout:
        return UnitState.DEVICE
    if "unauthorized" in text:
        return UnitState.UNAUTHORIZED
    if "offline" in text or "not found" in text or "cannot connect" in text:
        return UnitState.OFFLINE
    return UnitState.UNKNOWN


async def resolve_source(address: str, override: str = "") -> str:
    if override.strip():
        return override.strip()
    found = (await shell(address, SOURCE_PROBE)).strip().splitlines()
    for line in found:
        if line.strip():
            return line.strip()
    raise CardNotFound("could not find DCIM/Video on any mounted volume")


async def unit_clock(address: str) -> int | None:
    """The unit's own idea of the time, in Unix seconds, or None if it will not say.

    Needed because the only evidence that a recording is still being written is its
    mtime, and that timestamp is stamped by *this* clock while the code comparing it was
    using the container's. They are not the same clock and nothing holds them together:
    the unit has no battery, no cellular radio and a hand-set clock -- the whole reason
    ``general.timezone`` exists is that its overlay prints local time with no zone -- so
    drift of minutes is ordinary. Fifteen seconds of it is enough that "skip the segment
    the camera is writing right now" never fires once.

    None rather than a guess when it cannot be read. The caller falls back to its own
    clock, which is what the comparison did unconditionally before, so an unreadable
    clock is no worse than not asking.
    """
    try:
        reply = (await shell(address, "date +%s", timeout=CONTROL_TIMEOUT_S)).strip()
    except AdbError as exc:
        log.debug("could not read the head unit's clock", error=str(exc))
        return None
    for line in reply.splitlines():
        try:
            return int(line.strip())
        except ValueError:
            continue
    return None


async def uptime(address: str) -> float | None:
    """Seconds since the unit last booted, or None when it will not say.

    The unit has no battery, so it powers up when the engine starts and its uptime *is*
    the length of the current drive. That is the one thing that tells an arrival from a
    departure without any location sense: a car pulling back onto the driveway has been
    running for the whole trip (uptime of minutes to hours), while one pulling off it has
    just booted (uptime of seconds). ``/proc/uptime``'s first field is exactly that, in
    seconds; the second is idle time and is ignored.

    None rather than a guess when it cannot be read, so a caller gating on it can choose
    to proceed rather than strand a backup on an unreadable answer.
    """
    try:
        reply = (await shell(address, "cat /proc/uptime", timeout=CONTROL_TIMEOUT_S)).strip()
    except AdbError as exc:
        log.debug("could not read the head unit's uptime", error=str(exc))
        return None
    for line in reply.splitlines():
        field = line.strip().split(" ", 1)[0]
        try:
            return float(field)
        except ValueError:
            continue
    return None


SLEEP_DEADLINE_EVIDENCE_TTL_S = 20.0
SLEEP_DEADLINE_EDGE_MAX_MS = 21_000
MAX_RUNTIME_STATUS_BYTES = 64 * 1024
_BOOT_ID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


@dataclass(frozen=True)
class SleepDeadlineEvidence:
    schema_version: int
    boot_id: str | None
    boot_count: int | None
    observed_elapsed_ms: int
    ignition_on: bool
    off_lower_elapsed_ms: int | None
    off_upper_elapsed_ms: int | None
    window_s: int | None


def parse_sleep_deadline_evidence(value: object) -> SleepDeadlineEvidence | None:
    """Validate structure only; a cached logger response never proves a live deadline."""
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        return None
    if value["schema_version"] != 1 or type(value.get("ignition_on")) is not bool:
        return None
    boot_id, boot_count = value.get("boot_id"), value.get("boot_count")
    if boot_id is not None and (not isinstance(boot_id, str) or not _BOOT_ID_RE.fullmatch(boot_id)):
        return None
    if boot_count is not None and (type(boot_count) is not int or not 0 <= boot_count <= 2**31 - 1):
        return None
    if boot_id is None and boot_count is None:
        return None
    observed = value.get("observed_elapsed_ms")
    if type(observed) is not int or not 0 <= observed <= 2**53 - 1:
        return None
    lower, upper, window = (
        value.get(key) for key in ("off_lower_elapsed_ms", "off_upper_elapsed_ms", "window_s")
    )
    if any(item is not None for item in (lower, upper, window)):
        if (
            any(type(item) is not int for item in (lower, upper, window))
            or value["ignition_on"]
            or not 0 <= lower <= upper <= observed
            or upper - lower > SLEEP_DEADLINE_EDGE_MAX_MS
            or not 1 <= window <= 3600
        ):
            return None
    return SleepDeadlineEvidence(
        1,
        boot_id.lower() if boot_id else None,
        boot_count,
        observed,
        value["ignition_on"],
        lower,
        upper,
        window,
    )


@dataclass(frozen=True)
class RuntimeObservation:
    """One read-only power snapshot, bounded by the same kernel boot identity."""

    boot_id: str | None
    uptime_s: float
    ignition_state: str
    sleep_window_s: int | None
    boot_count: int | None = None
    sleep_deadline_evidence: SleepDeadlineEvidence | None = None

    def validated_sleep_deadline(self) -> SleepDeadlineEvidence | None:
        evidence = self.sleep_deadline_evidence
        if evidence is None or self.ignition_state != "off" or evidence.ignition_on:
            return None
        if evidence.boot_id is not None and evidence.boot_id != self.boot_id:
            return None
        if evidence.boot_count is not None and evidence.boot_count != self.boot_count:
            return None
        age_ms = self.uptime_s * 1000 - evidence.observed_elapsed_ms
        if not 0 <= age_ms <= SLEEP_DEADLINE_EVIDENCE_TTL_S * 1000:
            return None
        if evidence.off_lower_elapsed_ms is None or evidence.window_s is None:
            return None
        # The firmware latches this duration at OFF. The live property describes
        # policy for the next timer and can already have changed (1200 -> 300).
        # Its absence or later value cannot rewrite the tracker's witnessed edge.
        return evidence


RUNTIME_OBSERVATION_TIMEOUT_S = 3.0
_RUNTIME_OBSERVATION_COMMAND = (
    "cat /proc/sys/kernel/random/boot_id; cat /proc/uptime; "
    "settings get global acc_status; getprop persist.sys.sleep.countdown.time; "
    "cat /proc/sys/kernel/random/boot_id"
)


def _runtime_status_command(path: str) -> str:
    if not re.fullmatch(r"/[A-Za-z0-9._/-]{1,511}", path) or ".." in path.split("/"):
        raise ValueError("unsafe logger status path")
    return (
        "printf '%s\\n' \"$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)\"; settings get global boot_count; "
        "cat /proc/uptime; settings get global acc_status; "
        "getprop persist.sys.sleep.countdown.time; printf '__DASHCAM_STATUS_START__\\n'; "
        f"if [ -f '{path}' ] && [ -r '{path}' ]; then head -c {MAX_RUNTIME_STATUS_BYTES + 1} "
        f"'{path}' 2>/dev/null; fi; printf '\\n__DASHCAM_STATUS_END__\\n'; "
        "cat /proc/uptime; settings get global acc_status; settings get global boot_count; "
        "printf '%s\\n' \"$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)\""
    )


def _parse_extended_runtime(reply: str) -> RuntimeObservation | None:
    try:
        before, status_and_after = reply.split("__DASHCAM_STATUS_START__\n")
        raw, after = status_and_after.split("\n__DASHCAM_STATUS_END__\n")
        boot, count, uptime_line, acc, window = before.splitlines()
        final_uptime, final_acc, final_count, final_boot = after.splitlines()
        before_uptime_s = float(uptime_line.split()[0])
        uptime_s = float(final_uptime.split()[0])
    except (ValueError, IndexError):
        return None
    boot, final_boot = boot.strip().lower(), final_boot.strip().lower()
    count, final_count = count.strip(), final_count.strip()
    if boot != final_boot or count != final_count or acc.strip() != final_acc.strip():
        return None
    if boot and not _BOOT_ID_RE.fullmatch(boot):
        return None
    boot_count = int(count) if re.fullmatch(r"[0-9]{1,10}", count) else None
    if boot_count is not None and boot_count > 2**31 - 1:
        return None
    if not boot and boot_count is None:
        return None
    if not (math.isfinite(uptime_s) and 0 <= before_uptime_s <= uptime_s):
        return None
    if uptime_s - before_uptime_s > RUNTIME_OBSERVATION_TIMEOUT_S:
        return None
    evidence = None
    if len(raw.encode("utf-8")) <= MAX_RUNTIME_STATUS_BYTES:
        try:
            status = json.loads(raw)
            if isinstance(status, dict):
                evidence = parse_sleep_deadline_evidence(status.get("sleep_deadline_evidence"))
        except (ValueError, RecursionError):
            pass
    seconds = int(window.strip()) if re.fullmatch(r"[0-9]{1,6}", window.strip()) else 0
    return RuntimeObservation(
        boot or None,
        uptime_s,
        {"1": "on", "0": "off"}.get(final_acc.strip(), "unknown"),
        seconds if seconds > 0 else None,
        boot_count,
        evidence,
    )


async def runtime_observation(
    address: str, *, logger_status_path: str | None = None
) -> RuntimeObservation | None:
    """Read power state without reconnecting ADB, gaining root, or changing the unit.

    Reading the boot ID on both sides rejects a mixed snapshot across a reboot. The
    property is the configured duration, not a query for the vendor's remaining timer.
    Unknown ACC/property values stay unknown rather than becoming parked or a deadline.
    """
    try:
        reply = await shell(
            address,
            _runtime_status_command(logger_status_path)
            if logger_status_path
            else _RUNTIME_OBSERVATION_COMMAND,
            timeout=RUNTIME_OBSERVATION_TIMEOUT_S,
        )
    except (AdbError, ValueError):
        return None
    if logger_status_path:
        return _parse_extended_runtime(reply)
    lines = reply.strip().splitlines()
    if len(lines) != 5:
        return None
    boot, uptime_line, acc, window, final_boot = (line.strip() for line in lines)
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", boot):
        return None
    if boot.lower() != final_boot.lower():
        return None
    try:
        uptime_s = float(uptime_line.split()[0])
    except (ValueError, IndexError):
        return None
    if not math.isfinite(uptime_s) or uptime_s < 0:
        return None
    try:
        seconds = int(window)
    except ValueError:
        seconds = 0
    return RuntimeObservation(
        boot_id=boot.lower(),
        uptime_s=uptime_s,
        ignition_state={"1": "on", "0": "off"}.get(acc, "unknown"),
        sleep_window_s=seconds if seconds > 0 else None,
    )


async def inventory(address: str, source: str) -> list[RemoteFile]:
    """List the card's recordings as ``size|name|mtime``.

    ``stat`` rather than ``ls -l`` because the output is unambiguous to parse and the field
    order is ours to choose. This is the only listing of the card we take, and it is a few
    kilobytes for a full card.

    One ``stat`` for the whole card, not one per file. The loop this replaced spawned a
    process per recording -- around 140 on a full card -- on a SoC that is not fast at
    spawning processes, and it ran inside the window rather than before it. ``stat`` takes
    as many operands as you give it, and a full card's worth of names is roughly 4 KB of
    argv, nowhere near ``ARG_MAX``. Word splitting is not a risk here even though the glob
    is unquoted: the results of pathname expansion are not field-split, so a name with a
    space in it still arrives as one operand -- and anything that does not look like one of
    the camera's own filenames is dropped below regardless.
    """
    # The trailing `exit 0` is not decoration. On an empty card `*.ts` matches nothing, so
    # the guard fails and the shell would exit non-zero -- turning "there is nothing to
    # copy" into a control-channel failure. An empty card is the *expected* steady state
    # once delete-after-verify is on, so every run after the first would have failed.
    command = f"cd '{source}' && set -- *.ts && [ -e \"$1\" ] && stat -c '%s|%n|%Y' *.ts; exit 0"
    files: list[RemoteFile] = []
    for line in (await shell(address, command)).splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        name = parts[1].strip()
        if not is_safe_name(name):
            log.warning("ignoring a card file with an unexpected name", name=name[:80])
            continue
        try:
            files.append(
                RemoteFile(name=name, size=int(parts[0]), mtime=int(parts[2]), directory=source)
            )
        except ValueError:
            continue
    return files


#: Where the camera puts a recording somebody protected, relative to ``DCIM/Video``.
#:
#: A locked clip is *moved* here rather than copied, so it disappears from the ordinary
#: listing entirely -- which meant the one recording anybody deliberately marked as worth
#: keeping was the one recording that never got backed up. It sits beside ``Video`` under
#: ``DCIM``, so it is derived from the resolved source rather than probed for separately.
LOCKED_DIRNAME = "LockVideo"


def _locked_directory(path: str) -> bool:
    return path.rstrip("/").rsplit("/", 1)[-1] == LOCKED_DIRNAME


def camera_locked(item: RemoteFile, default_directory: str = "") -> bool:
    """A recording seen in either locked listing must never be reclaimed."""
    return item.also_locked or _locked_directory(item.directory or default_directory)


async def resolve_locked(address: str, source: str) -> str:
    """The unit's locked-recording directory, or "" if it has none.

    Never raises for absence. A card with no protected clips on it is the ordinary case,
    and it must not be able to fail a window that would otherwise have copied footage.
    """
    parent, _, leaf = source.rstrip("/").rpartition("/")
    if not parent or not leaf:
        return ""
    candidate = f"{parent}/{LOCKED_DIRNAME}"
    try:
        found = (await shell(address, f"[ -d '{candidate}' ] && echo yes; exit 0")).strip()
    except AdbError as exc:
        log.debug("could not check for locked recordings", error=str(exc))
        return ""
    return candidate if found == "yes" else ""


#: How the camera names the segment it is still writing, and where it leaves it.
#:
#: The recorder writes the in-progress segment as ``pre_<start>_camera_N.ts`` in ``DCIM``
#: itself — one level above ``Video`` — pre-creates the next one as a zero-byte
#: placeholder, and finalises into ``DCIM/Video`` on close. When the power dies mid-
#: segment the finalise loses a race with the unit's three-second shutdown countdown
#: (``persist.sys.shutdown.countdown.time=3`` on this unit): the front camera usually
#: makes it, the rear often does not, and its partial stays stranded at the DCIM root —
#: valid, playable MPEG-TS (verified on the card: 0x47 sync packets and a clean PAT), of
#: exactly the footage most worth having, the last minute before the car shut off.
PARTIAL_PREFIX = "pre_"


async def list_orphan_partials(
    address: str, source: str, *, unit_now: int, min_age_s: int = 180
) -> list[RemoteFile]:
    """Cut-short recordings stranded beside ``source``'s parent, oldest first.

    Only files that are demonstrably orphans: non-zero (a zero-byte partial is a
    placeholder or a loss with nothing in it), older than *min_age_s* by the unit's own
    clock (the one that stamped them — the live segment is written continuously, so age is
    what separates the stranded from the in-flight), and named exactly the way the camera
    names its in-progress files. Absence and errors return an empty list: a card with no
    orphans is the healthy case, and rescue must never be able to fail a window.
    """
    parent, _, leaf = source.rstrip("/").rpartition("/")
    if not parent or not leaf:
        return []
    command = (
        f"cd '{parent}' && set -- {PARTIAL_PREFIX}*.ts && [ -e \"$1\" ] && "
        f"stat -c '%s|%n|%Y' {PARTIAL_PREFIX}*.ts; exit 0"
    )
    try:
        reply = await shell(address, command)
    except AdbError as exc:
        log.debug("could not look for cut-short recordings", error=str(exc))
        return []
    orphans: list[RemoteFile] = []
    for line in reply.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        name = parts[1].strip()
        if not name.startswith(PARTIAL_PREFIX) or not is_safe_name(name):
            continue
        # The rescued file is committed under the name the camera *would* have given it,
        # so that name has to be safe too — and non-empty, which a bare "pre_.ts" is not.
        if not is_safe_name(name[len(PARTIAL_PREFIX) :]):
            continue
        try:
            size, mtime = int(parts[0]), int(parts[2])
        except ValueError:
            continue
        if size <= 0 or unit_now - mtime < min_age_s:
            continue
        orphans.append(RemoteFile(name=name, size=size, mtime=mtime, directory=parent))
    orphans.sort(key=lambda f: f.mtime)
    return orphans


async def inventory_all(address: str, sources: list[str]) -> list[RemoteFile]:
    """List several directories, first listing winning any name that appears twice.

    The duplicate rule is not hypothetical housekeeping. Every downstream step keys on the
    bare filename -- the delta compares it against the footage directory, the commit maps
    it to an expected size, the delete names it back to the unit -- so two files sharing a
    name in different directories would silently become one, and whichever arrived second
    would be committed under the other's size check. This camera moves a locked clip rather
    than copying it, so it should never happen; that is exactly why it is worth refusing
    rather than trusting.
    """
    seen: dict[str, RemoteFile] = {}
    for source in sources:
        for item in await inventory(address, source):
            if item.name in seen:
                if source.rstrip("/").rsplit("/", 1)[-1] == LOCKED_DIRNAME:
                    seen[item.name] = replace(seen[item.name], also_locked=True)
                log.warning(
                    "ignoring a duplicate recording name on the card",
                    name=item.name,
                    directory=source,
                )
                continue
            seen[item.name] = item
    return list(seen.values())


async def clear_listener(address: str) -> None:
    """Kill any listener left over from a window that closed mid-transfer.

    A cut mid-transfer is the normal ending here rather than the exceptional one, so an
    orphan still holding the port is an ordinary thing to find.
    """
    with contextlib.suppress(AdbError):
        await shell(
            address,
            "for p in $(pidof nc 2>/dev/null); do kill $p 2>/dev/null; done; exit 0",
        )


async def launch_listener(
    address: str,
    source: str,
    names: list[str],
    *,
    port: int,
    timeout_s: int,
) -> asyncio.subprocess.Process | None:
    """Start ``tar c <files> | nc -l -p PORT`` and return the adb child *without waiting*.

    The obvious shape -- background it on the unit with ``setsid ... &`` and let the shell
    call return -- does not work here, and the way it fails is worth recording because it
    looks like the command failing when it is doing nothing of the sort. On this unit
    ``adb shell`` simply does not return for a backgrounded command, redirections and
    ``setsid`` notwithstanding. Measured against the live head unit: the call had not
    returned after twenty seconds, while a connection to port 9000 was answered
    immediately with a valid tar header. The listener was up and serving the whole time;
    only the local wait was stuck.

    So nothing is backgrounded remotely and nothing is awaited locally. The adb session
    stays open for the life of the transfer -- which is exactly as long as it is wanted --
    and the caller kills this process when the stream ends. ``nc -w`` bounds only the
    wait for this side to connect. The old outer ``timeout`` bounded the entire stream,
    which cut large or temporarily-slow backups off even while bytes were still moving.
    Once connected, the adb session and TCP connection are the lifetime guards instead.

    Nothing is installed on the unit for any of it. It is not rooted and does not need to
    be: Android's toybox already provides ``tar`` and ``nc``.

    The file list goes as argv. A full card is around 140 names of 30 characters, roughly
    4 KB, far inside ARG_MAX, and the camera's filenames carry no shell metacharacters --
    which :func:`_bare_list` insists on rather than assumes.
    """
    if not names:
        return None
    command = (
        f"cd '{source}' && tar c {_bare_list(names)} | nc -l -p {int(port)} -w {int(timeout_s)}"
    )
    return await asyncio.create_subprocess_exec(
        adb_path(),
        "-s",
        address,
        "shell",
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


async def stop_listener(proc: asyncio.subprocess.Process | None) -> bool:
    """End the adb session carrying the listener. True if it was still running.

    The return value is free diagnostics, and it answers a question the logs could not
    previously answer at all. The adb session *is* the listener's lifetime, so finding it
    still alive means the unit was still serving when this side stopped reading -- the car
    pulled away, the ordinary ending this whole design expects. Finding it already exited
    means the **unit** stopped first: ``tar`` failed, ``nc`` died, or the remote ``timeout``
    fired. Both used to surface as the identical "the stream ended with N file(s) still to
    come", which is the one message that gives an operator nowhere to look.
    """
    if proc is None or proc.returncode is not None:
        return False
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(TimeoutError, Exception):
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    return True


#: Tells the browser which application asked, so it reuses that application's tab.
#:
#: Without it every transfer opened another tab, and they accumulate for as long as the
#: unit is up -- three pulls left three tabs of the same page on a screen nobody is going
#: to tidy up. Passing a stable id makes the browser keep one tab per application and
#: navigate it instead, which is both the fix and the refresh: measured on the unit, three
#: intents produced three tabs without it and one with it, and re-firing the *same* URL
#: reloaded that tab rather than merely focusing it.
#:
#: The extra is ``android.provider.Browser.EXTRA_APPLICATION_ID``, spelled out because this
#: is a shell command rather than a linked constant. Chrome honours it; a vendor browser
#: that does not will ignore an unknown extra rather than fail.
BROWSER_APPLICATION_ID_EXTRA = "com.android.browser.application_id"

#: The id itself. Any stable string works -- it is a grouping key, not a real package -- and
#: this one is a plain identifier so it carries no shell metacharacters into the command.
APPLICATION_ID = "com.dashcam.analyser"

# The production unit resolves web VIEW intents to Chrome.  The display path is deliberately
# package-specific at verification time: a successful ``am start`` only means Android accepted
# the intent, not that the parked car's screen actually changed.
CHROME_PACKAGE = "com.android.chrome"


async def show_url(address: str, url: str) -> str:
    """Open a web page on the unit's own screen. Returns "" on success, or why not.

    The return value is for the Test button on the Backup page and nothing else. The
    transfer path ignores it, and must: see below.

    This is how the car shows what is being copied, and without installing anything it is
    the only way to show a real progress bar. AOSP's ``cmd notification post`` cannot: its
    shell command has no ``setProgress``, no ``setOngoing`` and no ``setOnlyAlertOnce``, so
    a notification could only ever be plain text that re-alerts on every update. The app
    already serves a live Backup page, so pointing the unit's browser at it costs nothing
    and stays in step with the dashboard by construction.

    Never raises. A unit with no browser answers "Error: Activity not started, unable to
    resolve Intent", and a courtesy on the car's screen has no business turning a working
    transfer into a failed one -- which is why the transfer path discards what comes back
    rather than checking it.
    """
    if not is_safe_url(url):
        log.warning("refusing to open a URL that is not a plain web address", url=url[:120])
        return "That is not a plain web address."
    try:
        # `-d` rather than a component: an implicit VIEW intent lets whatever browser the
        # vendor shipped answer, instead of this needing to know its package name.
        reply = await shell(
            address,
            f"am start -a android.intent.action.VIEW -d '{url}' "
            f"--es {BROWSER_APPLICATION_ID_EXTRA} '{APPLICATION_ID}'",
            timeout=10.0,
        )
    except AdbError as exc:
        log.warning("could not open the backup page on the head unit", error=str(exc))
        return f"Could not reach the head unit: {exc}"
    # `am` reports "no browser" on stdout with a zero exit status, so the return code alone
    # would call that a success and leave nobody any the wiser about a blank screen.
    if "Error" in reply:
        log.warning("the head unit would not open the backup page", reply=reply[:200])
        return f"The head unit refused to open it: {reply[:200]}"
    return ""


async def chrome_is_foreground(address: str) -> bool:
    """Whether Chrome is the visible activity on the head unit.

    ``am start`` can succeed while a launcher, vendor overlay or stale task remains in front.
    This uses Android's foreground-window report rather than treating intent acceptance as a
    visual result.  It is best-effort because the caller must never hold up footage for a
    courtesy display.
    """

    # The resumed *activity*, not the focused *window*. This used to read
    # ``dumpsys window windows`` for ``mCurrentFocus``, and that is a window: with CarPlay
    # connected the vendor app keeps a floating overlay window that holds focus while our
    # page is plainly the thing on screen, so the check said "not visible" for nearly every
    # run, the display path re-fired its VIEW intent -- a full reload plus Chrome's tab
    # strip flashing -- on every retry and every hold tick, and the operator watched the
    # page refresh itself for the whole backup. ``topResumedActivity`` is what Android
    # itself considers on top, and overlays do not move it.
    try:
        reply = await shell(
            address,
            "dumpsys activity activities | grep -E 'topResumedActivity=|mResumedActivity=|mFocusedApp='",
            timeout=6.0,
        )
    except AdbError as exc:
        log.warning("could not verify Chrome on the head unit", error=str(exc))
        return False
    for line in reply.splitlines():
        if "topResumedActivity=" in line or "mResumedActivity=" in line:
            return CHROME_PACKAGE in line
    # An older build that prints neither: fall back to the focused app line.
    return any("mFocusedApp=" in line and CHROME_PACKAGE in line for line in reply.splitlines())


#: The vendor CarPlay app, and what the car's screen belongs to when nothing is copying.
#:
#: Named here rather than taken from :mod:`app.ingest.radios` because this module may not
#: import that one, and because the two uses are different: there it is a package whose
#: build is attested before a radio is touched, here it is simply whose screen this is.
CARPLAY_PACKAGE = "com.zjinnova.zlink"


async def foreground_package(address: str) -> str:
    """The package of the visible activity, or ``""`` if it cannot be read.

    The resumed *activity*, not the focused *window* -- see :func:`chrome_is_foreground`
    for why that distinction cost a whole feature once.
    """
    try:
        reply = await shell(
            address,
            "dumpsys activity activities | grep -E 'topResumedActivity=|mResumedActivity=|mFocusedApp='",
            timeout=6.0,
        )
    except AdbError as exc:
        log.warning("could not read the head unit's foreground app", error=str(exc))
        return ""
    for line in reply.splitlines():
        if "topResumedActivity=" in line or "mResumedActivity=" in line:
            match = _FOREGROUND_COMPONENT.search(line)
            if match:
                return match.group(1)
    for line in reply.splitlines():
        if "mFocusedApp=" in line:
            match = _FOREGROUND_COMPONENT.search(line)
            if match:
                return match.group(1)
    return ""


#: ``u0 com.example/.Activity`` out of a dumpsys activity line.
_FOREGROUND_COMPONENT = re.compile(r"u0 ([A-Za-z0-9_.]+)/")


async def hand_screen_back(address: str, package: str = CARPLAY_PACKAGE) -> bool:
    """Put *package* back in front of the backup page. Never raises.

    The backup page is opened over whatever the car was showing, and on this unit that is
    the vendor CarPlay app. Closing the transfer used to mean cancelling the task that kept
    the page there -- which stops it being *re-raised*, and leaves it exactly where it was.
    So the car sat on a finished progress bar until somebody touched the screen, and, far
    more to the point, went to sleep that way: the observed effect is that Bluetooth does
    not pair with the driver's phone while the browser owns the foreground, so CarPlay does
    not come up on the next drive even though both radios were restored correctly.

    The launcher activity is resolved rather than hard-coded. It is currently
    ``…features.main.MainActivity``, and a name learned from one build of a vendor app is
    the kind of thing that is right until the day it is not; ``monkey`` is the fallback for
    a build where resolution fails, since it needs only the package.

    Best-effort by contract, like everything else that touches the car's screen: the
    footage is already home by the time this runs.
    """
    component = ""
    try:
        reply = await shell(
            address,
            f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}",
            timeout=8.0,
        )
        for line in reply.splitlines():
            candidate = line.strip()
            if candidate.startswith(f"{package}/"):
                component = candidate
                break
    except AdbError as exc:
        log.warning("could not resolve the CarPlay app's launcher", error=str(exc))

    commands = []
    if component:
        commands.append(f"am start -n {component}")
    commands.append(f"monkey -p {package} -c android.intent.category.LAUNCHER 1")
    for command in commands:
        try:
            reply = await shell(address, command, timeout=10.0)
        except AdbError as exc:
            log.warning("could not hand the screen back to CarPlay", error=str(exc))
            continue
        if "Error" in reply or "No activities found" in reply:
            continue
        if await foreground_package(address) == package:
            log.info("handed the car's screen back to CarPlay after the transfer")
            return True
    log.warning(
        "could not put CarPlay back in front of the backup page; "
        "the unit may sleep showing the browser",
        package=package,
    )
    return False


#: The unit's own ignition line, as ``settings global acc_status`` reports it.
#:
#: Measured on the live unit: ``1`` with the engine on, flipping to ``0`` within a second
#: of it going off while the unit is still awake and on the network. That window -- awake,
#: reachable, engine off -- is the only moment it can be observed, and it is what makes
#: touching the unit's power state safe to automate.
PARKED = "0"

#: How long the unit stays awake after the ignition goes off, in seconds.
#:
#: The single most valuable thing found on this device. It drives an on-screen countdown
#: and **the radio stays up for the whole of it**, so it is the only lever that changes how
#: much footage a park is worth: at the shipped value of 3 the unit was gone before
#: anything could connect, at 60 it stayed reachable for the full minute.
SLEEP_COUNTDOWN_PROP = "persist.sys.sleep.countdown.time"


async def is_parked(address: str) -> bool:
    """Whether the ignition is off, according to the unit's own ACC line.

    Conservative by construction: anything other than a clear ``0`` reads as *not* parked.
    Its callers suspend the head unit, and the cost of being wrong in that direction is
    blanking the screen -- and possibly the recorder -- on somebody who is driving. A
    failed read, an unexpected value, or a control channel that has gone away all mean
    "leave it alone".
    """
    try:
        answer = (await shell(address, "settings get global acc_status", timeout=10.0)).strip()
    except AdbError as exc:
        log.debug("could not read the ignition state", error=str(exc))
        return False
    return answer == PARKED


async def ignition_state(address: str, *, timeout: float = 10.0) -> str:
    """``"on"``, ``"off"`` or ``"unknown"`` -- the ACC line, reported as it is.

    :func:`is_parked` folds the unclear cases into "being driven" because its callers blank
    the screen. The backup gate keeps the same pessimism -- it starts a copy only on a clear
    ``"off"`` -- but it wants to *say why* it is holding, and "the ignition is on" and "the
    ignition could not be read" are different things to tell the operator. Hence three
    values rather than a boolean.
    """
    try:
        answer = (await shell(address, "settings get global acc_status", timeout=timeout)).strip()
    except AdbError as exc:
        log.debug("could not read the ignition state", error=str(exc))
        return "unknown"
    if answer == "1":
        return "on"
    if answer == PARKED:
        return "off"
    return "unknown"


async def sleep_countdown(address: str) -> int:
    """How many seconds the unit currently stays awake after ignition-off. 0 if unknown."""
    try:
        answer = (await shell(address, f"getprop {SLEEP_COUNTDOWN_PROP}", timeout=10.0)).strip()
        return int(answer)
    except (AdbError, ValueError):
        return 0


async def set_sleep_countdown(address: str, seconds: int) -> bool:
    """Set how long the unit stays awake after the ignition goes off.

    Writable from an ordinary shell because this unit runs SELinux ``Permissive``; there is
    no root involved. Verified by reading it back rather than trusting the exit status,
    because ``setprop`` says nothing at all when it is refused.
    """
    wanted = max(1, int(seconds))
    try:
        await shell(address, f"setprop {SLEEP_COUNTDOWN_PROP} {wanted}", timeout=10.0)
    except AdbError as exc:
        log.debug("could not set the sleep countdown", error=str(exc))
        return False
    return await sleep_countdown(address) == wanted


async def sleep_unit(address: str) -> str:
    """Suspend the head unit now. Returns "" on success, or why not.

    ``svc power forcesuspend`` rather than a vendor broadcast: it is documented, it is what
    the platform itself uses, and it does not depend on guessing at an unexported receiver.

    Never raises. Failing to sleep the unit costs a little of the car's battery; it must
    not be able to turn a completed transfer into a failed run, and the countdown expiring
    is the backstop for everything this misses.
    """
    try:
        reply = await shell(address, "svc power forcesuspend", timeout=10.0)
    except AdbError as exc:
        # The ordinary outcome: suspending takes down the link the command arrived on, so
        # the call dies rather than answering. That is it working.
        log.debug("the link dropped while suspending the head unit", error=str(exc))
        return ""
    if "Error" in reply or "Exception" in reply:
        return reply[:200]
    return ""


async def delete(address: str, source: str, names: list[str]) -> int:
    """Remove files from the unit. Only ever called for verified, committed copies.

    Every name is quoted and format-checked first. Unquoted, one unexpected filename on
    the card turns a targeted delete into a broad one -- ``a b.ts`` removes two files, and
    a name containing ``*`` removes everything matching it.
    """
    if not names or _locked_directory(source):
        return 0
    await shell(address, f"cd '{source}' && rm -f {_quoted_list(names)}")
    return len(names)


async def delete_if_unchanged(address: str, source: str, items: list[RemoteFile]) -> int:
    """Delete only recordings whose size and mtime still match the inventory.

    A filename is not an identity. The recorder can recycle or replace a segment between
    inventory/copy and reclaim; deleting that path unconditionally would erase bytes the
    server never received. Each comparison and unlink execute in one remote shell so no
    extra control round trip is needed per file. A changed or vanished file is retained.
    """
    if not items or _locked_directory(source):
        return 0
    if any(ch in source for ch in "'\r\n"):
        raise AdbError(
            f"refusing to put an unexpected source path into a shell command: {source!r}"
        )

    clauses: list[str] = []
    for item in items:
        if camera_locked(item):
            continue
        name = _checked(item.name)
        expected = f"{item.size}|{item.mtime}"
        clauses.append(
            f"[ \"$(stat -c '%s|%Y' '{name}' 2>/dev/null)\" = '{expected}' ] "
            f"&& rm -f '{name}' && echo deleted"
        )
    if not clauses:
        return 0
    # The explicit exit is load-bearing: without it, a failed ``cd`` followed by the
    # semicolon-separated later clauses would inspect and delete in the shell's original
    # directory. Failure returns no deletion acknowledgements and therefore retains all.
    reply = await shell(address, f"cd '{source}' || exit 0; " + "; ".join(clauses) + "; exit 0")
    return sum(line.strip() == "deleted" for line in reply.splitlines())


@dataclass(frozen=True, slots=True)
class VerifiedRemoteFile:
    """A full-content proof bound to one unit, directory and pinned file identity."""

    address: str
    source: str
    name: str
    size: int
    mtime: int
    identity: str
    sha256: str


_VERIFIED_STAT_FORMAT = "%d|%i|%s|%Y|%Z|%y|%z"
_VERIFIED_TIMESTAMP = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{9} [+-]\d{4}"
_VERIFIED_IDENTITY = re.compile(
    rf"\d{{1,20}}\|\d{{1,20}}\|\d{{1,20}}\|\d{{1,20}}\|\d{{1,20}}\|"
    rf"{_VERIFIED_TIMESTAMP}\|{_VERIFIED_TIMESTAMP}"
)
_VERIFIED_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERIFIED_DIRECTORY = re.compile(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")


def _verified_remote_inputs(source: str, item: RemoteFile) -> tuple[str, str]:
    if not _VERIFIED_DIRECTORY.fullmatch(source) or any(
        part in {".", ".."} for part in source.split("/")
    ):
        raise AdbError("refusing an unsafe verified-delete source path")
    if item.directory and item.directory != source:
        raise AdbError("verified-delete source does not match the inventory")
    name = _checked(item.name)
    if (
        type(item.size) is not int
        or item.size <= 0
        or type(item.mtime) is not int
        or item.mtime < 0
    ):
        raise AdbError("verified-delete requires a nonempty inventoried recording")
    return source, name


def _matches_verified_identity(identity: str, item: RemoteFile) -> bool:
    if not _VERIFIED_IDENTITY.fullmatch(identity):
        return False
    _device, inode, size, mtime, _ctime, _modified, _changed = identity.split("|")
    return int(inode) > 0 and int(size) == item.size and int(mtime) == item.mtime


def _pinned_remote_probe(name: str) -> str:
    # /proc/$$ names the owning shell, including when stat/sha256sum run in children.
    # Opening an fd pins the hashed inode if the recorder replaces its pathname.
    return (
        f"[ -f '{name}' ] && [ ! -L '{name}' ] || exit 0; "
        f"before=$(stat -c '{_VERIFIED_STAT_FORMAT}' '{name}' 2>/dev/null) || exit 0; "
        f"exec 7<'{name}' || exit 0; "
        f"[ \"$(stat -L -c '{_VERIFIED_STAT_FORMAT}' /proc/$$/fd/7 2>/dev/null)\" "
        '= "$before" ] || exit 0; '
    )


def _pinned_remote_unchanged(name: str) -> str:
    return (
        f"[ -f '{name}' ] && [ ! -L '{name}' ] && "
        f"[ \"$(stat -c '{_VERIFIED_STAT_FORMAT}' '{name}' 2>/dev/null)\" = \"$before\" ] && "
        f"[ \"$(stat -L -c '{_VERIFIED_STAT_FORMAT}' /proc/$$/fd/7 2>/dev/null)\" "
        '= "$before" ]'
    )


async def locked_digest(address: str, item: RemoteFile, *, timeout: float = 15.0) -> str | None:
    """Read a complete incident checksum, never a deletion token.

    A name in both directories is ambiguous. Do not authenticate the ordinary
    file as a substitute for the driver-protected one.
    """
    if item.also_locked or not camera_locked(item) or not math.isfinite(timeout) or timeout <= 0:
        return None
    source, name = _verified_remote_inputs(item.directory, item)
    command = (
        f"cd '{source}' || exit 0; "
        + _pinned_remote_probe(name)
        + "sum=$(sha256sum <&7 2>/dev/null) || exit 0; "
        + _pinned_remote_unchanged(name)
        + ' && printf \'%s\\n%s\\n\' "$before" "$sum"; exit 0'
    )
    try:
        reply = await shell(address, command, timeout=timeout)
    except (AdbError, TimeoutError):
        return None
    lines = reply.splitlines()
    if len(lines) != 2 or not _matches_verified_identity(lines[0], item):
        return None
    digest, separator, filename = lines[1].partition("  ")
    if not separator or filename != "-" or not _VERIFIED_SHA256.fullmatch(digest):
        return None
    return digest


async def verify_remote_file(
    address: str,
    source: str,
    item: RemoteFile,
    expected_sha256: str,
    *,
    timeout: float = 10.0,
) -> VerifiedRemoteFile | None:
    """Hash one pinned regular file fully; this read-only phase never deletes anything.

    Unsupported stat precision, command failure, mutation or timeout preserves the file.
    The caller must revalidate its pinned local copy before passing this proof to deletion.
    """
    source, name = _verified_remote_inputs(source, item)
    if not _VERIFIED_SHA256.fullmatch(expected_sha256):
        raise AdbError("verified-delete requires an exact SHA-256 digest")
    if not math.isfinite(timeout) or timeout <= 0:
        return None
    command = (
        f"cd '{source}' || exit 0; "
        + _pinned_remote_probe(name)
        + "sum=$(sha256sum <&7 2>/dev/null) || exit 0; "
        + f'[ "$sum" = "{expected_sha256}  -" ] || exit 0; '
        + _pinned_remote_unchanged(name)
        + f" && printf 'dashcam-verified:%s\\n{expected_sha256}\\n' \"$before\"; exit 0"
    )
    try:
        reply = await shell(address, command, timeout=timeout)
    except (AdbError, TimeoutError):
        return None
    lines = reply.splitlines()
    if len(lines) != 2 or not lines[0].startswith("dashcam-verified:"):
        return None
    identity = lines[0].removeprefix("dashcam-verified:")
    if lines[1] != expected_sha256 or not _matches_verified_identity(identity, item):
        return None
    return VerifiedRemoteFile(
        normalised_address(address), source, name, item.size, item.mtime, identity, expected_sha256
    )


async def delete_verified_remote_file(
    address: str,
    source: str,
    item: RemoteFile,
    verified: VerifiedRemoteFile,
    *,
    timeout: float = 10.0,
) -> bool:
    """Recheck one full-hash proof after local verification, then unlink that member.

    A second full hash catches rewrites even when FAT timestamps have coarse precision;
    the pinned inode and before/after metadata checks also reject path replacement.
    A shell stat/unlink still has the platform's inherent final pathname race; callers
    restrict this to closed recordings while retaining their verified local copy.
    """
    source, name = _verified_remote_inputs(source, item)
    if (
        camera_locked(item, source)
        or (verified.address, verified.source, verified.name, verified.size, verified.mtime)
        != (normalised_address(address), source, name, item.size, item.mtime)
        or not _VERIFIED_SHA256.fullmatch(verified.sha256)
        or not _matches_verified_identity(verified.identity, item)
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        return False
    command = (
        f"cd '{source}' || exit 0; "
        + _pinned_remote_probe(name)
        + f'[ "$before" = "{verified.identity}" ] || exit 0; '
        + "sum=$(sha256sum <&7 2>/dev/null) || exit 0; "
        + f'[ "$sum" = "{verified.sha256}  -" ] || exit 0; '
        + _pinned_remote_unchanged(name)
        + f" && rm -f '{name}' && printf 'dashcam-verified-deleted\\n'; exit 0"
    )
    try:
        return (
            await shell(address, command, timeout=timeout)
        ).strip() == "dashcam-verified-deleted"
    except (AdbError, TimeoutError):
        return False


async def describe(address: str, override: str = "") -> UnitInfo:
    """Discover the card without interrupting a responsive or maintenance-owned channel."""
    info = UnitInfo(address=address)
    try:
        info.state = await state(address)
    except AdbError:
        pass
    responsive = info.online and await probe_shell(address)
    if not responsive:
        if transport_preserved(address):
            if info.online:
                info.state = UnitState.OFFLINE
            return info
        try:
            await reconnect(address)
        except TransportPreserved:
            # A hold can acquire ownership while the initial read-only probe awaits.
            # The reconnect checks the same lock before issuing either ADB command.
            if info.online:
                info.state = UnitState.OFFLINE
            return info
        info.state = await state(address)
        if info.online and not await probe_shell(address):
            info.state = UnitState.OFFLINE
    if info.online:
        try:
            info.source = await resolve_source(address, override)
        except AdbError as exc:
            # Recorded rather than swallowed. Reporting a present, authorised unit with an
            # unmounted or reformatted card as "not on the network" points the operator at
            # the wiring when the problem is the card.
            info.card_error = str(exc)
            log.warning("unit is online but its card could not be located", error=str(exc))
    return info
