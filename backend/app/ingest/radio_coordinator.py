"""Durable ingest/radio state machine and restart reconciliation.

The ordinary ingest status is intentionally memory-only.  Radio ownership cannot be:
an unclean process exit may leave Bluetooth or a hotspot different from the operator's
baseline, so intent is committed before every side effect and verification afterwards.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app.config import get_config
from app.core.logging import get_logger
from app.core.metrics import get_metrics
from app.core.process_lock import ProcessFileLock, try_acquire
from app.db.models import IngestRadioTransition
from app.db.retry import is_locked_error
from app.db.session import get_engine, session_scope
from app.ingest import adb, obd_control, origin, radios
from app.ingest.obd_storage import redact
from app.ingest.status import get_status

log = get_logger(__name__)

# Longer than SQLite's 30-second busy timeout: a healthy owner queued behind another
# writer must not be mistaken for a dead process and fenced out while it can still issue
# a device command.
LEASE_TTL_S = 45.0
HEARTBEAT_INTERVAL_S = 10.0
# Wait in short transactions within the already-proven lease, leaving time to stop
# transfer and restore. Contention cannot extend ownership or resurrect an expired row.
CHECKPOINT_BUSY_TIMEOUT_MS = 1_000
CHECKPOINT_LOCK_RETRY_S = 0.1
CHECKPOINT_MAX_RETRY_S = 25.0
CHECKPOINT_RECOVERY_HEADROOM_S = 10.0
RADIO_RESTORE_TIMEOUT_S = 120.0
# Keep time for watchdog disarm and logger release (up to four 6s ADB commands).
RESTORE_FINISH_RESERVE_S = 30.0
LOGGER_QUIESCE_RENEW_INTERVAL_S = 20.0
LOGGER_QUIESCE_HEADROOM_S = 90.0
LOGGER_RADIO_RECOVERY_MARGIN_S = 30.0
MAX_WATCHDOG_DEADLINE_S = 480
PROCESS_FENCE_NAME = ".ingest-radio-transition.lock"
# How often a quieted backup re-reads the ignition. The car can leave home Wi-Fi about
# ten seconds after the engine starts (3 Nov: 11 s), and the radios have to be handed
# back while the unit is still reachable, so this is much tighter than the heartbeat.
IGNITION_POLL_S = 3.0
IGNITION_PROBE_TIMEOUT_S = 3.0


class TransitionPhase(StrEnum):
    PREPARING = "preparing"
    FINALISING_OBD = "finalising_obd"
    TRANSFERRING_OBD = "transferring_obd"
    CAPTURING_RADIO_STATE = "capturing_radio_state"
    DISABLING_RADIOS = "disabling_radios"
    INGESTING = "ingesting"
    RESTORING_RADIOS = "restoring_radios"
    RESUMING_OBD = "resuming_obd"
    COMPLETE = "complete"
    FAILED = "failed"
    RECOVERY_REQUIRED = "recovery_required"


class TransitionBusy(RuntimeError):
    """Another process already owns radio control."""


class RadioTransitionError(RuntimeError):
    """A safe, fully-restorable radio transition could not be completed."""


class RadioWindowEnding(RadioTransitionError):
    """A positively witnessed native sleep deadline requires an orderly transfer stop."""

    reason_code = "native_sleep_deadline"

    def __init__(self, recovery_state: str = "deadline_approaching") -> None:
        if recovery_state not in {"deadline_approaching", "restoring", "unit_report"}:
            raise ValueError("invalid radio window-ending state")
        self.recovery_state = recovery_state
        super().__init__("native sleep deadline is ending the backup window")


class RadioIgnitionOn(RadioWindowEnding):
    """The driver is back: hand the radios back now instead of finishing the backlog.

    An orderly stop exactly like a closing sleep window -- committed files are kept, the
    rest stays on the card, and restoration must still pass every baseline check -- but
    its cause is the ACC line reading on while a backup holds Bluetooth and the hotspot.
    """

    reason_code = "ignition_on"

    def __init__(self) -> None:
        self.recovery_state = "ignition_on"
        RadioTransitionError.__init__(self, "the ignition came on during the backup")


def _now() -> datetime:
    return datetime.now(UTC)


def _lease_deadline() -> datetime:
    return _now() + timedelta(seconds=LEASE_TTL_S)


def _process_fence_path() -> Path:
    return get_config().data_dir / PROCESS_FENCE_NAME


def _error_text(error: object) -> str:
    text = " ".join(redact(error).splitlines()).strip()
    return text[:1000] or type(error).__name__


@dataclass(slots=True)
class _CheckpointTiming:
    """Aggregate time across attempts, including the attempt that failed."""

    stage: str = "budget"
    elapsed: dict[str, float] = field(default_factory=dict)

    @contextlib.contextmanager
    def measure(self, stage: str) -> Iterator[None]:
        self.stage = stage
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            yield
        finally:
            self.elapsed[stage] = self.elapsed.get(stage, 0.0) + (loop.time() - start)


@dataclass(slots=True)
class RadioTransition:
    id: int
    transition_id: str
    lease_owner: str
    address: str
    logger_status_path: str | None
    controller: radios.RadioController
    watchdog_deadline_s: int
    process_fence: ProcessFileLock = field(repr=False)
    allow_zlink_rearm: bool = False
    lease_loss_callback: Callable[[], object] | None = field(default=None, repr=False)
    #: Stop the backup and restore the radios as soon as the ignition reads on.
    stop_on_ignition: bool = False
    _heartbeat_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _ignition_task: asyncio.Task[None] | None = field(default=None, repr=False)
    _restore_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _logger_control_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _restore_result: bool | None = field(default=None, repr=False)
    _closed: bool = False
    _hotspot_config: tuple[str, str] | None = field(default=None, repr=False)
    _hotspot_restore_mode: str | None = field(default=None, repr=False)
    _untracked_capsule_ref: str | None = field(default=None, repr=False)
    _lease_lost_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _lease_loss_error: RadioTransitionError | None = field(default=None, repr=False)
    _logger_request_id: str | None = field(default=None, repr=False)
    _logger_renew_after: float | None = field(default=None, repr=False)
    _logger_valid_until: float | None = field(default=None, repr=False)
    _logger_resumed: bool = field(default=False, repr=False)
    _lease_valid_until: float | None = field(default=None, repr=False)
    _last_lease_commit: float | None = field(default=None, repr=False)
    _heartbeat_due: float | None = field(default=None, repr=False)
    _restoring_task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _radios_quiet: bool = field(default=False, repr=False)

    @property
    def lease_lost(self) -> bool:
        return self._lease_lost_event.is_set()

    @property
    def lease_loss_error(self) -> RadioTransitionError | None:
        return self._lease_loss_error

    async def wait_for_lease_loss(self) -> RadioTransitionError:
        await self._lease_lost_event.wait()
        assert self._lease_loss_error is not None
        return self._lease_loss_error

    def raise_if_lease_lost(self) -> None:
        if self._lease_loss_error is not None:
            raise self._lease_loss_error

    def _signal_lease_loss(self, error: object) -> None:
        if self._lease_lost_event.is_set():
            return
        if isinstance(error, RadioWindowEnding):
            lease_error = error
        elif isinstance(error, radios.WatchdogWindowEnding):
            lease_error = RadioWindowEnding(error.recovery_state)
        else:
            lease_error = RadioTransitionError(
                f"durable ingest radio lease was lost: {_error_text(error)}"
            )
        self._lease_loss_error = lease_error
        self._lease_lost_event.set()
        if self.lease_loss_callback is not None:
            try:
                self.lease_loss_callback()
            except Exception as exc:
                log.error(
                    "could not signal pull cancellation after lease loss", error=_error_text(exc)
                )

    async def _classify_watchdog_stop(self, error: object) -> object:
        if isinstance(error, (RadioWindowEnding, radios.WatchdogWindowEnding)):
            return error
        # The detached process can finish and clean its private artifacts before this
        # health poll. Only this transition's token-authenticated, recent pre-sleep
        # report is positive evidence of that normal ending; absence remains failure.
        async with session_scope() as session:
            row = await session.scalar(
                select(IngestRadioTransition).where(
                    IngestRadioTransition.id == self.id,
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.lease_owner == self.lease_owner,
                )
            )
        if (
            row is not None
            and row.restore_evidence_source == "unit"
            and row.unit_sleep_reported_at is not None
            and 0
            <= (_now() - row.unit_sleep_reported_at).total_seconds()
            <= radios.WATCHDOG_SLEEP_GUARD_S + radios.WATCHDOG_SERVER_STOP_RESERVE_S
        ):
            return RadioWindowEnding("unit_report")
        return error

    async def _signal_watchdog_stop(self, error: object) -> None:
        try:
            error = await self._classify_watchdog_stop(error)
        except Exception:
            # A failed report read cannot turn missing watchdog proof into permission.
            pass
        self._signal_lease_loss(error)
        if isinstance(self._lease_loss_error, RadioWindowEnding):
            log.info(
                "native sleep deadline is ending the backup window",
                recovery_state=self._lease_loss_error.recovery_state,
            )
        else:
            log.error("radio watchdog health proof failed", error=_error_text(error))

    def start_heartbeat(self) -> None:
        if self._heartbeat_task is None:
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(), name=f"ingest-radio-lease-{self.transition_id}"
            )
        if self.stop_on_ignition and self._ignition_task is None:
            self._ignition_task = asyncio.create_task(
                self._ignition_loop(), name=f"ingest-radio-ignition-{self.transition_id}"
            )

    async def _ignition_loop(self) -> None:
        """Give the radios back the moment the driver returns.

        The ignition gate only admits a backup while the car is off, but nothing else
        noticed the driver coming back: the copy kept Bluetooth and the hotspot off until
        the backlog or the radio lease ran out, so CarPlay and the OBD logger started the
        drive without them (3 Nov: the logger missed the first 10.5 minutes). The stop
        reuses the orderly window-ending path, so restoration and the logger's release run
        as they do at every other end of a backup. An unreadable ACC line is not "on".
        """
        while not self._closed and not self.lease_lost:
            await asyncio.sleep(IGNITION_POLL_S)
            if self._closed or self.lease_lost:
                return
            state = await adb.ignition_state(self.address, timeout=IGNITION_PROBE_TIMEOUT_S)
            if state == "on" and not self._closed:
                log.info("the ignition came on during a backup; handing the radios back")
                self._signal_lease_loss(RadioIgnitionOn())
                return

    async def _heartbeat_loop(self) -> None:
        loop = asyncio.get_running_loop()
        self._heartbeat_due = loop.time() + HEARTBEAT_INTERVAL_S
        while not self._closed:
            await asyncio.sleep(max(0.0, self._heartbeat_due - loop.time()))
            try:
                await self.checkpoint()
                # Let the watchdog and logger checks use the interval. A slow check
                # should not incur a further ten seconds' delay or overlap the next.
                self._heartbeat_due = loop.time() + HEARTBEAT_INTERVAL_S
            except Exception as exc:
                # Signal the transfer's thread-safe cancellation event immediately. The
                # process fence remains held, so a slow commit/ADB call may finish without
                # an expired-row adopter issuing overlapping side effects.
                self._signal_lease_loss(exc)
                log.error("could not renew the durable ingest lease", error=_error_text(exc))
                return
            try:
                watchdog_healthy = await self.controller.watchdog_healthy()
                if not watchdog_healthy:
                    raise RadioTransitionError("detached on-unit radio recovery watchdog was lost")
            except Exception as exc:
                # A transfer without its independently running restore path is no longer
                # safe, even if the bulk socket is still moving bytes. Reuse the durable
                # lease-loss path so the pull is cancelled and normal restoration starts
                # while the watchdog's last proven monotonic lease still has headroom.
                await self._signal_watchdog_stop(exc)
                return
            try:
                if self._radios_quiet and not await self.controller.quiet_state_verified():
                    # Restoration can start while this read waits for the controller's
                    # lock. Its deliberate return to baseline is not a new failure.
                    if self._radios_quiet:
                        raise RadioTransitionError("radio shutdown could no longer be verified")
            except Exception as exc:
                if self._radios_quiet:
                    await self._signal_watchdog_stop(exc)
                    return
            try:
                await self._renew_logger_quiesce()
            except adb.AdbError as exc:
                # Bulk TCP can remain healthy through one slow ADB control round-trip.
                # Keep retrying only while the last proven Android deadline still leaves
                # enough time for the full radio-watchdog recovery window plus another
                # bounded renewal attempt. Semantic/protocol failures remain fatal below.
                loop = asyncio.get_running_loop()
                remaining = (self._logger_valid_until or 0.0) - loop.time()
                required = (
                    self.watchdog_deadline_s
                    + LOGGER_RADIO_RECOVERY_MARGIN_S
                    + obd_control.RENEWAL_WRITE_MARGIN_S
                )
                if remaining > required:
                    log.warning(
                        "OBD quiesce lease renewal was temporarily unavailable; retrying",
                        error=_error_text(exc),
                        remaining_seconds=round(remaining),
                    )
                    continue
                self._signal_lease_loss(exc)
                log.error(
                    "OBD quiesce lease could not be renewed before its safety margin",
                    error=_error_text(exc),
                )
                return
            except Exception as exc:
                self._signal_lease_loss(exc)
                log.error("OBD quiesce lease renewal failed", error=_error_text(exc))
                return

    def _logger_hold_s(self) -> float:
        return self.watchdog_deadline_s + max(
            obd_control.DEFAULT_TIMEOUT_S, LOGGER_QUIESCE_HEADROOM_S
        )

    async def _renew_logger_quiesce(
        self,
        request_id: str | None = None,
        *,
        force: bool = False,
    ) -> obd_control.LoggerAck | None:
        """Keep the finite Android hold ahead of the independent radio watchdog."""

        request_id = request_id or self._logger_request_id
        if request_id is None or self._logger_resumed:
            return None
        loop = asyncio.get_running_loop()
        if (
            not force
            and self._logger_renew_after is not None
            and loop.time() < self._logger_renew_after
        ):
            return None
        async with self._logger_control_lock:
            # Successful resume clears the local id while holding this same lock. Recheck
            # so a heartbeat queued behind restoration cannot recreate the request.
            if self._logger_resumed:
                return None
            renewal_started = loop.time()
            ack = await obd_control.renew_quiesce(
                self.address,
                self.logger_status_path or "",
                request_id,
                hold_s=self._logger_hold_s(),
                minimum_remaining_s=(self.watchdog_deadline_s + LOGGER_RADIO_RECOVERY_MARGIN_S),
            )
            self._logger_request_id = request_id
            self._logger_renew_after = loop.time() + LOGGER_QUIESCE_RENEW_INTERVAL_S
            # Conservative: the device creates its new deadline after this timestamp.
            self._logger_valid_until = renewal_started + self._logger_hold_s()
            return ack

    async def checkpoint(
        self,
        phase: TransitionPhase | str | None = None,
        **values: Any,
    ) -> None:
        if phase is not None:
            values["phase"] = str(phase)
        loop = asyncio.get_running_loop()
        explicit_expiry = values.get("lease_expires_at")
        cleanup = self._restoring_task is asyncio.current_task() or (
            isinstance(explicit_expiry, datetime) and explicit_expiry <= _now()
        )
        started = loop.time()
        prior_expiry = self._lease_valid_until or 0.0
        prior_commit = self._last_lease_commit
        heartbeat = self._heartbeat_task is asyncio.current_task()
        lateness = max(0.0, started - (self._heartbeat_due or started)) if heartbeat else 0.0
        retry_until = started + CHECKPOINT_MAX_RETRY_S
        if not cleanup:
            retry_until = min(retry_until, prior_expiry - CHECKPOINT_RECOVERY_HEADROOM_S)
        last_error: Exception | None = None
        attempts = 0
        timing = _CheckpointTiming()
        outcome = "cancelled"
        metrics = get_metrics()
        try:
            while True:
                remaining = retry_until - loop.time()
                if remaining <= 0:
                    outcome = "lock_timeout" if last_error else "insufficient_headroom"
                    error = last_error or RadioTransitionError(
                        "the proven ingest radio lease has insufficient renewal headroom"
                    )
                    if not cleanup:
                        self._signal_lease_loss(error)
                    if last_error:
                        metrics.record_lock_failure()
                    raise error
                if attempts:
                    metrics.record_lock_retry("radio_checkpoint")
                attempts += 1
                try:
                    await self._checkpoint_once(
                        values, retry_until=retry_until, allow_expired=cleanup, timing=timing
                    )
                    outcome = "recovered" if last_error else "committed"
                    return
                except Exception as exc:
                    if not is_locked_error(exc):
                        if isinstance(exc, TimeoutError):
                            outcome = "deadline"
                            if not cleanup:
                                self._signal_lease_loss(exc)
                        elif isinstance(exc, RadioTransitionError):
                            outcome = "ownership_lost"
                        else:
                            outcome = "error"
                        raise
                    last_error = exc
                    await asyncio.sleep(
                        min(CHECKPOINT_LOCK_RETRY_S, max(0, retry_until - loop.time()))
                    )
        finally:
            finished = loop.time()
            elapsed = finished - started
            metrics.record_duration("radio_checkpoint", elapsed)
            if outcome != "committed" or elapsed >= 1.0 or lateness >= 1.0:
                log.warning(
                    "ingest radio checkpoint timing",
                    operation="heartbeat" if heartbeat else "cleanup" if cleanup else "checkpoint",
                    phase=phase.value if isinstance(phase, TransitionPhase) else None,
                    outcome=outcome,
                    attempts=attempts,
                    stage=timing.stage,
                    stage_ms={k: round(v * 1000, 1) for k, v in timing.elapsed.items()},
                    sqlite_code=getattr(
                        getattr(last_error, "orig", last_error), "sqlite_errorcode", None
                    ),
                    elapsed_ms=round(elapsed * 1000, 1),
                    late_ms=round(lateness * 1000, 1),
                    since_commit_ms=round((started - prior_commit) * 1000, 1)
                    if prior_commit is not None
                    else None,
                    prior_lease_left_ms=round((prior_expiry - finished) * 1000, 1),
                    retry_budget_ms=round(max(0.0, retry_until - started) * 1000, 1),
                )

    async def _checkpoint_once(
        self,
        values: dict[str, Any],
        *,
        retry_until: float,
        allow_expired: bool,
        timing: _CheckpointTiming,
    ) -> None:
        engine = get_engine()
        loop = asyncio.get_running_loop()
        async with contextlib.AsyncExitStack() as stack:
            # Pool checkout can itself wait 30s. Cap it before any SQL is issued.
            with timing.measure("pool"):
                async with asyncio.timeout_at(retry_until):
                    connection = await stack.enter_async_context(engine.connect())
            sqlite = connection.dialect.name == "sqlite"
            previous_timeout = None
            try:
                if sqlite:
                    previous_timeout = int(await connection.scalar(text("PRAGMA busy_timeout")))
                    busy_timeout_ms = max(
                        1, min(CHECKPOINT_BUSY_TIMEOUT_MS, int((retry_until - loop.time()) * 1000))
                    )
                    await connection.exec_driver_sql(f"PRAGMA busy_timeout={busy_timeout_ms}")
                    # This scope contains only one UPDATE, never device/filesystem IO.
                    # Take the writer first so successful renewal timestamps cannot be
                    # aged by the lock wait before they are even committed.
                    with timing.measure("writer"):
                        await connection.exec_driver_sql("BEGIN IMMEDIATE")
                if loop.time() >= retry_until:
                    raise TimeoutError("the proven radio lease checkpoint budget was exhausted")
                lease_started = asyncio.get_running_loop().time()
                now = _now()
                fresh_values = dict(values, updated_at=now, heartbeat_at=now)
                fresh_values.setdefault("lease_expires_at", now + timedelta(seconds=LEASE_TTL_S))
                statement = update(IngestRadioTransition).where(
                    IngestRadioTransition.id == self.id,
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.lease_owner == self.lease_owner,
                )
                if not allow_expired:
                    statement = statement.where(IngestRadioTransition.lease_expires_at > now)
                with timing.measure("update"):
                    async with asyncio.timeout_at(retry_until):
                        result = await connection.execute(statement.values(**fresh_values))
                if result.rowcount != 1:
                    error = RadioTransitionError(
                        "the ingest radio lease is no longer owned or expired"
                    )
                    self._signal_lease_loss(error)
                    raise error
                with timing.measure("commit"):
                    async with asyncio.timeout_at(retry_until):
                        await connection.commit()
                self._last_lease_commit = loop.time()
                confirmed_until = lease_started + max(
                    0.0, (fresh_values["lease_expires_at"] - now).total_seconds()
                )
                self._lease_valid_until = (
                    confirmed_until
                    if "lease_expires_at" in values
                    else max(self._lease_valid_until or 0.0, confirmed_until)
                )
            except BaseException:
                await connection.rollback()
                raise
            finally:
                # busy_timeout belongs to the pooled connection, not the transaction.
                # Restore it before returning this connection to unrelated DB callers.
                if previous_timeout is not None and not connection.invalidated:
                    await connection.exec_driver_sql(f"PRAGMA busy_timeout={previous_timeout}")

    async def _row(self) -> IngestRadioTransition:
        async with session_scope() as session:
            row = await session.get(IngestRadioTransition, self.id)
            if row is None or not row.active or row.lease_owner != self.lease_owner:
                raise RadioTransitionError("the ingest radio transition is no longer active")
            return row

    async def prepare_logger(
        self, *, timeout_s: float = obd_control.DEFAULT_TIMEOUT_S
    ) -> obd_control.LoggerAck:
        if not radios.new_quieting_allowed():
            raise RadioTransitionError("sleep deadline does not leave time for radio quieting")
        if not self.logger_status_path:
            raise RadioTransitionError("logger status path is unavailable")
        request_id = str(uuid.uuid4())
        await self.checkpoint(
            TransitionPhase.FINALISING_OBD,
            logger_request_id=request_id,
            logger_quiesce_requested_at=_now(),
        )
        if not radios.new_quieting_allowed():
            raise RadioTransitionError("sleep deadline does not leave time for radio quieting")
        request_started = asyncio.get_running_loop().time()
        try:
            ack = await obd_control.request_quiesce(
                self.address,
                self.logger_status_path,
                timeout_s=timeout_s,
                hold_s=self.watchdog_deadline_s + max(timeout_s, LOGGER_QUIESCE_HEADROOM_S),
                request_id=request_id,
            )
        except Exception as exc:
            await self.checkpoint(last_error=_error_text(exc))
            raise RadioTransitionError(_error_text(exc)) from exc
        await self.checkpoint(logger_quiesce_acked_at=_now())
        self._logger_resumed = False
        self._logger_request_id = request_id
        self._logger_renew_after = (
            asyncio.get_running_loop().time() + LOGGER_QUIESCE_RENEW_INTERVAL_S
        )
        # Conservative: the device writes the request after this timestamp.
        self._logger_valid_until = request_started + self._logger_hold_s()
        return ack

    async def mark_obd_transfer_complete(self) -> None:
        await self.checkpoint(
            TransitionPhase.TRANSFERRING_OBD,
            obd_transfer_complete=True,
        )

    async def capture_and_quiet(self) -> None:
        # This method is deliberately self-defending rather than relying on the puller's
        # call order.  A future caller must not be able to take BLE away from the logger
        # until its immutable export has been transferred, verified and checkpointed.
        if not await radios.refresh_quieting_admission(self.address):
            raise RadioTransitionError(
                get_status().radio_quieting_hold_reason
                or "sleep deadline does not leave time for radio quieting"
            )
        row = await self._row()
        if not row.obd_transfer_complete:
            raise RadioTransitionError(
                "OBD transfer durability was not checkpointed; radios were left on"
            )
        await self.checkpoint(TransitionPhase.CAPTURING_RADIO_STATE)
        snapshot = await self.controller.capture()
        restore_ref = None
        if snapshot.hotspot_config is not None:
            restore_ref = await self.controller.persist_hotspot_capsule(
                self.transition_id, snapshot.hotspot_config
            )
            if restore_ref is None:
                raise RadioTransitionError(
                    "hotspot recovery state could not be protected; radios were left on"
                )
            self._hotspot_config = snapshot.hotspot_config
            self._hotspot_restore_mode = radios.HOTSPOT_RESTORE_EXACT
        elif (
            snapshot.hotspot == "on"
            and snapshot.bluetooth == "on"
            and self.allow_zlink_rearm
            and await radios.supports_zlink_bluetooth_rearm(self.address)
        ):
            restore_ref = await self.controller.persist_bluetooth_rearm_capsule(self.transition_id)
            if restore_ref is None:
                raise RadioTransitionError(
                    "Zlink hotspot recovery state could not be protected; radios were left on"
                )
            self._hotspot_restore_mode = radios.HOTSPOT_RESTORE_BLUETOOTH_REARM
        try:
            await self.checkpoint(
                bluetooth_before=snapshot.bluetooth,
                hotspot_before=snapshot.hotspot,
                hotspot_interface=snapshot.hotspot_interface,
                transport_interface=snapshot.transport_interface,
                hotspot_restore_ref=restore_ref,
            )
        except BaseException:
            # No radio has been touched yet. If the durable reference cannot be committed,
            # deterministically erase the credential capsule instead of orphaning it.
            if restore_ref is not None:
                try:
                    removed = await asyncio.shield(
                        self.controller.remove_hotspot_capsule(restore_ref)
                    )
                except BaseException:
                    removed = False
                if not removed:
                    self._untracked_capsule_ref = restore_ref
            self._hotspot_config = None
            raise
        if snapshot.bluetooth == "unknown" or snapshot.hotspot == "unknown":
            raise RadioTransitionError("radio baseline could not be read; radios were left on")
        if snapshot.hotspot == "on" and snapshot.hotspot_config is None:
            if restore_ref is None:
                raise RadioTransitionError(
                    "hotspot configuration could not be recovered and Zlink re-arm was not "
                    "available; radios were left on"
                )

        async def final_radio_guard() -> None:
            """Re-prove logger and boot safety after the watchdog is actually armed."""

            # The immutable OBD export being safe on the server is necessary but not
            # enough: the Android logger's bounded pause must remain live until the
            # independent watchdog restores Bluetooth. This callback runs inside the
            # controller's radio lock, after its remote watchdog handshake and immediately
            # before the first radio side effect. In particular, every SQLite checkpoint
            # below has already completed and cannot consume this recovery margin.
            if row.logger_request_id:
                if not self.logger_status_path:
                    raise RadioTransitionError(
                        "OBD quiesce lease could not be revalidated; radios were left on"
                    )
                try:
                    await self._renew_logger_quiesce(
                        row.logger_request_id,
                        force=True,
                    )
                except Exception as exc:
                    raise RadioTransitionError(
                        "OBD quiesce lease no longer covers radio recovery; radios were left on"
                    ) from exc

            current_boot_id = await radios.read_device_boot_id(self.address)
            if current_boot_id is None or current_boot_id != row.device_boot_id:
                raise RadioTransitionError(
                    "head unit restarted during OBD preparation; radios were left on"
                )

        await self.checkpoint(TransitionPhase.DISABLING_RADIOS)
        if snapshot.bluetooth == "on":
            await self.checkpoint(bluetooth_disable_attempted=True)
            if not await self.controller.disable_bluetooth(before_change=final_radio_guard):
                raise RadioTransitionError(
                    get_status().radio_quieting_hold_reason
                    or "Bluetooth disable could not be verified"
                )
            await self.checkpoint(bluetooth_disable_verified=True)
        else:
            await self.checkpoint(bluetooth_disable_verified=True)

        if snapshot.hotspot == "on":
            await self.checkpoint(hotspot_disable_attempted=True)
            hotspot_guard = final_radio_guard if snapshot.bluetooth != "on" else None
            if not await self.controller.disable_hotspot(before_change=hotspot_guard):
                raise RadioTransitionError(
                    get_status().radio_quieting_hold_reason
                    or "hotspot disable could not be verified"
                )
            await self.checkpoint(hotspot_disable_verified=True)
        else:
            # OFF is already quiet; TRANSPORT is intentionally retained because taking
            # it down would destroy the ADB/TCP data path.
            await self.checkpoint(hotspot_disable_verified=True)
        if not await self.controller.quiet_state_verified():
            raise RadioTransitionError("radio shutdown could not be positively verified")
        await self.checkpoint(TransitionPhase.INGESTING)
        self._radios_quiet = True

    async def verify_footage_quiet(self) -> None:
        """Require live quiet-state proof before each footage chunk or retry."""
        self.raise_if_lease_lost()
        if self._closed or self._restoring_task is not None or not self._radios_quiet:
            raise RadioTransitionError("radio shutdown has not been verified for footage transfer")
        try:
            quiet = await self.controller.quiet_state_verified()
        except radios.WatchdogWindowEnding as exc:
            await self._signal_watchdog_stop(exc)
            self.raise_if_lease_lost()
            raise AssertionError("window ending must stop the transfer") from exc
        if not quiet:
            await self._signal_watchdog_stop("radio shutdown could no longer be verified")
        self.raise_if_lease_lost()

    async def restore(self, *, error: object | None = None) -> bool:
        """Restore with process-local ownership released even if the caller cancels."""
        async with self._restore_lock:
            if self._restore_result is not None:
                return self._restore_result
            if self._closed:
                # A closed transition no longer owns the process-lifetime fence.  It may
                # never issue another controller side effect, even if an earlier restore
                # failed before assigning its cached result.
                self._restore_result = False
                return False
            self._radios_quiet = False
            self._restoring_task = asyncio.current_task()
            try:
                effective_error = error or self._lease_loss_error
                if isinstance(effective_error, (RadioWindowEnding, radios.WatchdogWindowEnding)):
                    # The copying window ended normally. Restoration still has to pass
                    # every baseline/logger check; any failure there remains recovery.
                    effective_error = (
                        self._lease_loss_error
                        if self._lease_loss_error is not None
                        and not isinstance(self._lease_loss_error, RadioWindowEnding)
                        else None
                    )
                result = await self._restore(error=effective_error)
                self._restore_result = result
                return result
            except BaseException as exc:
                # Make exceptional close terminal *before* releasing the OS fence.  The
                # puller's nested cleanup paths can otherwise call restore a second time
                # on this same object while an expired-row adopter owns the device.
                self._restore_result = False
                try:
                    await self._persist_restore_failure(exc)
                except BaseException as persist_exc:
                    # The active row and its finite lease still remain durable recovery
                    # authority if this last checkpoint is itself what failed.
                    log.error(
                        "could not persist exceptional radio restore recovery state",
                        transition_id=self.transition_id,
                        error=_error_text(persist_exc),
                    )
                raise
            finally:
                self._restoring_task = None
                await self.close()

    async def _unit_already_verified(self, radio: str) -> bool:
        """Whether the unit's own watchdog already proved this radio came back.

        Consulted only when this side's readback failed, and it usually failed for the
        reason the watchdog exists: the unit has gone. Without this the server would write
        its own blindness over the unit's direct observation and re-raise a recovery that
        has already happened -- the exact false alarm the report was added to end.
        """
        async with session_scope() as session:
            row = await session.scalar(
                select(IngestRadioTransition).where(IngestRadioTransition.id == self.id)
            )
        if row is None or row.restore_evidence_source != "unit":
            return False
        return bool(getattr(row, f"{radio}_restore_verified", False))

    async def _persist_restore_failure(self, error: object) -> None:
        """Expire an exceptional restore directly, before its process fence is released."""
        now = _now()
        async with session_scope() as session:
            result = await session.execute(
                update(IngestRadioTransition)
                .where(
                    IngestRadioTransition.id == self.id,
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.lease_owner == self.lease_owner,
                )
                .values(
                    phase=TransitionPhase.RECOVERY_REQUIRED.value,
                    recovery_required=True,
                    lease_expires_at=now,
                    updated_at=now,
                    heartbeat_at=now,
                    last_error=_error_text(error),
                )
            )
            if result.rowcount != 1:
                self._signal_lease_loss("exceptional restore lost durable ownership")

    def _can_wait_for_hotspot(
        self, seconds: float, *, restore_deadline: float, logger_pending: bool
    ) -> bool:
        """Optional observation can spend only verified time left after recovery reserves."""
        now = asyncio.get_running_loop().time()
        finish_by = now + seconds + RESTORE_FINISH_RESERVE_S
        status = get_status()
        if (
            self.lease_lost
            or self._closed
            or not self.process_fence.held
            or status.cancel_event.is_set()
            or finish_by >= restore_deadline
            or now + seconds + CHECKPOINT_RECOVERY_HEADROOM_S >= (self._lease_valid_until or 0.0)
            or (logger_pending and finish_by >= (self._logger_valid_until or 0.0))
        ):
            return False
        remaining = status.radio_recovery_remaining_s()
        return remaining is not None and remaining > (
            seconds + radios.WATCHDOG_SLEEP_GUARD_S + radios.WATCHDOG_SERVER_STOP_RESERVE_S
        )

    async def _restore(self, *, error: object | None = None) -> bool:
        """Restore exact baseline, then resume the logger and close the transition."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        timings: dict[str, float] = {}

        def observed(stage: str) -> None:
            timings[stage] = round((loop.time() - started) * 1000, 1)

        try:
            row = await self._row()
        except RadioTransitionError:
            return False

        errors: list[str] = []
        if error is not None:
            errors.append(_error_text(error))
        await self.checkpoint(TransitionPhase.RESTORING_RADIOS)

        radio_ok = True
        # Attempt restoration whenever a disable was *attempted*, not only when it was
        # verified: an ADB reply can be lost after the device applied the side effect.
        if row.bluetooth_disable_attempted:
            await self.checkpoint(bluetooth_restore_attempted=True)
            bluetooth_ok = await self.controller.restore_bluetooth(row.bluetooth_before)
            if not bluetooth_ok:
                bluetooth_ok = await self._unit_already_verified("bluetooth")
            if bluetooth_ok:
                observed("bluetooth")
            await self.checkpoint(bluetooth_restore_verified=bluetooth_ok)
            if not bluetooth_ok:
                errors.append("Bluetooth baseline restoration could not be verified")
                radio_ok = False

        # This is required even when the AP itself was never disabled.  Restoring an
        # originally-on Bluetooth stack can vendor-rearm an originally-off hotspot.
        if row.bluetooth_disable_attempted or row.hotspot_disable_attempted:
            await self.checkpoint(hotspot_restore_attempted=True)
            hotspot_config = self._hotspot_config
            hotspot_restore_mode = self._hotspot_restore_mode
            if row.hotspot_restore_ref and hotspot_restore_mode is None:
                plan = await self.controller.read_hotspot_recovery_plan(row.hotspot_restore_ref)
                if plan is not None:
                    hotspot_restore_mode = plan.mode
                    hotspot_config = plan.config

            def can_wait(seconds: float) -> bool:
                return (
                    radio_ok
                    and error is None
                    and self._can_wait_for_hotspot(
                        seconds,
                        restore_deadline=started + RADIO_RESTORE_TIMEOUT_S,
                        logger_pending=bool(row.logger_request_id),
                    )
                )

            hotspot_ok = await self.controller.restore_hotspot(
                row.hotspot_before,
                hotspot_config,
                hotspot_restore_mode,
                expected_interface=row.hotspot_interface,
                can_wait=can_wait,
            )
            if not hotspot_ok:
                hotspot_ok = await self._unit_already_verified("hotspot")
            if hotspot_ok:
                observed("hotspot")
            await self.checkpoint(hotspot_restore_verified=hotspot_ok)
            if not hotspot_ok:
                errors.append("hotspot baseline restoration could not be verified")
                radio_ok = False

        if radio_ok and (row.bluetooth_disable_attempted or row.hotspot_disable_attempted):
            watchdog_ok = await self.controller.stand_down_watchdog()
            if watchdog_ok:
                observed("watchdog_disarmed")
            if not watchdog_ok:
                errors.append("radio watchdog could not be safely disarmed")
                radio_ok = False

        resume_ok = True
        if row.logger_request_id:
            if radio_ok:
                await self.checkpoint(
                    TransitionPhase.RESUMING_OBD,
                    logger_resume_attempted=True,
                )
                async with self._logger_control_lock:
                    resume_ok = bool(self.logger_status_path) and await obd_control.resume_logger(
                        self.address, self.logger_status_path or ""
                    )
                    if resume_ok:
                        observed("logger_resumed")
                        self._logger_resumed = True
                        self._logger_request_id = None
                        self._logger_renew_after = None
                        self._logger_valid_until = None
                await self.checkpoint(logger_resume_verified=resume_ok)
                if not resume_ok:
                    errors.append("OBD logger resume could not be verified")
            else:
                resume_ok = False
                errors.append("OBD logger remains quiesced until radios are restored")

        log.info(
            "ingest radio recovery verification",
            confirmed_at_ms=timings,
            elapsed_ms=round((loop.time() - started) * 1000, 1),
            radios_verified=radio_ok,
            logger_verified=resume_ok if row.logger_request_id else None,
        )
        if radio_ok and resume_ok:
            if row.hotspot_restore_ref is None and self._untracked_capsule_ref is not None:
                await self.checkpoint(hotspot_restore_ref=self._untracked_capsule_ref)
                row.hotspot_restore_ref = self._untracked_capsule_ref
            # Stop renewal before intentionally deactivating the row. Otherwise a
            # heartbeat racing the final UPDATE can observe active=False and report
            # a spurious lease loss during a successful close.
            await self._stop_heartbeat()
            clean = await self._finish_transition(error=error, errors=errors)
            # The active row is the recovery authority. Deactivate it only after the
            # logger resume is durable, then erase the capsule. A crash on either side
            # is recoverable: before deactivation startup repeats restore; afterwards
            # it finds the retained reference and performs idempotent cleanup only.
            if clean and row.hotspot_restore_ref:
                await self._cleanup_capsule_after_finish(row.hotspot_restore_ref)
        else:
            await self.checkpoint(
                TransitionPhase.RECOVERY_REQUIRED,
                recovery_required=True,
                lease_expires_at=_now(),
                last_error="; ".join(errors)[:2000],
            )
            clean = False
        return clean

    async def _cleanup_capsule_after_finish(self, path: str) -> None:
        try:
            removed = await self.controller.remove_hotspot_capsule(path)
        except Exception as exc:
            log.warning(
                "protected hotspot recovery capsule cleanup remains pending",
                transition_id=self.transition_id,
                error=_error_text(exc),
            )
            return
        if not removed:
            log.warning(
                "protected hotspot recovery capsule cleanup remains pending",
                transition_id=self.transition_id,
            )
            return
        try:
            async with session_scope() as session:
                await session.execute(
                    update(IngestRadioTransition)
                    .where(
                        IngestRadioTransition.id == self.id,
                        IngestRadioTransition.active.is_(False),
                        IngestRadioTransition.hotspot_restore_ref == path,
                    )
                    .values(hotspot_restore_ref=None, updated_at=_now())
                )
        except Exception as exc:
            # Removal is idempotent. Keeping the reference merely makes the next startup
            # prove absence and clear it again.
            log.warning(
                "could not mark the hotspot recovery capsule cleaned",
                transition_id=self.transition_id,
                error=_error_text(exc),
            )

    async def _finish_transition(
        self,
        *,
        error: object | None = None,
        errors: list[str] | None = None,
    ) -> bool:
        messages = list(errors or [])
        if error is not None and not messages:
            messages.append(_error_text(error))
        now = _now()
        async with session_scope() as session:
            result = await session.execute(
                update(IngestRadioTransition)
                .where(
                    IngestRadioTransition.id == self.id,
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.lease_owner == self.lease_owner,
                )
                .values(
                    active=False,
                    phase=(
                        TransitionPhase.FAILED.value
                        if error is not None
                        else TransitionPhase.COMPLETE.value
                    ),
                    completed_at=now,
                    updated_at=now,
                    heartbeat_at=now,
                    recovery_required=False,
                    last_error="; ".join(messages)[:2000] or None,
                )
            )
            finished = result.rowcount == 1
            if not finished:
                self._signal_lease_loss("transition finalisation lost durable ownership")
            return finished

    async def require_recovery(self, error: object) -> None:
        """Expire this owner after a bounded/cancelled restore so startup can adopt it."""
        with contextlib.suppress(Exception):
            await self.checkpoint(
                TransitionPhase.RECOVERY_REQUIRED,
                recovery_required=True,
                lease_expires_at=_now(),
                last_error=_error_text(error),
            )
        await self.close()

    async def _stop_heartbeat(self) -> None:
        tasks = (self._heartbeat_task, self._ignition_task)
        self._heartbeat_task = self._ignition_task = None
        for task in tasks:
            if task is not None and task is not asyncio.current_task():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._stop_heartbeat()
        try:
            await self.controller.release()
        finally:
            self.process_fence.release()


def _watchdog_report(transition_id: str, token: str) -> radios.WatchdogReport | None:
    """Describe where the unit's own watchdog should report, or ``None`` if it cannot.

    Every reason this returns ``None`` is a deployment where the report could not arrive
    anyway -- no learned address, or an HTTPS front door the watchdog cannot speak to. The
    transition is still perfectly safe in that case: it simply falls back to what it did
    before, which is the server's own restore plus repair on next arrival.
    """
    endpoint = origin.callback_endpoint()
    if endpoint is None:
        return None
    host, port = endpoint
    status = get_status()
    try:
        return radios.WatchdogReport(
            host=host,
            port=port,
            token=token,
            transition_id=transition_id,
            # The fixed device-time ceiling survives later property changes. The legacy
            # age remains for recovery contexts without current observed evidence.
            acc_off_elapsed_s=status.sleep_countdown_elapsed_s(),
            sleep_deadline_uptime_s=status.sleep_deadline_uptime_s(),
        )
    except ValueError:
        # A learned origin that cannot be expressed safely in a shell script is not worth
        # failing a backup over.
        log.warning("could not describe a watchdog report endpoint for this transition")
        return None


async def begin(
    *,
    trigger: str,
    address: str,
    logger_status: dict[str, Any] | None,
    logger_status_path: str | None,
    watchdog_deadline_s: int,
    allow_zlink_rearm: bool = False,
    lease_loss_callback: Callable[[], object] | None = None,
    stop_on_ignition: bool = False,
) -> RadioTransition:
    """Atomically claim the only active transition across all server processes."""
    if not radios.new_quieting_allowed():
        raise RadioTransitionError("sleep deadline does not leave time for radio quieting")
    watchdog_deadline_s = max(60, min(int(watchdog_deadline_s), MAX_WATCHDOG_DEADLINE_S))
    process_fence = try_acquire(_process_fence_path())
    if process_fence is None:
        raise TransitionBusy("another ingest process is still executing radio side effects")
    transition_id = str(uuid.uuid4())
    owner = str(uuid.uuid4())
    now = _now()
    capabilities = (
        list(logger_status.get("capabilities", []))
        if isinstance(logger_status, dict) and isinstance(logger_status.get("capabilities"), list)
        else []
    )
    report_token = radios.new_report_token()
    controller = radios.RadioController(
        address,
        watchdog_deadline_s=watchdog_deadline_s,
        report=_watchdog_report(transition_id, report_token),
    )
    controller.claim()
    try:
        device_boot_id = await radios.read_device_boot_id(address)
        if device_boot_id is None:
            raise RadioTransitionError(
                "device boot identity could not be verified; radios were left on"
            )
        lease_started = asyncio.get_running_loop().time()
        row = IngestRadioTransition(
            transition_id=transition_id,
            trigger=trigger[:32],
            phase=TransitionPhase.PREPARING.value,
            active=True,
            created_at=now,
            updated_at=now,
            heartbeat_at=now,
            lease_owner=owner,
            lease_expires_at=_lease_deadline(),
            device_address=address[:255],
            device_boot_id=device_boot_id,
            transport_host=address.partition(":")[0][:255],
            capabilities_json=capabilities,
            logger_status_path=logger_status_path,
            logger_quiesce_capable=obd_control.supports_quiesce(logger_status),
            unit_report_token=report_token if controller.report is not None else None,
        )
        async with session_scope() as session:
            session.add(row)
            await session.flush()
            row_id = row.id
    except IntegrityError as exc:
        await controller.release()
        process_fence.release()
        raise TransitionBusy("another ingest process owns the device radios") from exc
    except BaseException:
        await controller.release()
        process_fence.release()
        raise

    transition = RadioTransition(
        id=row_id,
        transition_id=transition_id,
        lease_owner=owner,
        address=address,
        logger_status_path=logger_status_path,
        controller=controller,
        watchdog_deadline_s=watchdog_deadline_s,
        process_fence=process_fence,
        allow_zlink_rearm=allow_zlink_rearm,
        lease_loss_callback=lease_loss_callback,
        stop_on_ignition=stop_on_ignition,
        _lease_valid_until=lease_started + LEASE_TTL_S,
        _last_lease_commit=asyncio.get_running_loop().time(),
    )
    transition.start_heartbeat()
    return transition


async def _active_row() -> IngestRadioTransition | None:
    async with session_scope() as session:
        return await session.scalar(
            select(IngestRadioTransition)
            .where(
                or_(
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.recovery_required.is_(True),
                )
            )
            .order_by(IngestRadioTransition.created_at.asc())
            .limit(1)
        )


async def pending_recovery_address() -> str | None:
    """Return the durable transition endpoint without contacting the head unit."""
    row = await _active_row()
    return row.device_address if row is not None else None


#: What the on-unit watchdog is allowed to say about one radio.
#:
#: ``skip`` is not "unknown" -- it is the watchdog stating that this radio was never
#: touched, and therefore has nothing owing. Only ``0`` and ``1`` are claims about a
#: readback, and only those two move the durable flags.
_REPORTED_STATES = frozenset({"1", "0", "skip"})

#: The transition identifier as this module mints it, matched before it reaches a query.
_SAFE_TRANSITION_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")


@dataclass(frozen=True, slots=True)
class UnitRadioReport:
    """One pre-sleep report from the head unit's own detached watchdog."""

    transition_id: str
    token: str
    reason: str
    bluetooth: str
    hotspot: str
    interface: str = ""

    def valid(self) -> bool:
        return (
            bool(_SAFE_TRANSITION_ID.fullmatch(self.transition_id))
            and bool(self.token)
            and self.bluetooth in _REPORTED_STATES
            and self.hotspot in _REPORTED_STATES
        )


async def apply_unit_report(report: UnitRadioReport) -> bool:
    """Accept the unit's own restoration evidence and close the transition on it.

    This is the answer to the failure that made the whole feature necessary: the ordinary
    end of a backup window is the head unit sleeping, and after that instant the server can
    prove nothing about either radio. It was left holding *attempted, not verified*, which
    is indistinguishable from a watchdog that never ran, so the next backup was blocked
    waiting for the car to come back and answer a question nobody had asked it.

    The evidence here is not weaker than the server's -- it is the same two readbacks,
    ``bluetooth_on`` and a serving AP interface, taken on the device by the process that
    did the restoring, seconds after it did it. What it is not is *unauthenticated*: the
    token was minted for this transition, handed to that one watchdog, and is compared in
    constant time. An expired or unknown transition is refused without saying which.

    A live owner is never closed out from underneath. If the server still holds a healthy
    lease then the run is still going and its own restore will finish the row; the report
    is recorded as evidence and nothing else moves.
    """
    if not report.valid():
        return False
    now = _now()
    async with session_scope() as session:
        row = await session.scalar(
            select(IngestRadioTransition).where(
                IngestRadioTransition.transition_id == report.transition_id
            )
        )
        if row is None or not row.unit_report_token:
            return False
        if not secrets.compare_digest(str(row.unit_report_token), report.token):
            log.warning(
                "rejected a radio recovery report with the wrong token",
                transition_id=report.transition_id,
            )
            return False

        values: dict[str, object] = {
            "unit_reported_at": now,
            "restore_evidence_source": "unit",
            "updated_at": now,
        }
        if report.reason == "pre_sleep":
            values["unit_sleep_reported_at"] = now

        outstanding: list[str] = []
        if report.bluetooth in {"0", "1"}:
            values["bluetooth_restore_attempted"] = True
            values["bluetooth_restore_verified"] = report.bluetooth == "1"
            if report.bluetooth == "0":
                outstanding.append("Bluetooth")
        elif row.bluetooth_disable_attempted and not row.bluetooth_restore_verified:
            # A skip describes an untouched radio, not proof that an existing debt
            # was paid. Previously it could close a row whose disable was durable.
            outstanding.append("Bluetooth")
        if report.hotspot in {"0", "1"}:
            hotspot_verified = report.hotspot == "1"
            if (
                hotspot_verified
                and row.hotspot_before == "on"
                and row.hotspot_interface
                and report.interface != row.hotspot_interface
            ):
                hotspot_verified = False
            values["hotspot_restore_attempted"] = True
            values["hotspot_restore_verified"] = hotspot_verified
            if not hotspot_verified:
                outstanding.append("the hotspot")
        elif (
            row.hotspot_before != "transport"
            and (row.bluetooth_disable_attempted or row.hotspot_disable_attempted)
            and not row.hotspot_restore_verified
        ):
            # Even an originally-off hotspot needs verification after Bluetooth's
            # delayed vendor re-arm. The transport AP is intentionally never touched.
            outstanding.append("the hotspot")
        if row.logger_request_id and not row.logger_resume_verified:
            # This report contains radio evidence only; normal recovery must still
            # resume and verify the paused logger before releasing its obligation.
            outstanding.append("the OBD logger")

        owner_live = bool(row.active) and row.lease_expires_at > now
        if not owner_live:
            if outstanding:
                values["phase"] = TransitionPhase.RECOVERY_REQUIRED.value
                values["recovery_required"] = True
                values["last_error"] = (
                    "the head unit's radio report left restoration unverified for "
                    + " and ".join(outstanding)
                )
            else:
                # The token has done its one job. Clearing it makes the report single-use
                # without needing a separate replay table.
                values["phase"] = TransitionPhase.COMPLETE.value
                values["recovery_required"] = False
                values["active"] = False
                values["completed_at"] = now
                values["last_error"] = None
                values["unit_report_token"] = None

        await session.execute(
            update(IngestRadioTransition).where(IngestRadioTransition.id == row.id).values(**values)
        )
    log.info(
        "accepted a radio recovery report from the head unit",
        transition_id=report.transition_id,
        reason=report.reason,
        bluetooth=report.bluetooth,
        hotspot=report.hotspot,
        hotspot_verified=values.get("hotspot_restore_verified", row.hotspot_restore_verified),
        owner_live=owner_live,
    )
    return True


async def _adopt_expired(
    row: IngestRadioTransition,
    *,
    address: str,
    device_boot_id: str | None,
) -> RadioTransition | None:
    process_fence = try_acquire(_process_fence_path())
    if process_fence is None:
        # The lease can expire while its owner is blocked in a DB write, commit thread or
        # device syscall. The OS fence is the authoritative process-liveness signal.
        return None
    owner = str(uuid.uuid4())
    now = _now()
    lease_started = asyncio.get_running_loop().time()
    try:
        async with session_scope() as session:
            result = await session.execute(
                update(IngestRadioTransition)
                .where(
                    IngestRadioTransition.id == row.id,
                    IngestRadioTransition.active.is_(True),
                    IngestRadioTransition.lease_expires_at <= now,
                )
                .values(
                    lease_owner=owner,
                    lease_expires_at=_lease_deadline(),
                    heartbeat_at=now,
                    updated_at=now,
                    device_address=address[:255],
                    device_boot_id=device_boot_id or row.device_boot_id,
                    transport_host=address.partition(":")[0][:255],
                )
            )
            if result.rowcount != 1:
                process_fence.release()
                return None
    except BaseException:
        process_fence.release()
        raise
    controller = radios.RadioController(address, watchdog_deadline_s=120)
    controller.claim()
    transition = RadioTransition(
        id=row.id,
        transition_id=row.transition_id,
        lease_owner=owner,
        address=address,
        logger_status_path=row.logger_status_path or get_config().obd_remote_status_file,
        controller=controller,
        watchdog_deadline_s=120,
        process_fence=process_fence,
        _lease_valid_until=lease_started + LEASE_TTL_S,
        _last_lease_commit=asyncio.get_running_loop().time(),
    )
    transition.start_heartbeat()
    return transition


async def _verified_recovery_identity(
    row: IngestRadioTransition,
    address: str | None,
) -> tuple[str, str | None] | None:
    candidate = address or row.device_address
    boot_id = await radios.read_device_boot_id(candidate)
    if row.device_boot_id is not None:
        if not radios.same_device_identity(row.device_boot_id, boot_id):
            log.warning(
                "refusing radio recovery because the stable device identity changed",
                transition_id=row.transition_id,
            )
            return None
    elif candidate != row.device_address:
        # Legacy/unreadable identities may recover at the exact recorded endpoint only;
        # following them to another DHCP address could operate on a different device.
        return None
    return candidate, boot_id


async def _cleanup_inactive_capsules(address: str | None) -> None:
    """Best-effort cleanup for a crash after durable transition deactivation."""

    if address is None:
        return
    process_fence = try_acquire(_process_fence_path())
    if process_fence is None:
        return
    try:
        async with session_scope() as session:
            rows = list(
                (
                    await session.scalars(
                        select(IngestRadioTransition)
                        .where(
                            IngestRadioTransition.active.is_(False),
                            IngestRadioTransition.hotspot_restore_ref.is_not(None),
                        )
                        .order_by(IngestRadioTransition.completed_at.asc())
                        .limit(25)
                    )
                ).all()
            )
        for row in rows:
            identity = await _verified_recovery_identity(row, address)
            if identity is None or not row.hotspot_restore_ref:
                continue
            recovery_address, _boot_id = identity
            controller = radios.RadioController(recovery_address, watchdog_deadline_s=120)
            if await controller.remove_hotspot_capsule(row.hotspot_restore_ref):
                async with session_scope() as session:
                    await session.execute(
                        update(IngestRadioTransition)
                        .where(
                            IngestRadioTransition.id == row.id,
                            IngestRadioTransition.active.is_(False),
                            IngestRadioTransition.hotspot_restore_ref == row.hotspot_restore_ref,
                        )
                        .values(hotspot_restore_ref=None, updated_at=_now())
                    )
    finally:
        process_fence.release()


async def reconcile_pending(
    *,
    address: str | None = None,
    wait_for_lease: bool = False,
) -> bool:
    """Restore one interrupted transition. Safe before settings/poller enable checks."""
    await _cleanup_inactive_capsules(address)
    row = await _active_row()
    if row is None:
        return True
    identity = await _verified_recovery_identity(row, address)
    if identity is None:
        return False
    recovery_address, device_boot_id = identity

    if row.lease_expires_at > _now() and wait_for_lease:
        remaining = (row.lease_expires_at - _now()).total_seconds()
        await asyncio.sleep(max(0.0, min(LEASE_TTL_S + 1.0, remaining + 0.1)))
        row = await _active_row()
        if row is None:
            return True
        identity = await _verified_recovery_identity(row, address)
        if identity is None:
            return False
        recovery_address, device_boot_id = identity
    transition = await _adopt_expired(
        row,
        address=recovery_address,
        device_boot_id=device_boot_id,
    )
    if transition is None:
        return False

    # A crash between protecting the credentials and checkpointing their opaque path
    # leaves no radio side effect, but it can leave a mode-0600 capsule. Its path is a
    # pure function of the transition UUID, so track it before any recovery finalises.
    if (
        row.hotspot_restore_ref is None
        and row.hotspot_before == "unknown"
        and not row.bluetooth_disable_attempted
        and not row.hotspot_disable_attempted
    ):
        candidate = radios.hotspot_capsule_path(row.transition_id)
        if candidate is not None:
            await transition.checkpoint(hotspot_restore_ref=candidate)

    log.warning(
        "reconciling an interrupted ingest radio transition",
        transition_id=row.transition_id,
        phase=row.phase,
    )
    try:
        return await transition.restore(error="server restarted during radio transition")
    except Exception as exc:
        with contextlib.suppress(Exception):
            await transition.checkpoint(
                TransitionPhase.RECOVERY_REQUIRED,
                recovery_required=True,
                lease_expires_at=_now(),
                last_error=_error_text(exc),
            )
        await transition.close()
        log.warning("radio transition recovery remains pending", error=_error_text(exc))
        return False


async def reconcile_startup() -> bool:
    """Bounded startup reconciliation, intentionally independent of ingest.enabled."""
    # Do not hold the application's health endpoint behind a lease that may belong to a
    # second healthy process. An expired row is restored now; a still-live lease blocks
    # new radio ownership, and the arrival path retries as soon as it expires.
    return await reconcile_pending()


__all__ = [
    "RadioTransition",
    "RadioTransitionError",
    "TransitionBusy",
    "TransitionPhase",
    "begin",
    "pending_recovery_address",
    "reconcile_pending",
    "reconcile_startup",
]
