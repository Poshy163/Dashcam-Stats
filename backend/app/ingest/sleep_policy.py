"""Keep the head unit's vendor sleep working, and let it sleep once a parked backup is done.

Both jobs run from the poller's idle hook, while the unit is home and nothing is copying.

**Repair the sleep settings.** The vendor's power dialog picks between its sleep countdown
(``persist.sys.sleep.countdown.time``, 1200 s here) and a 3-second shutdown countdown from
two persistent properties. A software reboot with the ignition off reset both to ``false``
on 30 Nov 2026, and the next key-off showed "3s" instead of "1194 seconds". Each one found
exactly ``false`` is set back to ``true``. A missing property (another firmware) or any
other value is left alone.

**Sleep after the backup.** The countdown is latched at ignition-off, so the unit used to
stay awake and hot for the rest of its 20 minutes after a backup that took five. Once the
poller has finished the visit's passes (the arrival backup and the pass that collects the
drive's tail), nothing is left to copy and both radios are back on, the unit is put to
sleep through the vendor's own countdown-end path: the same ``system_sleep_status`` write
and broadcast that ``PowerDialogManager`` sends when its countdown reaches zero. The vendor
saves the radio states at that moment and restores them on the next ignition, which is why
both must be on first. The camera stops recording the parked car then, as it does when the
countdown ends; the footage it would have added is what the parked-session rule deletes.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.logging import get_logger
from app.ingest import adb
from app.ingest.models import RunState, ingest_setting
from app.ingest.status import get_status

log = get_logger(__name__)

SLEEP_PROPERTIES = ("persist.sys.state.system_sleep", "persist.sys.support.system_sleep_new")
ACC_LINE = "/sys/devices/platform/qc_gpios_manager/gpio_det_acc"

REPAIR_INTERVAL_S = 300.0
SLEEP_CHECK_INTERVAL_S = 20.0
#: A short pause after the latest pass. Not longer: a drained card is re-checked every
#: 30 seconds and each re-check counts as a finished run.
SETTLE_AFTER_BACKUP_S = 20.0
#: The drive's last segment closes within a minute of ignition-off and the poller picks
#: it up within the next half minute. Never sleep before it can have been collected.
MIN_IGNITION_OFF_S = 150.0
#: With less than this left, the vendor countdown will sleep the unit itself.
MIN_COUNTDOWN_LEFT_S = 60.0
#: How long the unit has to drop off the network after the request.
VERIFY_WINDOW_S = 30.0
VERIFY_POLL_S = 2.5
#: After a refused request, before asking again.
REFUSED_BACKOFF_S = 600.0
#: After a request the unit honoured, before putting it back to sleep if something
#: (the vendor's motion wake, observed 30 Nov) wakes it again while still parked.
REWAKE_GRACE_S = 120.0
#: Requests allowed in one stay. A stay ends long before this much quiet: the vendor
#: countdown sleeps the unit within 20 minutes of ignition-off whatever happens here.
MAX_ATTEMPTS_PER_STAY = 4
STAY_RESET_S = 1800.0
SLEEP_TASK = "ingest-sleep-after-backup"

_last_repair: dict[str, float] = {}
_last_check: dict[str, float] = {}
_tasks: set[asyncio.Task[object]] = set()


@dataclass
class _Episode:
    attempts: int = 0
    last_at: float = 0.0
    last_outcome: str = ""


_episodes: dict[str, _Episode] = {}


def _episode(address: str, now: float) -> _Episode:
    episode = _episodes.get(address)
    if episode is None or now - episode.last_at > STAY_RESET_S:
        episode = _episodes[address] = _Episode()
    return episode


def repair_command() -> str:
    """Set each sleep property that reads exactly ``false`` back to ``true``."""
    keys = " ".join(SLEEP_PROPERTIES)
    return (
        f"for key in {keys}; do "
        'value="$(getprop "$key")"; '
        'if [ "$value" = false ]; then setprop "$key" true; '
        'echo "$key false $(getprop "$key")"; fi; '
        "done; echo checked"
    )


def parse_repair(reply: str) -> tuple[list[str], list[str]]:
    """``(repaired, refused)`` property names from :func:`repair_command`'s output."""
    repaired: list[str] = []
    refused: list[str] = []
    for line in reply.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] in SLEEP_PROPERTIES and parts[1] == "false":
            (repaired if parts[2] == "true" else refused).append(parts[0])
    return repaired, refused


async def repair(address: str) -> list[str]:
    try:
        reply = await adb.shell(address, repair_command(), timeout=10.0)
    except (adb.AdbError, OSError):
        log.debug("could not check the unit's sleep settings")
        return []
    if "checked" not in reply:
        return []
    repaired, refused = parse_repair(reply)
    if repaired:
        log.warning(
            "restored the unit's sleep settings; something had switched it to the 3-second "
            "shutdown countdown",
            properties=repaired,
        )
    if refused:
        log.warning("the unit refused a sleep-settings repair", properties=refused)
    return repaired


def sleep_command(*, acc_line: str = ACC_LINE) -> str:
    """Check on the unit itself, then send the vendor sleep. Prints one word.

    The checks are repeated here rather than trusted from the server's last view: the
    ignition (both the vendor's flag and the hardware line), that the unit is not already
    going to sleep, and both radios on. A failed broadcast leaves ``system_sleep_status``
    as the vendor expects it.
    """
    return (
        '[ "$(settings get global acc_status 2>/dev/null)" = 0 ] || { echo acc_on; exit 0; }; '
        f'if [ -r {acc_line} ]; then [ "$(cat {acc_line} 2>/dev/null)" = 0 ] || '
        "{ echo hardware_acc_on; exit 0; }; fi; "
        '[ "$(settings get global system_sleep_status 2>/dev/null)" = 0 ] || '
        "{ echo already_sleeping; exit 0; }; "
        '[ "$(settings get global bluetooth_on 2>/dev/null)" = 1 ] || '
        "{ echo bluetooth_off; exit 0; }; "
        '[ "$(ip -o -4 addr show wlan2 2>/dev/null | wc -l)" -ge 1 ] || '
        "{ echo hotspot_off; exit 0; }; "
        "settings put global system_sleep_status 1 || { echo status_refused; exit 0; }; "
        "am broadcast -a com.zqc.action.system_sleep -f 0x10000020 "
        "--es reason zqc.power_acc >/dev/null 2>&1 || "
        "{ settings put global system_sleep_status 0; echo broadcast_failed; exit 0; }; "
        "echo sent"
    )


def ignition_off_for_s(snapshot: dict[str, object], now: datetime | None = None) -> float | None:
    """Seconds since the ignition went off, or ``None`` if the server cannot say."""
    raw = snapshot.get("ignition_off_at")
    if isinstance(raw, str) and raw:
        try:
            off_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            off_at = None
        if off_at is not None and off_at.tzinfo is not None:
            return ((now or datetime.now(UTC)) - off_at).total_seconds()
    window, remaining = (
        snapshot.get("sleep_window_seconds"),
        snapshot.get("sleep_countdown_remaining_s"),
    )
    if isinstance(window, int | float) and isinstance(remaining, int | float):
        return float(window) - float(remaining)
    return None


def blocked_reason(
    snapshot: dict[str, object],
    *,
    running: bool,
    visit_complete: bool,
    since_finished_s: float,
    maintenance_active: bool,
    radios_pending: bool,
) -> str | None:
    """Why the unit must not be put to sleep now, or ``None`` when the server agrees."""
    if not snapshot.get("unit_online"):
        return "offline"
    if running:
        return "copying"
    if snapshot.get("state") not in (RunState.OK.value, RunState.IDLE.value):
        return "last_backup_unfinished"
    if not visit_complete:
        return "visit_in_progress"
    if not snapshot.get("backlog_known") or snapshot.get("backlog_files"):
        return "footage_remaining"
    # Newly closed files may still be inside the age guard and aren't in backlog.
    if snapshot.get("active_skipped"):
        return "footage_settling"
    if snapshot.get("obd_inventory_clear") is False:
        return "obd_pending"
    if snapshot.get("policy_deferred_files"):
        return "footage_deferred"
    if snapshot.get("ignition_state") != "off" or not snapshot.get("unit_observation_fresh"):
        return "ignition_not_off"
    if snapshot.get("radio_quieting_hold"):
        return "radios_held"
    if radios_pending:
        return "radio_restore_pending"
    if maintenance_active:
        return "maintenance_hold"
    if since_finished_s < SETTLE_AFTER_BACKUP_S:
        return "settling"
    off_for = ignition_off_for_s(snapshot)
    if off_for is None or off_for < MIN_IGNITION_OFF_S:
        return "drive_tail"
    remaining = snapshot.get("sleep_countdown_remaining_s")
    if isinstance(remaining, int | float) and remaining < MIN_COUNTDOWN_LEFT_S:
        return "countdown_ending"
    return None


def _episode_allows(episode: _Episode, now: float) -> bool:
    if episode.attempts >= MAX_ATTEMPTS_PER_STAY:
        return False
    if episode.last_outcome == "refused":
        return now - episode.last_at >= REFUSED_BACKOFF_S
    if episode.last_outcome == "slept":
        return now - episode.last_at >= REWAKE_GRACE_S
    return True


async def _radios_pending() -> bool:
    from app.core.settings_service import get_settings_service
    from app.ingest import radio_coordinator, radios

    try:
        if str(get_settings_service().get_nowait(radios.MARKER_KEY) or "").strip():
            return True
        return await radio_coordinator.pending_recovery_address() is not None
    except Exception:
        # Unknown is not clear: leave the vendor countdown to do it.
        return True


def _maintenance_active() -> bool:
    from app.ingest.maintenance import get_controller

    try:
        return bool(get_controller().snapshot().get("active"))
    except Exception:
        return True


async def _verify(address: str) -> str:
    """``slept`` once the unit leaves the network; ``refused`` if it never does."""
    deadline = time.monotonic() + VERIFY_WINDOW_S
    while time.monotonic() < deadline:
        await asyncio.sleep(VERIFY_POLL_S)
        if not await adb.is_listening(address):
            return "slept"
    try:
        reply = await adb.shell(
            address,
            'status="$(settings get global system_sleep_status)"; '
            '[ "$status" = 1 ] && settings put global system_sleep_status 0; echo "$status"',
            timeout=8.0,
        )
    except (adb.AdbError, OSError):
        # Answering the port but not a shell is the middle of going down.
        return "slept"
    return "refused" if reply.strip() in {"1", "0"} else "unknown"


async def sleep_after_backup(address: str) -> str:
    """Ask the unit to sleep and report what happened. Never raises for the unit's state."""
    episode = _episode(address, time.monotonic())
    try:
        reply = (await adb.shell(address, sleep_command(), timeout=15.0)).strip()
    except (adb.AdbError, OSError):
        # The broadcast can take the connection down before "sent" is flushed.
        reply = "sent"
    word = reply.splitlines()[-1].strip() if reply else "sent"
    if word != "sent":
        # A precondition the unit reported, not an attempt: try again on a later tick.
        log.debug("the unit is not ready to sleep after the backup", reason=word)
        return word
    episode.attempts += 1
    episode.last_at = time.monotonic()
    outcome = await _verify(address)
    episode.last_outcome = outcome
    episode.last_at = time.monotonic()
    if outcome == "slept":
        log.info("put the head unit to sleep after the backup finished")
    else:
        log.warning(
            "the head unit did not go to sleep after the backup; its own countdown still runs",
            outcome=outcome,
            attempt=episode.attempts,
        )
    return outcome


async def _consider_sleep(address: str, visit_complete: bool) -> str | None:
    try:
        return await _decide_and_sleep(address, visit_complete)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("sleep-after-backup check failed", error=type(exc).__name__)
        return "error"


async def _decide_and_sleep(address: str, visit_complete: bool) -> str | None:
    # The durable radio lookup can yield to a manual run or the ignition webhook.
    # Take the live snapshot after it, just before the final synchronous checks.
    radios_pending = await _radios_pending()
    status = get_status()
    snapshot = status.snapshot()
    reason = blocked_reason(
        snapshot,
        running=status.running,
        visit_complete=visit_complete,
        since_finished_s=status.since_finished(),
        maintenance_active=_maintenance_active(),
        radios_pending=radios_pending,
    )
    if reason is not None:
        return reason
    now = time.monotonic()
    if not _episode_allows(_episode(address, now), now):
        return "attempts_spent"
    return await sleep_after_backup(address)


def _spawn(coro, name: str) -> None:
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def busy() -> bool:
    """A sleep request is being checked, sent or verified; start no new pass meanwhile."""
    return any(task.get_name() == SLEEP_TASK and not task.done() for task in _tasks)


def on_unit_present(address: str, *, visit_complete: bool = False) -> None:
    """Called on idle poll ticks while the unit is home. Throttled; never blocks.

    ``visit_complete`` is the poller's judgement that this visit has copied everything it
    is going to while the car stays parked.
    """
    if adb.optional_requests_deferred(address):
        return
    now = time.monotonic()
    if bool(ingest_setting("repair_sleep_settings")) and (
        now - _last_repair.get(address, -REPAIR_INTERVAL_S) >= REPAIR_INTERVAL_S
    ):
        _last_repair[address] = now
        _spawn(repair(address), "ingest-sleep-repair")
    if not bool(ingest_setting("sleep_after_backup")):
        return
    if get_status().ignition_state != "off":
        return
    if now - _last_check.get(address, -SLEEP_CHECK_INTERVAL_S) < SLEEP_CHECK_INTERVAL_S:
        return
    if not visit_complete or busy():
        return
    _last_check[address] = now
    _spawn(_consider_sleep(address, visit_complete), SLEEP_TASK)


async def shutdown() -> None:
    for task in list(_tasks):
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    _tasks.clear()
    _last_repair.clear()
    _last_check.clear()
    _episodes.clear()
