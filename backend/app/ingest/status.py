"""The one live view of the ingest, and the single-flight guard around it.

Everything that reports progress -- the API, the webhook,
MQTT and the Backup page -- reads this one snapshot, so they cannot disagree with each
other. Live progress is deliberately in memory only: a pull writes a row to ``ingest_runs``
when it finishes, but per-second byte counts are not worth a database write each, and the
window they describe is over in two minutes.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core.logging import get_logger
from app.ingest.adb import (
    RUNTIME_OBSERVATION_TIMEOUT_S,
    SLEEP_DEADLINE_EVIDENCE_TTL_S,
    RuntimeObservation,
)
from app.ingest.models import DeltaPlan, Phase, RunResult, RunState, ingest_setting
from app.ingest.radios import WATCHDOG_SERVER_STOP_RESERVE_S, WATCHDOG_SLEEP_GUARD_S

log = get_logger(__name__)

#: How far back the *recent* speed looks.
#:
#: The run average is the wrong number to put in front of someone watching a transfer: it
#: is dragged down for the whole run by the seconds spent connecting before any bytes moved,
#: so it reads low exactly when somebody is deciding whether this is working. Five seconds
#: is long enough to ride out a stalled socket read and short enough to react to the car
#: driving out of range.
_SPEED_WINDOW_S = 5.0

#: Sampling floor. ``add_bytes`` fires for every socket read -- tens of times a second at
#: full rate -- and a sample per read would be pure churn for a number rendered every 1.5s.
_SAMPLE_INTERVAL_S = 0.25

# The poller samples at most every few seconds. Snapshots expire independently of it,
# including when a control request or the poller itself becomes stuck.
UNIT_OBSERVATION_TTL_S = 30.0

RADIO_QUIET_MIN_REMAINING_S = 60.0
# ACC could have fallen immediately after the preceding on observation. Include a
# bounded control-read interval as well as the largest accepted observation gap.
RADIO_QUIET_OBSERVATION_MARGIN_S = UNIT_OBSERVATION_TTL_S + RUNTIME_OBSERVATION_TIMEOUT_S


@dataclass(frozen=True)
class _Countdown:
    remaining_s: float | None
    source: str
    reason: str
    evidence_source: str | None = None
    valid_for_s: float | None = None
    off_at: datetime | None = None


class IngestStatus:
    """Mutable progress, guarded because the transport updates it from a worker thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._running = False
        self._cancel = threading.Event()
        self.cancel_reason: str | None = None
        self.cancel_detail: str | None = None

        self.state: RunState = RunState.IDLE
        self.phase: Phase = Phase.IDLE
        self.unit_online: bool = False
        #: When the unit was last seen arriving, so `online_for` can answer "is the car
        #: actually parked, or just passing through". Cleared the moment it drops off.
        self._online_since: float | None = None
        self.files_total = 0
        self.files_done = 0
        self.bytes_total = 0
        self.bytes_done = 0
        # Transport identities are flat basenames. Footage can be replanned after
        # space filtering or an analysis handoff; independent OBD work must survive
        # that replacement, as must completed files and bytes spent on a retry.
        self._plans: dict[str, dict[str, int]] = {}
        self._completed_files: dict[str, int] = {}
        self._retry_bytes = 0
        self.current_file: str | None = None
        self.backlog_files = 0
        self.backlog_bytes = 0
        #: Whether the backlog counters came from a card inventory in this process. Zero
        #: is a useful answer only after the card was actually listed; at startup, or when
        #: radio recovery blocks a run before listing, the same numeric zero means "not
        #: checked" and must not be presented as an empty card.
        self.backlog_known = False
        self.active_skipped = 0
        # A completed footage inventory alone cannot establish that OBD exports are safe.
        self.obd_inventory_clear: bool | None = None
        # Freeze the puller's decision once made, even if settings change mid-copy.
        self.quiet_requested: bool | None = None
        #: Whether the ignition was already off when the current or last run began.
        self.started_with_ignition_off = False
        self.policy_deferred_files = 0
        self.policy_deferred_bytes = 0
        self.policy_deferred_until_utc: str | None = None
        self.analysis_wait_until_utc: str | None = None
        self.analysis_wait_reason: str | None = None
        #: The unit's WiFi frequency in MHz as last read by the band gate, whether a
        #: transfer is currently being held for it, and why. Cleared when the unit leaves:
        #: the reading describes a link that no longer exists, and the next arrival may
        #: well associate on the other band.
        #:
        #: The reason lives here rather than in ``last_error`` because a hold is not a
        #: fault. Routed through the error field it would leave the Backup page saying
        #: "last attempt reported a problem" from the moment the car left until the next
        #: time somebody drives, about a transfer that was deliberately postponed.
        self.wifi_frequency_mhz: int | None = None
        self.wifi_band_hold: bool = False
        self.wifi_band_hold_reason: str | None = None
        #: The unit's running time in seconds as last read, whether an automatic backup is
        #: currently being held until it has been up long enough (the arrival gate), and
        #: why. Same reasoning as the band hold: a hold is a postponement, not a fault, so
        #: it lives here rather than in ``last_error`` — otherwise the Backup page would
        #: report a problem from the moment the car left until the next time somebody drove.
        #: Cleared when the unit leaves, because the reading describes a boot that is over.
        self.unit_uptime_s: float | None = None
        self._unit_boot_id: str | None = None
        self._unit_boot_count: int | None = None
        self._unit_deadline_monotonic: float | None = None
        self._unit_deadline_fresh_until: float | None = None
        self._unit_edge_wall: datetime | None = None
        self._operational_deadline_monotonic: float | None = None
        self._operational_deadline_from_unit = False
        self._unit_edge_bounds: tuple[int, int] | None = None
        self._last_observed_on_uptime_s: float | None = None
        self._unit_observed_at: datetime | None = None
        self._unit_observed_monotonic: float | None = None
        self._unit_observation_failed = False
        self._observed_ignition_state = "unknown"
        self._observed_window_s: int | None = None
        self._observed_uptime_s: float | None = None
        self._observed_off_monotonic: float | None = None
        self._observed_off_wall: datetime | None = None
        self._observed_off_window_s: int | None = None
        self._observed_off_quiet_window_s: int | None = None
        self.arrival_hold: bool = False
        self.arrival_hold_reason: str | None = None
        #: Held because the ignition is on: the car is in use, and a backup would turn its
        #: Bluetooth off and drop the hotspot that wireless CarPlay runs over.
        self.ignition_hold: bool = False
        self.ignition_hold_reason: str | None = None
        self.radio_quieting_hold = False
        self.radio_quieting_hold_reason: str | None = None
        #: Free space on the footage volume as last measured at the start of a run, and
        #: whether that measurement held back part or all of the plan. Not cleared when the
        #: unit leaves: the disk is this server's, not the car's, and the reason it is
        #: holding the backlog stays true until somebody frees space. Like the other
        #: holds it is not routed through ``last_error`` when only *part* of the plan was
        #: deferred -- the run still copies what fits, and that is a success with a caveat.
        self.destination_free_bytes: int | None = None
        self.space_hold: bool = False
        self.space_hold_reason: str | None = None
        #: Configured duration for the next OFF timer (1200 active / 300 idle).
        #: The running timer uses the duration witnessed at its ignition-off edge.
        self.sleep_window_s: int = 1200
        #: Ignition state: "on", "off", or "unknown".
        self.ignition_state: str = "unknown"
        #: When ignition went off (monotonic and wall-clock).
        self.ignition_off_monotonic: float | None = None
        self.ignition_off_wall: datetime | None = None
        #: Operational anchor used by the existing radio-recovery watchdog. A property
        #: write does not prove that the vendor restarted its timer. The public sleep
        #: estimate therefore has a separate boot-scoped, observed ignition-off anchor.
        self.sleep_window_started_monotonic: float | None = None
        #: The recording watcher's most recent verdict — a human summary, whether it was
        #: clean, and when it was collected. Unlike the holds above this is NOT cleared when
        #: the unit leaves: the last drive's story is exactly what someone wants to see while
        #: the car is away, and it stands until the next collection replaces it.
        self.recorder_health: str | None = None
        self.recorder_health_ok: bool | None = None
        self.recorder_health_at: datetime | None = None
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self.last_stop_reason: str | None = None
        self.last_radio_recovery_pending = False
        self._started_at: float | None = None
        self._started_wall: datetime | None = None
        #: When the last run ended (monotonic), so the poller can hold a re-drain off for
        #: a cooldown rather than starting the next pull -- and quieting the radios again --
        #: the instant the previous one restored them.
        self._finished_at: float | None = None
        #: (monotonic, cumulative bytes) pairs inside the speed window.
        self._samples: deque[tuple[float, int]] = deque(maxlen=64)
        self._run_id: int | None = None

    # -- single flight -------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    def try_begin(self) -> bool:
        """Claim the right to run. False when a pull is already in flight.

        The window is one to two minutes long and the presence poll fires every few
        seconds, so without this a unit that stays on the network would have a second
        puller start on top of the first and both would extract into the same staging
        directory.
        """
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._cancel.clear()
            self.cancel_reason = None
            self.cancel_detail = None
            self.state = RunState.RUNNING
            self.phase = Phase.CONNECTING
            self.files_total = self.files_done = 0
            self.bytes_total = self.bytes_done = 0
            self._plans.clear()
            self._completed_files.clear()
            self._retry_bytes = 0
            self.backlog_known = False
            self.active_skipped = 0
            self.obd_inventory_clear = None
            self.quiet_requested = None
            self.policy_deferred_files = 0
            self.policy_deferred_bytes = 0
            self.policy_deferred_until_utc = None
            self.analysis_wait_until_utc = None
            self.analysis_wait_reason = None
            self.current_file = None
            self.last_error = None
            self.last_stop_reason = None
            self.last_radio_recovery_pending = False
            # A run that has actually begun is not being held for anything. Both holds are
            # published by things that decide *whether* to start -- the band gate, the
            # poller's arrival gate -- and neither had anywhere to say "never mind". So a
            # manual pull, which bypasses the arrival gate entirely, left the Backup page
            # showing "Waiting until you're home" while it was visibly transferring;
            # observed in the field, state=running and phase=transferring beside
            # arrival_hold=true. Cleared here because this is the one place every path into
            # a run goes through.
            self.arrival_hold = False
            self.arrival_hold_reason = None
            self.wifi_band_hold = False
            self.wifi_band_hold_reason = None
            self.ignition_hold = False
            self.ignition_hold_reason = None
            self.radio_quieting_hold = False
            self.radio_quieting_hold_reason = None
            self._samples.clear()
            # Read before anything in the run can change it. The OBD app's ignition-off
            # webhook sets the state just ahead of starting the arrival backup.
            self.started_with_ignition_off = self.ignition_state == "off"
            self._started_at = time.monotonic()
            self._started_wall = datetime.now(UTC)
            return True

    def finish(self, result: RunResult) -> None:
        with self._lock:
            self._running = False
            self.state = result.state
            self.phase = Phase.IDLE
            self.analysis_wait_until_utc = None
            self.analysis_wait_reason = None
            self.current_file = None
            self.last_error = result.error
            if result.state is RunState.OK and result.files:
                self.last_success = datetime.now(UTC)
            self._started_at = None
            self._started_wall = None
            self._finished_at = time.monotonic()
            self._samples.clear()

    def drained_after_ignition_off(self) -> bool:
        """The last run began with the key already off and left nothing on the card.

        With the ignition off the recorder writes nothing new, so a card that run drained
        stays drained for as long as the key stays off. Another pass can only list the same
        empty card again. Everything that could still put footage there fails a condition:
        a segment the recorder was closing (``active_skipped``), files the run had to leave
        behind (``backlog_files``), a deferral, or the key coming back on.
        """
        with self._lock:
            return (
                not self._running
                and self.started_with_ignition_off
                and self.ignition_state == "off"
                and self.state in (RunState.OK, RunState.IDLE)
                and self.backlog_known
                and not self.backlog_files
                and not self.active_skipped
                and not self.policy_deferred_files
                and self.obd_inventory_clear is not False
            )

    def since_finished(self) -> float:
        """Seconds since the last run ended; infinite when no run has ended yet.

        Infinite rather than zero for the never-finished case on purpose: a fresh process
        that finds the car already here must not invent a cooldown it never earned.
        """
        with self._lock:
            if self._finished_at is None:
                return float("inf")
            return time.monotonic() - self._finished_at

    def cancel(self, *, reason: str | None = None, detail: str | None = None) -> bool:
        """Ask an in-flight pull to stop at the next read. False if nothing is running."""
        with self._lock:
            if not self._running:
                return False
            # Explicit Stop outranks an earlier internal safety cancellation. A later
            # lease callback must never re-arm a visit the operator has stopped.
            if not self._cancel.is_set() or reason is None:
                self.cancel_reason = reason
                self.cancel_detail = detail if reason is not None else None
            self._cancel.set()
            return True

    @property
    def cancel_event(self) -> threading.Event:
        return self._cancel

    # -- progress ------------------------------------------------------------------------

    def _update_plan_totals(self) -> None:
        files = {}
        for plan in self._plans.values():
            files.update(plan)
        # A later inventory may omit files already transferred or reclaimed. They
        # still belong to this run, with the size accepted when transfer completed.
        files.update(self._completed_files)
        self.files_total = len(files)
        self.bytes_total = sum(files.values()) + self._retry_bytes

    def plan(self, plan: DeltaPlan) -> None:
        """Replace pending footage without erasing other work already in this run."""
        with self._lock:
            self._plans["footage"] = {item.name: item.size for item in plan.files}
            self._update_plan_totals()
            self.backlog_files = plan.backlog_files
            self.backlog_bytes = plan.backlog_bytes
            self.backlog_known = True
            self.active_skipped = plan.active_skipped
            self.set_policy_deferred(plan)

    def extend_plan(self, plan: DeltaPlan, *, scope: str = "footage") -> None:
        """Grow the run's totals for a sweep: recordings found by re-checking the card
        partway through, copied in the same run. Totals only -- the progress bar keeps
        counting up rather than resetting -- and the backlog is left to the final reckoning.

        OBD exports have a separate scope because replacing the footage plan cannot
        remove them. Repeated inventories merge by transport identity, not by count.
        """
        with self._lock:
            self._plans.setdefault(scope, {}).update({item.name: item.size for item in plan.files})
            self._update_plan_totals()
            if scope == "footage":
                self.active_skipped = plan.active_skipped
                self.set_policy_deferred(plan)

    def set_policy_deferred(self, plan: DeltaPlan) -> None:
        with self._lock:
            self.policy_deferred_files = plan.policy_deferred_files
            self.policy_deferred_bytes = plan.policy_deferred_bytes
            self.policy_deferred_until_utc = plan.policy_deferred_until_utc

    def set_phase(self, phase: Phase) -> None:
        with self._lock:
            self.phase = phase
            if phase is not Phase.ANALYSING:
                self.analysis_wait_until_utc = None
                self.analysis_wait_reason = None

    def set_analysis_wait(self, until_utc: str | None, reason: str | None) -> None:
        if until_utc is None and reason is None:
            until = None
        else:
            if reason not in {"awaiting_parked_clip", "pending_analysis"} or until_utc is None:
                raise ValueError("invalid analysis wait")
            until = datetime.fromisoformat(until_utc.replace("Z", "+00:00"))
            if until.tzinfo is None:
                raise ValueError("analysis wait must have a timezone")
        with self._lock:
            self.analysis_wait_until_utc = until.astimezone(UTC).isoformat() if until else None
            self.analysis_wait_reason = reason

    def account_for_retry(self, discarded_bytes: int) -> None:
        """Keep remaining-work estimates honest when partial stream bytes must be re-read."""
        with self._lock:
            self._retry_bytes += max(0, discarded_bytes)
            self._update_plan_totals()

    def set_backlog(self, files: int, size: int) -> None:
        with self._lock:
            self.backlog_files = files
            self.backlog_bytes = size
            self.backlog_known = True

    def set_last_success(self, observed: datetime | None) -> None:
        """Seed the durable last-copy time without putting database I/O on snapshots."""
        with self._lock:
            self.last_success = observed

    def set_unit_online(self, online: bool) -> None:
        with self._lock:
            if online and self._online_since is None:
                self._online_since = time.monotonic()
            elif not online:
                self._online_since = None
                self.wifi_frequency_mhz = None
                self.wifi_band_hold = False
                self.wifi_band_hold_reason = None
                self.unit_uptime_s = None
                self.arrival_hold = False
                self.arrival_hold_reason = None
                self.ignition_state = "unknown"
                self.ignition_off_monotonic = None
                self.ignition_off_wall = None
                self.sleep_window_started_monotonic = None
                self.ignition_hold = False
                self.ignition_hold_reason = None
                self.backlog_known = False
                self.unit_observation_failed()
            self.unit_online = online

    def _unit_observation_fresh(self, *, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        return (
            self.unit_online
            and not self._unit_observation_failed
            and self._unit_observed_monotonic is not None
            and now - self._unit_observed_monotonic <= UNIT_OBSERVATION_TTL_S
        )

    def unit_observation_failed(self) -> None:
        """Keep the last-success time visible, but invalidate its power/deadline claims."""
        with self._lock:
            self._unit_observation_failed = True
            self.unit_uptime_s = None
            self.ignition_state = "unknown"
            self._observed_ignition_state = "unknown"
            self._observed_off_monotonic = None
            self._observed_off_wall = None
            self._observed_off_window_s = None
            self._observed_off_quiet_window_s = None
            self._unit_deadline_monotonic = None
            self._unit_deadline_fresh_until = None
            self._unit_edge_wall = None

    def observe_unit_runtime(self, observation: RuntimeObservation) -> bool:
        """Publish current power state; return whether a different boot was observed.

        An already-off arrival needs fresh boot-bound evidence recorded on the unit.
        Otherwise only a fresh on→off pair on the same boot anchors the estimate. Later
        property writes do not prove a native timer restart and cannot extend it.
        """
        with self._lock:
            from app.ingest.maintenance import get_controller

            get_controller().observe(observation)
            now = time.monotonic()
            changed_boot = (
                (
                    self._unit_boot_id is not None
                    and self._unit_boot_id != observation.boot_id
                    and observation.boot_id is not None
                )
                or (
                    self._unit_boot_count is not None
                    and observation.boot_count is not None
                    and self._unit_boot_count != observation.boot_count
                )
                or (
                    self._unit_boot_id is None
                    and self.unit_uptime_s is not None
                    and observation.uptime_s + 5 < self.unit_uptime_s
                )
            )
            same_boot = not changed_boot and (
                (self._unit_boot_id is not None and self._unit_boot_id == observation.boot_id)
                or (
                    self._unit_boot_count is not None
                    and self._unit_boot_count == observation.boot_count
                )
            )
            previous_fresh = self._unit_observation_fresh()
            previous_state = self._observed_ignition_state
            previous_window = self._observed_window_s
            if not same_boot or not previous_fresh:
                self._observed_off_monotonic = None
                self._observed_off_wall = None
                self._observed_off_window_s = None
                self._observed_off_quiet_window_s = None
            if not same_boot:
                self.ignition_off_monotonic = None
                self.ignition_off_wall = None
                self.sleep_window_started_monotonic = None
                self._operational_deadline_monotonic = None
                self._operational_deadline_from_unit = False
                self._unit_edge_bounds = None
                self._last_observed_on_uptime_s = None
            if changed_boot:
                self._online_since = now
                self.backlog_known = False
                self.arrival_hold = False
                self.arrival_hold_reason = None
                self.wifi_frequency_mhz = None
                self.wifi_band_hold = False
                self.wifi_band_hold_reason = None
                self.ignition_hold = False
                self.ignition_hold_reason = None
                # Cancellation is cooperative: the pull retains ownership until its
                # socket/filesystem workers and radio restoration have completed.
                self.cancel(reason="unit_reboot")
            self.set_unit_online(True)
            self._unit_boot_id = observation.boot_id
            self._unit_boot_count = observation.boot_count
            self._unit_observed_at = datetime.now(UTC)
            self._unit_observed_monotonic = now
            self._unit_observation_failed = False
            self._observed_uptime_s = self.unit_uptime_s = observation.uptime_s
            self._observed_ignition_state = self.ignition_state = observation.ignition_state
            self._observed_window_s = observation.sleep_window_s
            self._unit_deadline_monotonic = None
            self._unit_deadline_fresh_until = None
            self._unit_edge_wall = None
            if observation.sleep_window_s is not None:
                self.sleep_window_s = observation.sleep_window_s
            if observation.ignition_state == "off":
                self.ignition_hold = False
                self.ignition_hold_reason = None
                if same_boot and previous_fresh and previous_state == "on":
                    self._observed_off_monotonic = now
                    self._observed_off_wall = self._unit_observed_at
                    self._observed_off_window_s = observation.sleep_window_s
                    # A property update between samples could land on either side of
                    # the native latch. Quieting uses the smaller known duration.
                    self._observed_off_quiet_window_s = (
                        min(previous_window, observation.sleep_window_s)
                        if previous_window is not None and observation.sleep_window_s is not None
                        else None
                    )
                    self.ignition_off_monotonic = now
                    self.ignition_off_wall = self._unit_observed_at
                evidence = observation.validated_sleep_deadline()
                if (
                    evidence is not None
                    and self._last_observed_on_uptime_s is not None
                    and evidence.off_upper_elapsed_ms / 1000 <= self._last_observed_on_uptime_s
                ):
                    # A freshly published document can still carry the preceding
                    # trip's edge while the logger observes this ON→OFF cycle.
                    # A bracket straddling our last ON is valid and conservative.
                    evidence = None
                if evidence is not None and self._unit_edge_bounds is not None:
                    bounds = (evidence.off_lower_elapsed_ms, evidence.off_upper_elapsed_ms)
                    if bounds != self._unit_edge_bounds:
                        if bounds[0] > self._unit_edge_bounds[1]:
                            # Hibernation preserves boot identity. A newly witnessed
                            # local ON→OFF identifies the next trip's separate timer.
                            self._operational_deadline_monotonic = None
                            self._operational_deadline_from_unit = False
                            self._observed_off_monotonic = None
                            self._observed_off_wall = None
                            self._observed_off_window_s = None
                            self._observed_off_quiet_window_s = None
                        else:
                            evidence = None  # Overlap/regression cannot prove a new timer.
                if evidence is not None:
                    if not self._operational_deadline_from_unit:
                        # The local tracker brackets OFF and captures the duration
                        # before policy rewrites. That is stronger than an earlier
                        # server sample of the configurable duration, which may have
                        # changed before the native timer latched it at OFF.
                        self._operational_deadline_monotonic = None
                        self._operational_deadline_from_unit = True
                    # Retire the weaker server edge. If local proof later expires,
                    # it must not fall back to a different property's guessed timer.
                    self._observed_off_monotonic = None
                    self._observed_off_wall = None
                    self._observed_off_window_s = None
                    self._observed_off_quiet_window_s = None
                    self._unit_edge_bounds = (
                        evidence.off_lower_elapsed_ms,
                        evidence.off_upper_elapsed_ms,
                    )
                    elapsed = observation.uptime_s - evidence.off_lower_elapsed_ms / 1000
                    self._unit_deadline_monotonic = (
                        now + evidence.window_s - elapsed - RUNTIME_OBSERVATION_TIMEOUT_S
                    )
                    age = observation.uptime_s - evidence.observed_elapsed_ms / 1000
                    self._unit_deadline_fresh_until = now + SLEEP_DEADLINE_EVIDENCE_TTL_S - age
                    self._unit_edge_wall = self._unit_observed_at - timedelta(seconds=elapsed)
            else:
                if observation.ignition_state == "on":
                    self._last_observed_on_uptime_s = max(
                        observation.uptime_s, self._last_observed_on_uptime_s or 0
                    )
                self._observed_off_monotonic = None
                self._observed_off_wall = None
                self._observed_off_window_s = None
                self._observed_off_quiet_window_s = None
                self.ignition_off_monotonic = None
                self.ignition_off_wall = None
                self.sleep_window_started_monotonic = None
                if observation.ignition_state == "on" or not self._operational_deadline_from_unit:
                    # An unreadable ACC sample is not a new timer. Keep its accepted
                    # unit ceiling for recovery and same-edge revalidation; current
                    # public/admission proof was already cleared above.
                    self._operational_deadline_monotonic = None
                    self._operational_deadline_from_unit = False
            credible = self._credible_countdown_remaining()
            if credible is not None:
                deadline = now + credible
                self._operational_deadline_monotonic = (
                    min(self._operational_deadline_monotonic, deadline)
                    if self._operational_deadline_monotonic is not None
                    else deadline
                )
            return changed_boot

    def _unit_countdown_remaining(self, *, now: float | None = None) -> float | None:
        now = time.monotonic() if now is None else now
        if (
            self._unit_deadline_monotonic is None
            or self._unit_deadline_fresh_until is None
            or now >= self._unit_deadline_fresh_until
        ):
            return None
        return max(0.0, self._unit_deadline_monotonic - now)

    def _credible_countdown_remaining(self, *, now: float | None = None) -> float | None:
        """Conservative budget for admission; never resurrect cached logger evidence."""
        now = time.monotonic() if now is None else now
        if not self._unit_observation_fresh(now=now) or self._observed_ignition_state != "off":
            return None
        from app.ingest.maintenance import get_controller

        maintenance = get_controller()
        maintenance_remaining = maintenance.remaining(self._unit_boot_id)
        if maintenance_remaining is not None:
            return maintenance_remaining
        if maintenance.native_cancelled(self._unit_boot_id):
            return None
        candidates = []
        unit_remaining = self._unit_countdown_remaining(now=now)
        if unit_remaining is not None:
            candidates.append(unit_remaining)
        if (
            self._observed_off_monotonic is not None
            and self._observed_off_quiet_window_s is not None
        ):
            candidates.append(
                max(
                    0.0,
                    self._observed_off_monotonic
                    + self._observed_off_quiet_window_s
                    - now
                    - RADIO_QUIET_OBSERVATION_MARGIN_S,
                )
            )
        if candidates and self._operational_deadline_monotonic is not None:
            candidates.append(max(0.0, self._operational_deadline_monotonic - now))
        return min(candidates) if candidates else None

    def _countdown(self) -> _Countdown:
        now = time.monotonic()
        if not self._unit_observation_fresh(now=now):
            return _Countdown(None, "unknown", "Waiting for a fresh head-unit power observation")
        if self._observed_ignition_state == "on":
            return _Countdown(None, "not_running", "Ignition is on")
        if self._observed_ignition_state != "off":
            return _Countdown(None, "unknown", "Head-unit ignition state is unknown")
        from app.ingest.maintenance import get_controller

        if get_controller().native_cancelled(self._unit_boot_id):
            return _Countdown(
                None,
                "not_running",
                "Native countdown cancellation was attempted for maintenance; a real ignition cycle restarts it.",
            )
        unit_remaining = self._unit_countdown_remaining(now=now)
        server_remaining = (
            max(0.0, self._observed_off_monotonic + self._observed_off_window_s - now)
            if self._observed_off_monotonic is not None and self._observed_off_window_s is not None
            else None
        )
        from_unit = unit_remaining is not None and (
            server_remaining is None or unit_remaining <= server_remaining
        )
        remaining = unit_remaining if from_unit else server_remaining
        if remaining is None:
            return _Countdown(
                None, "unknown", "Ignition was already off when observed; sleep deadline unknown"
            )
        credible = self._credible_countdown_remaining(now=now)
        validity = max(0.0, UNIT_OBSERVATION_TTL_S - (now - self._unit_observed_monotonic))
        if from_unit:
            validity = min(validity, max(0.0, self._unit_deadline_fresh_until - now))
        return _Countdown(
            min(remaining, credible) if credible is not None else remaining,
            "estimated",
            "Estimated from head-unit ignition-off evidence; its timer can differ"
            if from_unit
            else "Estimated from an observed ignition-off transition",
            "unit" if from_unit else "server",
            validity,
            self._unit_edge_wall if from_unit else self._observed_off_wall,
        )

    def _observed_countdown(self) -> tuple[float | None, str, str | None]:
        countdown = self._countdown()
        return countdown.remaining_s, countdown.source, countdown.reason

    def radio_recovery_remaining_s(self) -> float | None:
        """Fresh awake budget for optional verification, without changing admission."""
        with self._lock:
            return self._credible_countdown_remaining()

    def radio_quieting_allowed(self) -> bool:
        """Require a fresh, conservatively long-enough estimate before NEW quieting.

        An unreadable deadline, a server restart while already parked, or a property
        rewrite must not manufacture a full sleep window. Restoration never calls this.
        """
        with self._lock:
            remaining = self._credible_countdown_remaining()
            from app.ingest.maintenance import get_controller

            # Durable recorded-cycle clearance happens outside this status lock.
            # Its first OFF snapshot may precede fsync, so require another fresh
            # observation to freeze the native watchdog deadline before quieting.
            if (
                remaining is not None
                and get_controller().remaining(self._unit_boot_id) is None
                and self._operational_deadline_monotonic is None
            ):
                remaining = None
            if remaining is None:
                reason = (
                    "Waiting for radio shutdown: the remaining head-unit sleep time is unknown."
                )
            elif remaining <= RADIO_QUIET_MIN_REMAINING_S:
                reason = (
                    "Waiting for radio shutdown: at most one minute remains before sleep after allowing "
                    "for observation uncertainty."
                )
            else:
                reason = None
            self.radio_quieting_hold = reason is not None
            self.radio_quieting_hold_reason = reason
            return reason is None

    def set_radio_quieting_hold(self, reason: str | None) -> None:
        """Explain a postponed copy until the requested radio shutdown is verified."""
        with self._lock:
            self.radio_quieting_hold = reason is not None
            self.radio_quieting_hold_reason = reason

    def set_wifi(self, frequency_mhz: int | None, *, held: bool, reason: str | None) -> None:
        with self._lock:
            self.wifi_frequency_mhz = frequency_mhz
            self.wifi_band_hold = held
            self.wifi_band_hold_reason = reason if held else None

    def set_destination_space(
        self, free_bytes: int | None, *, held: bool = False, reason: str | None = None
    ) -> None:
        with self._lock:
            self.destination_free_bytes = free_bytes
            self.space_hold = held
            self.space_hold_reason = reason if held else None

    def set_arrival(self, uptime_s: float | None, *, held: bool, reason: str | None) -> None:
        with self._lock:
            self.unit_uptime_s = uptime_s
            self.arrival_hold = held
            self.arrival_hold_reason = reason if held else None

    def set_ignition(
        self,
        *,
        held: bool,
        reason: str | None,
        state: str | None = None,
    ) -> None:
        with self._lock:
            self.ignition_hold = held
            self.ignition_hold_reason = reason if held else None
            if state:
                self.ignition_state = state
            elif held:
                self.ignition_state = "on"
            else:
                self.ignition_state = "off"

            if self.ignition_state == "off":
                if self.ignition_off_monotonic is None:
                    self.ignition_off_monotonic = time.monotonic()
                    self.ignition_off_wall = datetime.now(UTC)
            elif self.ignition_state == "on":
                self.ignition_off_monotonic = None
                self.ignition_off_wall = None

    def set_ignition_state(self, state: str) -> None:
        """Update the ACC state directly (e.g. from a webhook or background probe)."""
        with self._lock:
            self.ignition_state = state
            if state == "off":
                if self.ignition_off_monotonic is None:
                    self.ignition_off_monotonic = time.monotonic()
                    self.ignition_off_wall = datetime.now(UTC)
                self.ignition_hold = False
                self.ignition_hold_reason = None
            elif state == "on":
                self.ignition_off_monotonic = None
                self.ignition_off_wall = None
                self.sleep_window_started_monotonic = None

    def set_sleep_window(self, seconds: int, *, restarted: bool = False) -> None:
        """Record the configured window and existing watchdog's operational write anchor.

        ``restarted`` means a caller wrote the property; it is not proof that the vendor
        countdown restarted. Reading a changed value cannot identify when it was written,
        and reading the same value cannot exclude a rewrite. Public countdowns never use
        this anchor: they require a fresh, same-boot observed ignition-off transition.
        """
        with self._lock:
            seconds = max(1, int(seconds))
            changed = seconds != self.sleep_window_s
            self.sleep_window_s = seconds
            if restarted or changed:
                self.sleep_window_started_monotonic = time.monotonic()

    def set_recorder_health(self, summary: str, *, ok: bool) -> None:
        with self._lock:
            self.recorder_health = summary
            self.recorder_health_ok = ok
            self.recorder_health_at = datetime.now(UTC)

    def online_for(self) -> float:
        """Seconds the unit has been continuously on the network; 0.0 while it is not.

        This is what gates the radio quieting: a connection younger than its guard is a
        car that may be about to reverse out of range, and its Bluetooth is left alone.
        Undercounting is the safe direction, which is why a fresh process that finds the
        unit already present starts the clock at first sight rather than guessing.
        """
        with self._lock:
            if self._online_since is None:
                return 0.0
            return time.monotonic() - self._online_since

    def set_state(self, state: RunState) -> None:
        with self._lock:
            self.state = state

    def add_bytes(self, count: int) -> None:
        # Called from the receiving thread for every socket read; no logging here.
        with self._lock:
            self.bytes_done += count
            now = time.monotonic()
            if not self._samples or now - self._samples[-1][0] >= _SAMPLE_INTERVAL_S:
                self._samples.append((now, self.bytes_done))
                while len(self._samples) > 1 and now - self._samples[0][0] >= _SPEED_WINDOW_S:
                    self._samples.popleft()

    def file_started(self, name: str) -> None:
        with self._lock:
            self.current_file = name

    def file_done(self, name: str) -> None:
        # Cleared rather than left pointing at *name*. This used to hold the file that had
        # just finished, so the page named the previous recording during the gap before the
        # next one started -- reading, to anyone watching, as though the transfer had gone
        # backwards.
        with self._lock:
            if name not in self._completed_files:
                self._completed_files[name] = next(
                    (plan[name] for plan in self._plans.values() if name in plan), 0
                )
                self.files_done = len(self._completed_files)
                self._update_plan_totals()
            self.current_file = None

    # -- reporting -----------------------------------------------------------------------

    def elapsed(self) -> float:
        started = self._started_at
        return time.monotonic() - started if started is not None else 0.0

    def throughput_mbs(self) -> float:
        """The whole-run average, which is what the history table and MQTT report."""
        elapsed = self.elapsed()
        if elapsed <= 0 or not self.bytes_done:
            return 0.0
        return round(self.bytes_done / elapsed / 1_000_000, 2)

    def speed_recent_mbs(self) -> float:
        """The rate over the last few seconds, which is what a person watching wants."""
        if len(self._samples) < 2:
            return 0.0
        first_at, first_bytes = self._samples[0]
        last_at, last_bytes = self._samples[-1]
        # add_bytes() cannot evict stale samples while a socket read is stuck.
        if time.monotonic() - last_at >= _SPEED_WINDOW_S:
            return 0.0
        span = last_at - first_at
        if span <= 0:
            return 0.0
        return round((last_bytes - first_bytes) / span / 1_000_000, 2)

    def eta_seconds(self) -> float | None:
        """Time to the end of *this run's* plan, or None when that cannot be said honestly.

        Only offered while bytes are actually moving. An estimate produced from the run
        average during the connect would be wrong by a factor of several, and one offered
        while the transfer is stalled would count down through a transfer that is not
        happening -- both worse than showing nothing.
        """
        if self.phase is not Phase.TRANSFERRING:
            return None
        remaining = self.bytes_total - self.bytes_done
        rate = self.speed_recent_mbs() * 1_000_000
        if remaining <= 0 or rate <= 0:
            return None
        return round(remaining / rate, 1)

    def ignition_off_elapsed_s(self) -> int:
        """Seconds since the ignition went off, or ``0`` if that is not known.

        The head unit's sleep countdown starts here, not when a backup gets around to
        arming its watchdog, and the gap between the two is everything the run does first
        -- the webhook, the probe, the card inventory, the radio capture. Handing that gap
        to the watchdog is what lets it aim at the real sleep instant instead of one a
        minute late.
        """
        if self.ignition_state != "off" or self.ignition_off_monotonic is None:
            return 0
        return int(max(0.0, time.monotonic() - self.ignition_off_monotonic))

    def _countdown_anchor(self) -> float | None:
        """Legacy radio-watchdog estimate; not a verified native sleep deadline."""
        anchor = self.sleep_window_started_monotonic
        if anchor is None or (
            self.ignition_off_monotonic is not None and self.ignition_off_monotonic > anchor
        ):
            anchor = self.ignition_off_monotonic
        return anchor

    def sleep_countdown_elapsed_s(self) -> int:
        """Encode the earliest credible deadline, falling back to legacy recovery state."""
        if self.ignition_state != "off":
            return 0
        if self._operational_deadline_monotonic is not None:
            # The detached watchdog subtracts elapsed from the current property. Encode
            # the earlier credible deadline even when a later write enlarged that property.
            remaining = max(0.0, self._operational_deadline_monotonic - time.monotonic())
            return max(0, math.ceil(self.sleep_window_s - remaining))
        anchor = self._countdown_anchor()
        if anchor is None:
            return 0
        return int(max(0.0, time.monotonic() - anchor))

    def sleep_deadline_uptime_s(self) -> int | None:
        """A frozen device elapsed-time ceiling for the detached recovery watchdog."""
        with self._lock:
            from app.ingest.maintenance import get_controller

            if get_controller().native_cancelled(self._unit_boot_id):
                # The separate maintenance lease is never a fabricated native deadline.
                return None
            if (
                self._credible_countdown_remaining() is None
                or self._operational_deadline_monotonic is None
                or self._unit_observed_monotonic is None
                or self._observed_uptime_s is None
            ):
                return None
            return max(
                0,
                math.floor(
                    self._observed_uptime_s
                    + self._operational_deadline_monotonic
                    - self._unit_observed_monotonic
                ),
            )

    def sleep_countdown_remaining_s(self) -> float | None:
        """Operational transfer budget, or None if offline.

        A verified maintenance lease has its own bound; it never claims that the
        cancelled vendor timer will sleep the unit when that lease expires.
        """
        if not self.unit_online:
            return None
        from app.ingest.maintenance import get_controller

        maintenance = get_controller()
        maintenance_remaining = maintenance.remaining(self._unit_boot_id)
        if maintenance_remaining is not None and self._observed_ignition_state == "off":
            return maintenance_remaining
        if maintenance.native_cancelled(self._unit_boot_id):
            return 0.0
        if self.ignition_state == "on":
            return float(self.sleep_window_s)
        if self.ignition_state == "off":
            if self._operational_deadline_monotonic is not None:
                return max(0.0, self._operational_deadline_monotonic - time.monotonic())
            anchor = self._countdown_anchor()
            if anchor is not None:
                elapsed = time.monotonic() - anchor
                return max(0.0, float(self.sleep_window_s) - elapsed)
            if self._started_at is not None:
                elapsed = time.monotonic() - self._started_at
                return max(0.0, float(self.sleep_window_s) - elapsed)
            return float(self.sleep_window_s)
        if self._started_at is not None:
            elapsed = time.monotonic() - self._started_at
            return max(0.0, float(self.sleep_window_s) - elapsed)
        return float(self.sleep_window_s)

    def _copy_reserve_s(self) -> float:
        """Mirror the watchdog's cutoff for a quiet footage transfer only."""
        quiet = self.quiet_requested
        if quiet is None:
            quiet = bool(self._plans.get("footage")) and bool(ingest_setting("quiet_radios"))
        return float(WATCHDOG_SLEEP_GUARD_S + WATCHDOG_SERVER_STOP_RESERVE_S) if quiet else 0.0

    def sleep_window_prediction(self, *, observed_only: bool = False) -> dict[str, object] | None:
        """Compare the plan with the time available to copy before radio restoration."""
        if not self.unit_online:
            return None

        remaining = (
            self._observed_countdown()[0] if observed_only else self.sleep_countdown_remaining_s()
        )
        if remaining is None:
            return None

        reserve = self._copy_reserve_s()
        copy_remaining = round(max(0.0, remaining - reserve), 1)
        eta = self.eta_seconds()
        if eta is not None:
            est_duration = eta
        elif self.phase is Phase.TRANSFERRING and self.bytes_done > 0:
            # Once the stream starts, do not replace an expired speed with a band guess
            # or the whole-run average. Wait for fresh samples after an interruption.
            return None
        elif self.bytes_total > 0 and self.phase is Phase.TRANSFERRING:
            speed = 25.0 if (self.wifi_frequency_mhz and self.wifi_frequency_mhz >= 4900) else 5.0
            est_duration = round(self.bytes_total / (speed * 1_000_000), 1)
        elif self.backlog_known and self.backlog_files == 0:
            if self.active_skipped or self.obd_inventory_clear is False:
                return None
            return {
                "will_pass": True,
                "headroom_s": copy_remaining,
                "copy_remaining_s": copy_remaining,
                "reserve_s": reserve,
                "estimated_duration_s": 0.0,
                "summary": "No footage waiting to copy",
            }
        elif self.backlog_known and self.backlog_bytes > 0:
            speed = 25.0 if (self.wifi_frequency_mhz and self.wifi_frequency_mhz >= 4900) else 5.0
            if self.speed_recent_mbs() > 0:
                speed = self.speed_recent_mbs()
            elif self.throughput_mbs() > 0:
                speed = self.throughput_mbs()
            est_duration = round(self.backlog_bytes / (speed * 1_000_000), 1)
        else:
            return None

        headroom = round(copy_remaining - est_duration, 1)
        will_pass = headroom >= 0

        headroom_abs = abs(headroom)
        m = int(headroom_abs // 60)
        s = int(headroom_abs % 60)
        time_str = f"{m}m {s}s" if m > 0 else f"{s}s"

        if reserve:
            summary = (
                f"Estimated to finish with ~{time_str} to spare before radio restoration"
                if will_pass
                else f"About {time_str} short before radio restoration"
            )
        elif will_pass:
            summary = f"Will complete with ~{time_str} headroom before sleep"
        else:
            summary = f"Exceeds sleep window by ~{time_str} (chunked transfer will save progress and resume next trip)"

        return {
            "will_pass": will_pass,
            "headroom_s": headroom,
            "copy_remaining_s": copy_remaining,
            "reserve_s": reserve,
            "estimated_duration_s": est_duration,
            "summary": summary,
        }

    def activity(self) -> dict[str, object]:
        """Small, consistent view for navigation. Never poll the camera here."""
        with self._lock:
            return {
                "state": self.state.value,
                "phase": self.phase.value,
                "unit_online": self.unit_online,
                "space_hold": self.space_hold,
                "wifi_band_hold": self.wifi_band_hold,
                "radio_quieting_hold": self.radio_quieting_hold,
                "cancellation_requested": self._running and self._cancel.is_set(),
            }

    def snapshot(self) -> dict[str, object]:
        """The shape consumed by /api/ingest/status, external clients and the UI.

        Every field added here is additive. ``state`` in particular keeps exactly the
        meaning it has always had, because it is what API clients, the
        webhook and the MQTT topics publish -- ``phase`` sits alongside it rather than
        refining it, so an existing automation cannot be broken by this file.
        """
        with self._lock:
            fresh = self._unit_observation_fresh()
            countdown = self._countdown()
            prediction = self.sleep_window_prediction(observed_only=True)
            return {
                "state": self.state.value,
                "phase": self.phase.value,
                "cancellation_requested": self._running and self._cancel.is_set(),
                "unit_online": self.unit_online,
                "files_total": self.files_total,
                "files_done": self.files_done,
                "bytes_total": self.bytes_total,
                "bytes_done": self.bytes_done,
                "throughput_mbs": self.throughput_mbs(),
                "speed_mbs_recent": self.speed_recent_mbs(),
                "eta_seconds": self.eta_seconds(),
                "current_file": self.current_file,
                "backlog_files": self.backlog_files,
                "backlog_bytes": self.backlog_bytes,
                "backlog_known": self.backlog_known,
                "active_skipped": self.active_skipped,
                "obd_inventory_clear": self.obd_inventory_clear,
                "policy_deferred_files": self.policy_deferred_files,
                "policy_deferred_bytes": self.policy_deferred_bytes,
                "policy_deferred_until_utc": self.policy_deferred_until_utc,
                "analysis_wait_until_utc": self.analysis_wait_until_utc,
                "analysis_wait_reason": self.analysis_wait_reason,
                "wifi_frequency_mhz": self.wifi_frequency_mhz,
                "wifi_band_hold": self.wifi_band_hold,
                "wifi_band_hold_reason": self.wifi_band_hold_reason,
                "destination_free_bytes": self.destination_free_bytes,
                "space_hold": self.space_hold,
                "space_hold_reason": self.space_hold_reason,
                "unit_uptime_s": self._observed_uptime_s if fresh else None,
                "unit_observed_at": (
                    self._unit_observed_at.isoformat() if self._unit_observed_at else None
                ),
                "unit_observation_fresh": fresh,
                "unit_observation_age_s": (
                    round(max(0.0, time.monotonic() - self._unit_observed_monotonic), 1)
                    if self._unit_observed_monotonic is not None
                    else None
                ),
                "unit_observation_ttl_s": UNIT_OBSERVATION_TTL_S,
                "arrival_hold": self.arrival_hold,
                "arrival_hold_reason": self.arrival_hold_reason,
                "ignition_hold": self.ignition_hold,
                "ignition_hold_reason": self.ignition_hold_reason,
                "radio_quieting_hold": (
                    self.radio_quieting_hold
                    and (self._running or self.state is RunState.IDLE)
                    and self.unit_online
                ),
                "radio_quieting_hold_reason": (
                    self.radio_quieting_hold_reason
                    if (self._running or self.state is RunState.IDLE) and self.unit_online
                    else None
                ),
                "sleep_window_seconds": self.sleep_window_s,  # Next-timer policy, not time left.
                "sleep_countdown_remaining_s": (
                    round(countdown.remaining_s, 1) if countdown.remaining_s is not None else None
                ),
                "sleep_countdown_source": countdown.source,
                "sleep_countdown_reason": countdown.reason,
                "sleep_countdown_valid_for_s": countdown.valid_for_s,
                "sleep_countdown_evidence_source": countdown.evidence_source,
                "ignition_state": self._observed_ignition_state if fresh else "unknown",
                "ignition_off_at": (countdown.off_at.isoformat() if countdown.off_at else None),
                "sleep_window_prediction": prediction,
                "recorder_health": self.recorder_health,
                "recorder_health_ok": self.recorder_health_ok,
                "recorder_health_at": (
                    self.recorder_health_at.isoformat() if self.recorder_health_at else None
                ),
                "started_at": self._started_wall.isoformat() if self._started_wall else None,
                "last_success_ts": self.last_success.isoformat() if self.last_success else None,
                "last_error": self.last_error,
                "last_stop_reason": self.last_stop_reason,
                "last_radio_recovery_pending": self.last_radio_recovery_pending,
            }


_status: IngestStatus | None = None


def get_status() -> IngestStatus:
    global _status
    if _status is None:
        _status = IngestStatus()
    return _status


async def hydrate_last_success(session=None) -> datetime | None:
    """Load the last completed, non-empty successful run into the live status singleton.

    This is deliberately called once during application startup. The status endpoint stays
    a lock-protected in-memory snapshot, while the user-visible "Last copied" value survives
    a container restart by being recovered from ``ingest_runs``.
    """
    from sqlalchemy import select

    from app.db.models import IngestRun

    stmt = (
        select(IngestRun.finished_at)
        .where(
            IngestRun.state == RunState.OK.value,
            IngestRun.files_transferred > 0,
            IngestRun.finished_at.is_not(None),
        )
        .order_by(IngestRun.finished_at.desc())
        .limit(1)
    )

    if session is not None:
        observed = await session.scalar(stmt)
    else:
        from app.db.session import session_scope

        async with session_scope() as s:
            observed = await s.scalar(stmt)

    get_status().set_last_success(observed)
    return observed


def reset_status_for_tests() -> None:
    global _status
    _status = None
