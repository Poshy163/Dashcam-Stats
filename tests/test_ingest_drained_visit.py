"""Once the key is off and the card is drained, a visit is over.

Two re-checks assumed the camera was still writing. On 30 Nov 2026 both were seen to cost:
the arrival backup started five seconds after the key went off and copied all 103 files,
yet a second pass ran a minute later to fetch a tail that was already copied; and after the
unit was woken with the key off, the poller listed the empty card every 34 s until the
vendor's own countdown put it to sleep, never leaving the sleep step a gap to act in.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.ingest import poller as poller_module
from app.ingest.adb import RuntimeObservation
from app.ingest.models import DeltaPlan, RunResult, RunState, UnitInfo, UnitState
from app.ingest.poller import IngestPoller
from app.ingest.status import IngestStatus


def _finished_run(
    *,
    key_off_at_start: bool,
    key_off_now: bool = True,
    state: RunState = RunState.OK,
    backlog: int = 0,
    active_skipped: int = 0,
    deferred: int = 0,
) -> IngestStatus:
    status = IngestStatus()
    status.ignition_state = "off" if key_off_at_start else "on"
    assert status.try_begin()
    status.plan(
        DeltaPlan(
            backlog_files=backlog,
            active_skipped=active_skipped,
            policy_deferred_files=deferred,
        )
    )
    status.set_backlog(backlog, backlog * 1024)
    status.finish(RunResult(state=state, files=0 if state is RunState.IDLE else 103))
    status.ignition_state = "off" if key_off_now else "on"
    return status


def _poller() -> IngestPoller:
    poller = IngestPoller()
    poller._was_online = True
    return poller


class TestTheStatusKnowsWhenTheCardIsDone:
    def test_an_arrival_backup_after_the_key_went_off_that_left_nothing(self):
        assert _finished_run(key_off_at_start=True).drained_after_ignition_off() is True

    def test_an_empty_listing_with_the_key_off_counts_too(self):
        status = _finished_run(key_off_at_start=True, state=RunState.IDLE)
        assert status.drained_after_ignition_off() is True

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"key_off_at_start": False},  # still driving when it began: the tail is owed
            {"key_off_at_start": True, "key_off_now": False},  # the driver came back
            {"key_off_at_start": True, "backlog": 4},  # files left on the card
            {"key_off_at_start": True, "active_skipped": 2},  # segments still being closed
            {"key_off_at_start": True, "deferred": 1},  # deferred for analysis
            {"key_off_at_start": True, "state": RunState.PARTIAL},
            {"key_off_at_start": True, "state": RunState.ERROR},
        ],
    )
    def test_anything_that_could_still_put_footage_there_keeps_the_visit_open(self, kwargs):
        assert _finished_run(**kwargs).drained_after_ignition_off() is False

    def test_a_run_in_flight_is_never_drained(self):
        status = IngestStatus()
        status.ignition_state = "off"
        assert status.try_begin()
        assert status.drained_after_ignition_off() is False

    def test_an_unlisted_card_is_not_an_empty_one(self):
        status = IngestStatus()
        status.ignition_state = "off"
        assert status.try_begin()
        status.finish(RunResult(state=RunState.IDLE))
        assert status.backlog_known is False
        assert status.drained_after_ignition_off() is False


class TestThePollerStopsAskingAndCallsTheVisitDone:
    def test_no_second_pass_after_an_arrival_backup_that_copied_everything(self):
        poller = _poller()
        status = _finished_run(key_off_at_start=True)
        status._finished_at -= 3600  # well past any cooldown
        assert poller._should_drain_again(status) is False
        assert poller._visit_complete(status) is True

    def test_no_idle_recheck_of_an_empty_card_with_the_key_off(self):
        poller = _poller()
        status = _finished_run(key_off_at_start=True, state=RunState.IDLE)
        poller._idle_since = 1.0  # long ago
        assert poller._should_drain_again(status) is False
        assert poller._visit_complete(status) is True

    def test_the_tail_pass_still_runs_when_the_backup_began_while_driving(self):
        poller = _poller()
        status = _finished_run(key_off_at_start=False)
        status._finished_at -= 3600
        assert poller._should_drain_again(status) is True
        assert poller._visit_complete(status) is False

    def test_the_tail_pass_still_runs_when_a_segment_was_being_closed(self):
        poller = _poller()
        status = _finished_run(key_off_at_start=True, active_skipped=2)
        status._finished_at -= 3600
        assert poller._should_drain_again(status) is True

    def test_rechecks_resume_when_the_key_turns_back_on(self):
        poller = _poller()
        status = _finished_run(key_off_at_start=True, state=RunState.IDLE, key_off_now=False)
        poller._idle_since = 1.0
        assert poller._should_drain_again(status) is True

    def test_a_status_without_the_check_keeps_the_old_rules(self):
        poller = _poller()
        assert poller._should_drain_again(SimpleNamespace(state=RunState.IDLE)) is True


@pytest.mark.parametrize("state", [RunState.IDLE, RunState.OK])
@pytest.mark.parametrize(
    "changes",
    [
        {"active_skipped": 2},
        {"obd_inventory_clear": False},
        {"backlog_files": 2},
        {"backlog_known": False},
        {"policy_deferred_files": 1},
    ],
)
def test_spending_the_visit_allowance_does_not_clear_unfinished_work(state, changes):
    poller = _poller()
    poller._backups_this_visit = 2
    status = _finished_run(key_off_at_start=True, state=state)
    for name, value in changes.items():
        setattr(status, name, value)
    assert not poller._visit_complete(status)
    if status.active_skipped or status.obd_inventory_clear is False:
        assert not poller._should_drain_again(status)


@pytest.mark.parametrize("active,clear", [(2, True), (0, False)])
def test_an_idle_scan_waits_for_the_drive_tail_and_rechecks_only_once(active, clear):
    poller = _poller()
    status = _finished_run(key_off_at_start=True, state=RunState.IDLE, active_skipped=active)
    status.obd_inventory_clear = clear
    status._finished_at -= 22  # Already past the sleep settle delay but before the recheck.
    assert not poller._visit_complete(status)
    assert not poller._should_drain_again(status)
    status._finished_at -= 10
    assert poller._should_drain_again(status)
    poller._idle_since -= 60
    assert not poller._should_drain_again(status)
    assert not poller._visit_complete(status)
    poller._backup_visit_token = object()
    assert poller._should_drain_again(status)
    status.active_skipped = 0
    status.obd_inventory_clear = True
    assert poller._visit_complete(status)
    assert not poller._should_drain_again(status)


def _partial_with_time(window=1200):
    status = _finished_run(key_off_at_start=True, state=RunState.PARTIAL, backlog=3)
    boot = "01234567-1234-1234-1234-012345678901"
    status.observe_unit_runtime(RuntimeObservation(boot, 100.0, "on", window))
    status.observe_unit_runtime(RuntimeObservation(boot, 105.0, "off", window))
    status.last_stop_reason = "failure"
    return status


@pytest.mark.parametrize("reason", ["failure", "unit_reboot"])
def test_a_partial_with_a_known_backlog_gets_one_recovery_after_cooldown(reason):
    poller = _poller()
    poller._backups_this_visit = 2
    status = _partial_with_time()
    status.last_stop_reason = reason
    if reason == "unit_reboot":
        status.cancel_reason = reason
    assert not poller._should_drain_again(status)
    status._finished_at -= 61
    assert poller._should_drain_again(status)
    assert not poller._should_drain_again(status)
    poller._backup_visit_token = object()
    assert poller._should_drain_again(status)


@pytest.mark.parametrize(
    "changes",
    [
        {"backlog_known": False},
        {"backlog_files": 0},
        {"state": RunState.CANCELLED},
        {"state": RunState.OK},
        {"space_hold": True},
        {"last_stop_reason": "radio_safety"},
        {"cancel_reason": "native_sleep_window_ending"},
    ],
)
def test_ordinary_pass_limit_still_applies(changes):
    poller = _poller()
    poller._backups_this_visit = 2
    status = _partial_with_time()
    status._finished_at -= 61
    for name, value in changes.items():
        setattr(status, name, value)
    assert not poller._should_drain_again(status)


def test_extra_recovery_requires_time_and_a_fresh_countdown_and_respects_single_pass(monkeypatch):
    poller = _poller()
    poller._backups_this_visit = 2
    short = _partial_with_time(window=120)
    short._finished_at -= 61
    assert not poller._should_drain_again(short)
    unknown = _partial_with_time()
    unknown._finished_at -= 61
    unknown.unit_observation_failed()
    assert not poller._should_drain_again(unknown)
    poller._backups_this_visit = 1
    monkeypatch.setattr(poller, "_max_backups_per_visit", lambda: 1)
    enough = _partial_with_time()
    enough._finished_at -= 61
    assert not poller._should_drain_again(enough)


def test_no_idle_retry_in_the_final_radio_recovery_interval():
    status = _partial_with_time(window=100)
    status.finish(RunResult(state=RunState.IDLE))
    status.last_stop_reason = "sleep_deadline"
    status._finished_at -= 45
    assert not _poller()._should_drain_again(status)


def test_idle_recheck_respects_a_longer_configured_age(monkeypatch):
    poller = _poller()
    status = _finished_run(key_off_at_start=True, state=RunState.IDLE, active_skipped=2)
    monkeypatch.setattr(poller, "_max_backups_per_visit", lambda: 2)
    monkeypatch.setattr(poller_module, "ingest_setting", lambda key: 120)
    status._finished_at -= 61
    assert not poller._should_drain_again(status)
    status._finished_at -= 60
    assert poller._should_drain_again(status)


async def test_an_unauthorised_retry_rearms_arrival_without_starting_a_pull(monkeypatch):
    poller = _poller()
    poller._running = True
    status = IngestStatus()
    status.state = RunState.IDLE
    start = Mock()
    probe = AsyncMock(return_value=UnitInfo("unit", UnitState.UNAUTHORIZED))

    async def end_tick(_delay):
        poller._running = False

    monkeypatch.setattr(poller_module, "get_status", lambda: status)
    monkeypatch.setattr(poller, "_enabled", lambda: True)
    monkeypatch.setattr(poller, "_address", lambda: "unit")
    monkeypatch.setattr(poller, "_observe_unit_runtime", AsyncMock())
    monkeypatch.setattr(poller, "_recover_pending_while_online", AsyncMock(return_value=False))
    monkeypatch.setattr(poller_module.adb, "is_listening", AsyncMock(return_value=True))
    monkeypatch.setattr(poller_module.asyncio, "sleep", end_tick)
    monkeypatch.setattr(poller_module.puller, "probe_unit", probe)
    monkeypatch.setattr(poller, "_start_auto_pull", start)
    await poller._loop()
    probe.assert_awaited_once()
    assert status.state is RunState.UNAUTHORIZED
    assert not poller._was_online
    start.assert_not_called()
