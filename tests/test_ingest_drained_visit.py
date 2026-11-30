"""Once the key is off and the card is drained, a visit is over.

Two re-checks assumed the camera was still writing. On 30 Nov 2026 both were seen to cost:
the arrival backup started five seconds after the key went off and copied all 103 files,
yet a second pass ran a minute later to fetch a tail that was already copied; and after the
unit was woken with the key off, the poller listed the empty card every 34 s until the
vendor's own countdown put it to sleep, never leaving the sleep step a gap to act in.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.ingest.models import DeltaPlan, RunResult, RunState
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
