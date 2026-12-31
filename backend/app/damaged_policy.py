"""Automatic handling for footage the media pipeline positively classifies as damaged.

The default action is deliberately non-destructive: hide the recording from normal
library views while keeping both the source file and everything derived from it.  Deletion
is a separate, explicit setting and still has to pass the same mount/path/writability
guards as retention immediately before the unlink.
"""

from __future__ import annotations

import asyncio
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.paths import PathTraversalError, forget_tree_measurements, recording_target
from app.core.settings_service import get_settings_service
from app.db.models import Recording, RecordingState
from app.media import hevc_store
from app.retention.safety import SafetyReport, evaluate_safety

log = get_logger(__name__)

_POLICY_KEY = "damaged_policy"
_UNUSABLE_WARNING = "no usable frame could be decoded"


@dataclass(slots=True)
class DamagedPolicySummary:
    hidden: int = 0
    deleted: int = 0
    restored: int = 0
    blocked: int = 0


def is_damaged(recording: Recording) -> bool:
    """Whether the source is permanently unusable, not merely imperfect.

    Recoverable container warnings are still shown on a recording, but they are not a
    reason to hide it. In particular, dashcam transport streams commonly end partway
    through a 188-byte packet or report a nonsense nominal FPS while decoding normally.
    """
    probe = recording.probe_json if isinstance(recording.probe_json, dict) else {}
    warnings = [str(item).lower() for item in probe.get("warnings") or []]
    return (
        recording.state is RecordingState.INVALID
        or bool(probe.get("source_unusable"))
        or any(_UNUSABLE_WARNING in warning for warning in warnings)
    )


def _probe(recording: Recording) -> dict:
    return dict(recording.probe_json) if isinstance(recording.probe_json, dict) else {}


def _reason(recording: Recording) -> str:
    probe = _probe(recording)
    warnings = [str(item) for item in probe.get("warnings") or []]
    return recording.error_message or (warnings[0] if warnings else "source classified as damaged")


def _remember_original_state(recording: Recording, probe: dict) -> dict:
    existing = probe.get(_POLICY_KEY)
    if isinstance(existing, dict) and existing.get("previous_state"):
        return dict(existing)
    return {
        "previous_state": recording.state.value,
        "previous_ignored": bool(recording.ignored),
        "reason": _reason(recording),
    }


def _hide(recording: Recording, *, status: str, detail: str | None = None) -> None:
    probe = _probe(recording)
    policy = _remember_original_state(recording, probe)
    policy.update(
        {
            "action": "hide",
            "status": status,
            "detail": detail,
            "applied_at": datetime.now(UTC).isoformat(),
        }
    )
    probe[_POLICY_KEY] = policy
    probe["source_damaged"] = True
    recording.probe_json = probe
    recording.ignored = True


def _restore_policy_hidden(recording: Recording) -> bool:
    probe = _probe(recording)
    policy = probe.get(_POLICY_KEY)
    if not isinstance(policy, dict) or recording.state is RecordingState.DELETED:
        return False

    previous = str(policy.get("previous_state") or RecordingState.INVALID.value)
    try:
        restored = RecordingState(previous)
    except ValueError:
        restored = RecordingState.INVALID if is_damaged(recording) else RecordingState.DISCOVERED

    probe.pop(_POLICY_KEY, None)
    recording.probe_json = probe
    recording.ignored = bool(policy.get("previous_ignored", False))
    # New policy-hidden rows retain their lifecycle state. Restore it as well for rows
    # hidden by an earlier implementation that used the IGNORED enum value.
    if recording.state is RecordingState.IGNORED:
        recording.state = restored
    return True


def forget_damage_verdict(recording: Recording) -> None:
    """Discard evidence tied to the previous bytes, preserving manual visibility choices."""
    policy = _probe(recording).get(_POLICY_KEY)
    if isinstance(policy, dict) and policy.get("action") == "hide":
        recording.ignored = bool(policy.get("previous_ignored", False))
    recording.probe_json = None


async def _unlink_damaged(
    session: AsyncSession, recording: Recording, root: Path, safety: SafetyReport
) -> None:
    from app.scanner.fingerprint import fingerprint_file

    if (
        recording.protected
        or recording.event_type is not None
        or recording.state
        in (RecordingState.SETTLING, RecordingState.QUEUED, RecordingState.PROCESSING)
        or (safety.footage_dir and Path(safety.footage_dir) != root)
    ):
        raise OSError("protected, in use or library changed")
    rel_path = recording.rel_path
    target = await asyncio.to_thread(recording_target, root, rel_path)
    expected = recording.size_bytes, recording.mtime_ns

    def generation() -> tuple[int, int, int]:
        info = target.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (info.st_size, info.st_mtime_ns) != expected
        ):
            raise OSError("damage verdict no longer matches the file")
        return info.st_dev, info.st_ino, info.st_ctime_ns

    before = await asyncio.to_thread(generation)
    if recording.size_bytes:
        if not recording.fingerprint or expected != (
            recording.fingerprint_size_bytes,
            recording.fingerprint_mtime_ns,
        ):
            raise OSError("damage verdict has no settled fingerprint")
        sample = int(get_settings_service().get_nowait("scanner.fingerprint_bytes"))
        if await fingerprint_file(target, sample) != recording.fingerprint:
            raise OSError("recording changed after the damage verdict")
    elif recording.state != RecordingState.INVALID or recording.fingerprint:
        raise OSError("missing stable empty-file verdict")

    def remove() -> None:
        if (
            recording_target(root, rel_path) != target
            or hevc_store.locked(target)
            or hevc_store.archiving(target)
            or hevc_store.archive_identity(target) is not None
            or generation() != before
        ):
            raise OSError("recording changed, locked or archiving")
        target.unlink()

    with hevc_store.publication_lock(target):
        current = await session.scalar(
            select(Recording.id).where(
                Recording.id == recording.id,
                Recording.rel_path == recording.rel_path,
                Recording.protected.is_(False),
                Recording.event_type.is_(None),
                Recording.file_missing.is_(False),
                Recording.state == recording.state,
                Recording.fingerprint == recording.fingerprint,
                Recording.size_bytes == recording.size_bytes,
                Recording.mtime_ns == recording.mtime_ns,
            )
        )
        if current is None:
            raise OSError("recording changed during damage review")
        if verify_attempt := session.info.get("before_damage_unlink"):
            await session.run_sync(verify_attempt)
        removal = asyncio.create_task(asyncio.to_thread(remove))
        try:
            await asyncio.shield(removal)
        except asyncio.CancelledError:
            # The filesystem thread cannot be cancelled. Hold the publication
            # lock until it has stopped touching the indexed path.
            await asyncio.gather(removal, return_exceptions=True)
            raise


async def apply_damaged_policy(
    session: AsyncSession,
    recording: Recording,
    *,
    action: str | None = None,
    safety: SafetyReport | None = None,
) -> str:
    """Apply the configured policy to one recording and return its outcome."""
    settings = get_settings_service()
    selected = action or str(settings.get_nowait("scanner.damaged_footage_action"))

    if selected == "keep":
        return "restored" if _restore_policy_hidden(recording) else "kept"
    if not is_damaged(recording):
        # Also repairs rows hidden by an older, over-broad policy. A warning may still be
        # useful diagnostics without making a playable recording disappear.
        return "restored" if _restore_policy_hidden(recording) else "kept"
    if recording.file_missing:
        return "kept"
    if selected == "hide":
        probe = _probe(recording)
        existing = probe.get(_POLICY_KEY)
        if recording.ignored and isinstance(existing, dict) and existing.get("status") == "hidden":
            # Reconciliation runs after every scan. Reapplying the same hide inflated the
            # scan summary, logged the same files and triggered a full journey rebuild on
            # every interval even though nothing had changed.
            return "kept"
        _hide(recording, status="hidden")
        log.info("damaged footage hidden", file=recording.filename, reason=_reason(recording))
        return "hidden"

    # Deletion is explicit, but explicit is not enough: the current mount must still pass
    # every retention safety check and be writable at the moment the file is removed.
    safety = safety or await evaluate_safety(session)
    if not safety.ok or not safety.writable:
        detail = safety.blocked_reason or "footage directory is read-only"
        _hide(recording, status="delete_blocked", detail=detail)
        log.warning(
            "damaged footage deletion blocked; hidden instead",
            file=recording.filename,
            reason=detail,
        )
        return "blocked"

    try:
        await _unlink_damaged(session, recording, await settings.footage_dir(), safety)
    except (OSError, PathTraversalError) as exc:
        _hide(recording, status="delete_blocked", detail=str(exc))
        log.warning(
            "could not delete damaged footage; hidden instead",
            file=recording.filename,
            error=str(exc),
        )
        return "blocked"

    # The share is not what it was measured to be a moment ago. Retention's own delete
    # path does this too; this is the other place footage leaves the tree.
    forget_tree_measurements()

    probe = _probe(recording)
    policy = _remember_original_state(recording, probe)
    policy.update(
        {
            "action": "delete",
            "status": "deleted",
            "applied_at": datetime.now(UTC).isoformat(),
        }
    )
    probe[_POLICY_KEY] = policy
    probe["source_damaged"] = True
    recording.probe_json = probe
    recording.ignored = True
    recording.file_missing = True
    recording.deleted_at = datetime.now(UTC)
    recording.state = RecordingState.DELETED
    log.warning("damaged footage deleted", file=recording.filename, reason=_reason(recording))
    return "deleted"


async def apply_known_damaged_policy(session: AsyncSession) -> DamagedPolicySummary:
    """Reconcile known damaged files after a scan, including previously hidden ones."""
    action = str(get_settings_service().get_nowait("scanner.damaged_footage_action"))
    if action == "keep":
        stmt = select(Recording).where(
            Recording.file_missing.is_(False),
            Recording.ignored.is_(True),
        )
    else:
        # SQLite's JSON extractor lets a scan touch only the exceptional rows instead of
        # materialising every healthy recording merely to inspect a Python dictionary.
        stmt = select(Recording).where(
            Recording.file_missing.is_(False),
            or_(
                Recording.state.in_([RecordingState.INVALID, RecordingState.IGNORED]),
                # JSON_EXTRACT on SQLite, ->> on PostgreSQL.
                Recording.probe_json["source_damaged"].as_boolean().is_(True),
            ),
        )

    rows = list((await session.execute(stmt)).scalars())
    summary = DamagedPolicySummary()
    safety = await evaluate_safety(session) if action == "delete" and rows else None
    for recording in rows:
        outcome = await apply_damaged_policy(
            session,
            recording,
            action=action,
            safety=safety,
        )
        if outcome == "hidden":
            summary.hidden += 1
        elif outcome == "deleted":
            summary.deleted += 1
        elif outcome == "restored":
            summary.restored += 1
        elif outcome == "blocked":
            summary.blocked += 1
    return summary
