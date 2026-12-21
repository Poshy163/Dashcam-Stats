"""Sleep once a parked backup is done, and repair the vendor's sleep settings."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.ingest import adb, sleep_policy
from app.ingest import poller as poller_module
from app.ingest.models import RunState

# Stand-ins for the unit's commands. State lives in files so the script's own writes
# (``settings put``, ``setprop``) are visible to the assertions afterwards.
FAKE_UNIT = r"""
settings() { case "$1" in
  get) cat "$STATE/settings.$3" 2>/dev/null || echo null ;;
  put) [ -z "$REFUSE_PUT" ] || return 1; printf '%s' "$4" > "$STATE/settings.$3" ;;
esac; }
getprop() { cat "$STATE/prop.$1" 2>/dev/null; }
setprop() { [ -n "$REFUSE_SETPROP" ] || printf '%s' "$2" > "$STATE/prop.$1"; }
ip() { [ -z "$HOTSPOT" ] || echo "9: wlan2    inet 192.168.43.1/24 scope global wlan2"; }
am() { echo "$*" > "$STATE/broadcast"; [ -z "$AM_FAILS" ]; }
"""


@pytest.fixture(autouse=True)
def fresh_policy():
    sleep_policy._last_repair.clear()
    sleep_policy._last_check.clear()
    sleep_policy._episodes.clear()
    yield
    sleep_policy._last_repair.clear()
    sleep_policy._last_check.clear()
    sleep_policy._episodes.clear()


def _shell() -> str:
    shell = shutil.which("sh")
    if shell is None and os.name == "nt":
        candidate = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Git/bin/sh.exe"
        shell = str(candidate) if candidate.is_file() else None
    if shell is None:
        pytest.skip("POSIX shell needed to execute the on-unit script")
    return shell


class FakeUnit:
    def __init__(self, root: Path) -> None:
        self.state = root / "state"
        self.state.mkdir()
        self.acc_line = root / "gpio_det_acc"
        self.env: dict[str, str] = {}

    def setting(self, key: str, value: str | None = None) -> str | None:
        path = self.state / f"settings.{key}"
        if value is not None:
            path.write_text(value)
        return path.read_text() if path.exists() else None

    def prop(self, key: str, value: str | None = None) -> str | None:
        path = self.state / f"prop.{key}"
        if value is not None:
            path.write_text(value)
        return path.read_text() if path.exists() else None

    def broadcast(self) -> str | None:
        path = self.state / "broadcast"
        return path.read_text().strip() if path.exists() else None

    def ready_to_sleep(self) -> FakeUnit:
        self.setting("acc_status", "0")
        self.setting("system_sleep_status", "0")
        self.setting("bluetooth_on", "1")
        self.acc_line.write_text("0\n")
        self.env["HOTSPOT"] = "1"
        return self

    def run(self, command: str) -> str:
        env = {**os.environ, "STATE": self.state.as_posix(), **self.env}
        result = subprocess.run(
            [_shell(), "-c", FAKE_UNIT + command],
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()


@pytest.fixture
def unit(tmp_path) -> FakeUnit:
    return FakeUnit(tmp_path)


# --- the on-unit sleep request ------------------------------------------------------


def test_a_ready_unit_is_sent_the_vendors_own_sleep(unit):
    unit.ready_to_sleep()
    assert unit.run(sleep_policy.sleep_command(acc_line=unit.acc_line.as_posix())) == "sent"
    assert unit.setting("system_sleep_status") == "1"
    assert unit.broadcast() == (
        "broadcast -a com.zqc.action.system_sleep -f 0x10000020 --es reason zqc.power_acc"
    )


@pytest.mark.parametrize(
    "change,word",
    [
        (lambda u: u.setting("acc_status", "1"), "acc_on"),
        (lambda u: u.acc_line.write_text("1\n"), "hardware_acc_on"),
        (lambda u: u.setting("system_sleep_status", "1"), "already_sleeping"),
        (lambda u: u.setting("bluetooth_on", "0"), "bluetooth_off"),
        (lambda u: u.env.pop("HOTSPOT"), "hotspot_off"),
    ],
)
def test_the_unit_rechecks_every_condition_before_sending(unit, change, word):
    unit.ready_to_sleep()
    before = unit.setting("system_sleep_status")
    change(unit)
    assert unit.run(sleep_policy.sleep_command(acc_line=unit.acc_line.as_posix())) == word
    assert unit.broadcast() is None
    assert unit.setting("system_sleep_status") == ("1" if word == "already_sleeping" else before)


def test_a_firmware_without_the_hardware_line_relies_on_the_vendor_flag(unit):
    unit.ready_to_sleep()
    unit.acc_line.unlink()
    assert unit.run(sleep_policy.sleep_command(acc_line=unit.acc_line.as_posix())) == "sent"


def test_a_failed_broadcast_puts_the_sleep_flag_back(unit):
    unit.ready_to_sleep()
    unit.env["AM_FAILS"] = "1"
    command = sleep_policy.sleep_command(acc_line=unit.acc_line.as_posix())
    assert unit.run(command) == "broadcast_failed"
    assert unit.setting("system_sleep_status") == "0"


# --- the sleep-settings repair -----------------------------------------------------


def test_both_settings_switched_off_are_switched_back_on(unit):
    for key in sleep_policy.SLEEP_PROPERTIES:
        unit.prop(key, "false")
    reply = unit.run(sleep_policy.repair_command())
    assert sleep_policy.parse_repair(reply) == (list(sleep_policy.SLEEP_PROPERTIES), [])
    assert [unit.prop(key) for key in sleep_policy.SLEEP_PROPERTIES] == ["true", "true"]


def test_settings_that_are_on_or_missing_are_left_alone(unit):
    state, new = sleep_policy.SLEEP_PROPERTIES
    unit.prop(state, "true")
    reply = unit.run(sleep_policy.repair_command())
    assert reply == "checked"
    assert unit.prop(state) == "true"
    assert unit.prop(new) is None


def test_a_refused_repair_is_reported_as_refused(unit):
    unit.prop(sleep_policy.SLEEP_PROPERTIES[1], "false")
    unit.env["REFUSE_SETPROP"] = "1"
    reply = unit.run(sleep_policy.repair_command())
    assert sleep_policy.parse_repair(reply) == ([], [sleep_policy.SLEEP_PROPERTIES[1]])


def test_unrelated_output_never_counts_as_a_repair():
    reply = "persist.other false true\nfalse true\nchecked\n"
    assert sleep_policy.parse_repair(reply) == ([], [])


async def test_repair_logs_only_what_it_changed(monkeypatch):
    first, second = sleep_policy.SLEEP_PROPERTIES
    shell = AsyncMock(return_value=f"{first} false true\n{second} false false\nchecked\n")
    monkeypatch.setattr(sleep_policy.adb, "shell", shell)
    assert await sleep_policy.repair("unit") == [first]


async def test_repair_survives_an_unreachable_unit(monkeypatch):
    monkeypatch.setattr(sleep_policy.adb, "shell", AsyncMock(side_effect=OSError("no adb")))
    assert await sleep_policy.repair("unit") == []


# --- the server's side of the decision ---------------------------------------------


def ready_snapshot(**changes) -> dict[str, object]:
    snapshot: dict[str, object] = {
        "unit_online": True,
        "state": "ok",
        "backlog_known": True,
        "backlog_files": 0,
        "policy_deferred_files": 0,
        "ignition_state": "off",
        "unit_observation_fresh": True,
        "radio_quieting_hold": False,
        "sleep_countdown_remaining_s": 900.0,
        "sleep_window_seconds": 1200,
        "ignition_off_at": None,
    }
    snapshot.update(changes)
    return snapshot


def blocked(snapshot=None, **overrides) -> str | None:
    arguments = {
        "running": False,
        "visit_complete": True,
        "since_finished_s": 120.0,
        "maintenance_active": False,
        "radios_pending": False,
    }
    arguments.update(overrides)
    return sleep_policy.blocked_reason(snapshot or ready_snapshot(), **arguments)


def test_a_finished_visit_with_everything_copied_may_sleep():
    assert blocked() is None
    assert blocked(ready_snapshot(state="idle")) is None


@pytest.mark.parametrize(
    "snapshot,overrides,reason",
    [
        (ready_snapshot(unit_online=False), {}, "offline"),
        (None, {"running": True}, "copying"),
        (ready_snapshot(state="partial"), {}, "last_backup_unfinished"),
        (ready_snapshot(state="error"), {}, "last_backup_unfinished"),
        (ready_snapshot(state="cancelled"), {}, "last_backup_unfinished"),
        (None, {"visit_complete": False}, "visit_in_progress"),
        (ready_snapshot(backlog_files=3), {}, "footage_remaining"),
        (ready_snapshot(backlog_known=False), {}, "footage_remaining"),
        (ready_snapshot(active_skipped=2), {}, "footage_settling"),
        (ready_snapshot(obd_inventory_clear=False), {}, "obd_pending"),
        (ready_snapshot(policy_deferred_files=2), {}, "footage_deferred"),
        (ready_snapshot(ignition_state="on"), {}, "ignition_not_off"),
        (ready_snapshot(ignition_state="unknown"), {}, "ignition_not_off"),
        (ready_snapshot(unit_observation_fresh=False), {}, "ignition_not_off"),
        (ready_snapshot(radio_quieting_hold=True), {}, "radios_held"),
        (None, {"radios_pending": True}, "radio_restore_pending"),
        (None, {"maintenance_active": True}, "maintenance_hold"),
        (None, {"since_finished_s": 10.0}, "settling"),
        (ready_snapshot(sleep_countdown_remaining_s=30.0), {}, "countdown_ending"),
        (ready_snapshot(sleep_countdown_remaining_s=1100.0), {}, "drive_tail"),
        (ready_snapshot(sleep_countdown_remaining_s=None), {}, "drive_tail"),
    ],
)
def test_anything_unfinished_or_uncertain_leaves_the_vendor_countdown(snapshot, overrides, reason):
    assert blocked(snapshot, **overrides) == reason


def test_requests_are_spaced_and_capped_within_one_stay():
    episode = sleep_policy._Episode(attempts=1, last_at=1000.0, last_outcome="refused")
    assert not sleep_policy._episode_allows(episode, 1000.0 + sleep_policy.REFUSED_BACKOFF_S - 1)
    assert sleep_policy._episode_allows(episode, 1000.0 + sleep_policy.REFUSED_BACKOFF_S)
    episode.last_outcome = "slept"
    assert not sleep_policy._episode_allows(episode, 1000.0 + sleep_policy.REWAKE_GRACE_S - 1)
    assert sleep_policy._episode_allows(episode, 1000.0 + sleep_policy.REWAKE_GRACE_S)
    episode.attempts = sleep_policy.MAX_ATTEMPTS_PER_STAY
    assert not sleep_policy._episode_allows(episode, 1e9)


def test_a_new_stay_starts_with_a_fresh_allowance(monkeypatch):
    spent = sleep_policy._episode("unit", 1000.0)
    spent.attempts, spent.last_at = sleep_policy.MAX_ATTEMPTS_PER_STAY, 1000.0
    assert sleep_policy._episode("unit", 1000.0 + sleep_policy.STAY_RESET_S) is spent
    fresh = sleep_policy._episode("unit", 1000.0 + sleep_policy.STAY_RESET_S + 1)
    assert fresh is not spent and fresh.attempts == 0


# --- sending and verifying ---------------------------------------------------------


@pytest.fixture
def quick_verify(monkeypatch):
    monkeypatch.setattr(sleep_policy, "VERIFY_POLL_S", 0.0)
    monkeypatch.setattr(sleep_policy, "VERIFY_WINDOW_S", 0.05)


async def test_a_unit_that_leaves_the_network_has_gone_to_sleep(monkeypatch, quick_verify):
    shell = AsyncMock(return_value="sent\n")
    monkeypatch.setattr(sleep_policy.adb, "shell", shell)
    monkeypatch.setattr(sleep_policy.adb, "is_listening", AsyncMock(return_value=False))
    assert await sleep_policy.sleep_after_backup("unit") == "slept"
    episode = sleep_policy._episodes["unit"]
    assert (episode.attempts, episode.last_outcome) == (1, "slept")
    shell.assert_awaited_once()


async def test_a_dropped_connection_while_sending_is_still_verified(monkeypatch, quick_verify):
    monkeypatch.setattr(sleep_policy.adb, "shell", AsyncMock(side_effect=adb.AdbError("gone")))
    monkeypatch.setattr(sleep_policy.adb, "is_listening", AsyncMock(return_value=False))
    assert await sleep_policy.sleep_after_backup("unit") == "slept"


async def test_a_not_ready_unit_is_not_counted_as_an_attempt(monkeypatch):
    monkeypatch.setattr(sleep_policy.adb, "shell", AsyncMock(return_value="bluetooth_off\n"))
    listening = AsyncMock()
    monkeypatch.setattr(sleep_policy.adb, "is_listening", listening)
    assert await sleep_policy.sleep_after_backup("unit") == "bluetooth_off"
    assert sleep_policy._episodes["unit"].attempts == 0
    listening.assert_not_awaited()


async def test_a_refusal_resets_the_flag_and_backs_off(monkeypatch, quick_verify):
    shell = AsyncMock(side_effect=["sent\n", "1\n"])
    monkeypatch.setattr(sleep_policy.adb, "shell", shell)
    monkeypatch.setattr(sleep_policy.adb, "is_listening", AsyncMock(return_value=True))
    assert await sleep_policy.sleep_after_backup("unit") == "refused"
    reset = shell.await_args_list[1].args[1]
    assert "settings put global system_sleep_status 0" in reset
    episode = sleep_policy._episodes["unit"]
    assert not sleep_policy._episode_allows(episode, episode.last_at + 1)


async def test_the_decision_sends_only_when_the_server_agrees(monkeypatch):
    status = SimpleNamespace(running=False, snapshot=ready_snapshot, since_finished=lambda: 120.0)
    monkeypatch.setattr(sleep_policy, "get_status", lambda: status)
    monkeypatch.setattr(sleep_policy, "_maintenance_active", lambda: False)
    monkeypatch.setattr(sleep_policy, "_radios_pending", AsyncMock(return_value=False))
    send = AsyncMock(return_value="slept")
    monkeypatch.setattr(sleep_policy, "sleep_after_backup", send)
    assert await sleep_policy._consider_sleep("unit", True) == "slept"
    send.assert_awaited_once_with("unit")

    send.reset_mock()
    monkeypatch.setattr(sleep_policy, "_radios_pending", AsyncMock(return_value=True))
    assert await sleep_policy._consider_sleep("unit", True) == "radio_restore_pending"
    send.assert_not_awaited()


async def test_an_unexpected_failure_never_escapes_the_task(monkeypatch):
    def broken():
        raise RuntimeError("status unavailable")

    monkeypatch.setattr(sleep_policy, "get_status", broken)
    assert await sleep_policy._consider_sleep("unit", True) == "error"


async def test_backup_starting_during_radio_check_prevents_sleep(monkeypatch):
    status = SimpleNamespace(running=False, snapshot=ready_snapshot, since_finished=lambda: 120.0)

    async def checking_radios():
        status.running = True
        return False

    monkeypatch.setattr(sleep_policy, "get_status", lambda: status)
    monkeypatch.setattr(sleep_policy, "_maintenance_active", lambda: False)
    monkeypatch.setattr(sleep_policy, "_radios_pending", checking_radios)
    send = AsyncMock()
    monkeypatch.setattr(sleep_policy, "sleep_after_backup", send)
    assert await sleep_policy._consider_sleep("unit", True) == "copying"
    send.assert_not_awaited()


# --- the poller hook ---------------------------------------------------------------


@pytest.fixture
def hook(monkeypatch):
    settings = {"repair_sleep_settings": True, "sleep_after_backup": True}
    status = SimpleNamespace(ignition_state="off")
    repair = AsyncMock(return_value=[])
    consider = AsyncMock(return_value="slept")
    monkeypatch.setattr(sleep_policy, "ingest_setting", lambda key: settings[key])
    monkeypatch.setattr(sleep_policy, "get_status", lambda: status)
    monkeypatch.setattr(sleep_policy.adb, "optional_requests_deferred", lambda _address: False)
    monkeypatch.setattr(sleep_policy, "repair", repair)
    monkeypatch.setattr(sleep_policy, "_consider_sleep", consider)
    return SimpleNamespace(settings=settings, status=status, repair=repair, consider=consider)


async def _settle():
    await asyncio.gather(*list(sleep_policy._tasks))


async def test_the_hook_repairs_and_considers_sleep_once_per_interval(hook):
    sleep_policy.on_unit_present("unit", visit_complete=True)
    sleep_policy.on_unit_present("unit", visit_complete=True)
    await _settle()
    hook.repair.assert_awaited_once_with("unit")
    hook.consider.assert_awaited_once_with("unit", True)


async def test_an_unfinished_visit_or_ignition_on_only_repairs(hook):
    sleep_policy.on_unit_present("unit", visit_complete=False)
    await _settle()
    hook.status.ignition_state = "on"
    sleep_policy._last_check.clear()
    sleep_policy.on_unit_present("unit", visit_complete=True)
    await _settle()
    hook.repair.assert_awaited_once_with("unit")
    hook.consider.assert_not_awaited()


async def test_switched_off_features_do_nothing(hook):
    hook.settings.update(repair_sleep_settings=False, sleep_after_backup=False)
    sleep_policy.on_unit_present("unit", visit_complete=True)
    await _settle()
    hook.repair.assert_not_awaited()
    hook.consider.assert_not_awaited()


async def test_a_backed_off_transport_is_left_alone(hook, monkeypatch):
    monkeypatch.setattr(sleep_policy.adb, "optional_requests_deferred", lambda _address: True)
    sleep_policy.on_unit_present("unit", visit_complete=True)
    await _settle()
    hook.repair.assert_not_awaited()
    hook.consider.assert_not_awaited()


async def test_busy_covers_exactly_the_in_flight_request():
    release = asyncio.Event()
    sleep_policy._spawn(release.wait(), sleep_policy.SLEEP_TASK)
    assert sleep_policy.busy()
    release.set()
    await _settle()
    assert not sleep_policy.busy()


# --- the poller's side -------------------------------------------------------------


def poller_with(backups: int, limit: int = 2) -> poller_module.IngestPoller:
    poller = poller_module.IngestPoller()
    poller._was_online = True
    poller._backups_this_visit = backups
    poller._max_backups_per_visit = lambda: limit  # type: ignore[method-assign]
    return poller


@pytest.mark.parametrize(
    "state,backups,limit,running,complete",
    [
        (RunState.IDLE, 0, 2, False, True),
        (RunState.OK, 2, 2, False, True),
        (RunState.OK, 1, 2, False, False),
        (RunState.OK, 5, 0, False, False),
        (RunState.PARTIAL, 2, 2, False, False),
        (RunState.ERROR, 2, 2, False, False),
        (RunState.CANCELLED, 2, 2, False, False),
        (RunState.OK, 2, 2, True, False),
    ],
)
def test_a_visit_is_complete_only_when_the_poller_has_finished_copying(
    state, backups, limit, running, complete
):
    poller = poller_with(backups, limit)
    assert poller._visit_complete(SimpleNamespace(state=state, running=running)) is complete


def test_a_unit_not_yet_backed_up_this_visit_is_never_complete():
    poller = poller_with(0)
    poller._was_online = False
    assert not poller._visit_complete(SimpleNamespace(state=RunState.IDLE, running=False))


def test_no_new_pass_starts_while_a_sleep_request_is_in_flight(monkeypatch):
    poller = poller_with(1)
    drain = Mock(return_value=True)
    monkeypatch.setattr(poller, "_should_drain_again", drain)
    monkeypatch.setattr(poller_module.sleep_policy, "busy", lambda: True)
    assert not poller._wants_another_pass(SimpleNamespace())
    drain.assert_not_called()
    monkeypatch.setattr(poller_module.sleep_policy, "busy", lambda: False)
    assert poller._wants_another_pass(SimpleNamespace())


def test_time_since_ignition_off_prefers_the_witnessed_edge():
    now = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
    snapshot = ready_snapshot(ignition_off_at="2026-11-30T07:57:00+00:00")
    assert sleep_policy.ignition_off_for_s(snapshot, now) == 180.0
    assert sleep_policy.ignition_off_for_s(ready_snapshot(), now) == 300.0
    unknown = ready_snapshot(ignition_off_at="not a time", sleep_countdown_remaining_s=None)
    assert sleep_policy.ignition_off_for_s(unknown, now) is None


def test_a_card_rechecked_every_half_minute_can_still_settle():
    # The drained-card re-check finishes a run every 30 seconds; the settle must fit inside.
    assert sleep_policy.SETTLE_AFTER_BACKUP_S < poller_module.IDLE_RECHECK_S
    assert sleep_policy.SLEEP_CHECK_INTERVAL_S < poller_module.IDLE_RECHECK_S
