"""Footage discovery.

The scan is designed around three constraints from the brief: a restart must not
reprocess everything, a scan must not hash hundreds of gigabytes, and a file the dashcam
is still writing must not be analysed halfway through.

The cost hierarchy is deliberate. For an unchanged file the scan does exactly one
``stat()`` and nothing else — no hashing, no ffprobe, no database write. Only a changed
size or mtime escalates to a partial fingerprint, and only a changed fingerprint escalates
to reprocessing.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import stat
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from sqlalchemy import Row, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.paths import forget_tree_measurements, library_root
from app.core.settings_service import get_settings_service
from app.damaged_policy import apply_known_damaged_policy, forget_damage_verdict
from app.db.models import (
    NEW_FOOTAGE_PRIORITY,
    JobKind,
    JobState,
    ProcessingJob,
    Recording,
    RecordingState,
    ScanRun,
    StageState,
)
from app.db.session import session_scope, writer_context
from app.retention.safety import DISK_VS_INDEX_MIN_RATIO
from app.scanner.fingerprint import fingerprint_file
from app.scanner.naming import parse_recording_name, resolve_camera
from app.scanner.stability import Verdict, assess

log = get_logger(__name__)

#: Rows are flushed in batches so a scan over a very large share holds a bounded amount
#: of state regardless of how many files it finds.
_BATCH_SIZE = 200
# Bound both the lifetime of a prepared observation and the number of rows written
# under a single SQLite writer reservation. Unchanged rows never take that reservation.
_PUBLISH_SIZE = 16

#: The states ``queue_unprocessed`` will hand to a worker. Declared once because two places
#: depend on the same answer: the query itself, and the settling branch that has to take a
#: file *out* of that set while it is still being written.
QUEUEABLE_STATES: tuple[RecordingState, ...] = (
    RecordingState.DISCOVERED,
    RecordingState.METADATA_EXTRACTED,
)
_HOLD_WHILE_CHANGING = (*QUEUEABLE_STATES, RecordingState.QUEUED)


@dataclass(slots=True)
class _Entry:
    path: Path
    rel_path: str
    size: int
    mtime_ns: int


@dataclass(slots=True)
class _Observation:
    entry: _Entry
    previous: Row | None
    verdict: Verdict
    fingerprint: str | None = None
    after: os.stat_result | None = None


def _version(row: Recording | Row | None) -> tuple | None:
    """Reject observations superseded by another scan, processing or retention."""
    if row is None:
        return None
    return (
        row.id,
        row.first_seen_at,
        row.file_missing,
        row.deleted_at,
        row.size_bytes,
        row.mtime_ns,
        row.fingerprint,
        row.fingerprint_size_bytes,
        row.fingerprint_mtime_ns,
        row.state,
    )


@dataclass(slots=True)
class ScanSummary:
    scan_run_id: int | None = None
    seen: int = 0
    new: int = 0
    changed: int = 0
    unsettled: int = 0
    #: Files that are stable and unusable -- zero bytes, most often. Counted apart from
    #: `errors` because the scan worked perfectly; the file is what is wrong.
    invalid: int = 0
    damaged_hidden: int = 0
    damaged_deleted: int = 0
    damaged_delete_blocked: int = 0
    damaged_restored: int = 0
    missing: int = 0
    errors: int = 0
    duration_s: float = 0.0
    queued: int = 0
    error_message: str | None = None
    warnings: list[str] = field(default_factory=list)


# How far the file count may fall below the index before a scan refuses to conclude that the
# difference is deletion. Imported from retention rather than restated here: the two are
# answering the same question — does this directory look like the one we indexed? — and a
# comment saying "these must not disagree" beside a copied literal cannot enforce it.


class Scanner:
    """Walks the footage root and keeps the ``recordings`` index in step with it."""

    def __init__(self, footage_dir: Path | None = None) -> None:
        self._footage_dir_override = footage_dir
        #: Directories the walk could not read during the current scan.
        #:
        #: A list rather than a counter so the walk generator can append to state the *run*
        #: owns. It used to be an integer attribute on this object, zeroed at the top of
        #: every scan -- and the scheduler holds exactly one Scanner while `POST /api/scan`
        #: can start a second scan at any moment. A manual scan therefore reset the count a
        #: scheduled one was still accumulating, and the scheduled scan then concluded it
        #: had seen the share cleanly and let `_mark_missing` run against a demonstrably
        #: partial view of it. Marking files missing is the one destructive conclusion this
        #: module draws, and that counter is the first thing standing in front of it.
        self._walk_errors: list[str] = []
        #: One scan at a time. Two concurrent walks also race to insert the same new
        #: `rel_path`, and that UNIQUE violation surfaces at commit -- outside the per-entry
        #: guard -- taking the whole scan down with it.
        self._lock = asyncio.Lock()

    async def _reconciliation_blocked(self, summary: ScanSummary) -> str | None:
        """Why this scan must not conclude anything is missing, or ``None`` if it may.

        Marking a file missing is a destructive conclusion drawn from an absence, and an
        absence is exactly what a broken mount looks like. The footage directory is bind
        mounted, so if the host source is empty or unmounted when the container starts,
        the path still exists, the walk yields nothing, no exception is raised — and every
        indexed recording gets stamped ``file_missing`` with a ``deleted_at`` timestamp
        while the run is recorded as a clean success.

        The damage does not stop at the index. ``evaluate_safety`` counts only rows that
        are *not* flagged missing, and its consistency guard passes when the index is
        empty. So zeroing the index disarms the one retention check designed to notice a
        wrong or partial mount, using the very event it exists to detect.

        Retention already refuses to act on a directory it cannot vouch for. The scanner
        needs the same posture from the other side: reconcile deletions only from a view
        of the share that is worth trusting.
        """
        if summary.errors:
            return (
                f"{summary.errors} error(s) during the walk; the view of the share is "
                "incomplete, so nothing is being marked missing"
            )

        indexed = await self._indexed_count()
        if indexed == 0:
            return None

        if summary.seen == 0:
            return (
                f"the footage directory looks empty while {indexed} recordings are "
                "indexed; treating that as an unavailable share rather than as deletions"
            )
        if summary.seen < indexed * DISK_VS_INDEX_MIN_RATIO:
            return (
                f"only {summary.seen} files found against {indexed} indexed; a drop this "
                "large is a mount problem far more often than it is real deletion"
            )
        return None

    @staticmethod
    async def _indexed_count() -> int:
        async with session_scope() as session:
            return int(
                (
                    await session.execute(
                        select(func.count(Recording.id)).where(Recording.file_missing.is_(False))
                    )
                ).scalar()
                or 0
            )

    async def _footage_dir(self) -> Path:
        if self._footage_dir_override is not None:
            return self._footage_dir_override
        return await asyncio.to_thread(library_root)

    # -- filesystem walk ---------------------------------------------------------------

    def _walk(
        self,
        root: Path,
        extensions: frozenset[str],
        follow_symlinks: bool,
        errors: list[str] | None = None,
    ) -> Iterator[_Entry]:
        """Depth-first walk yielding one entry at a time.

        ``os.scandir`` rather than ``glob``/``rglob``: scandir exposes the stat data the
        directory listing already carries, so an unchanged file costs no extra syscall,
        and streaming keeps memory flat over hundreds of thousands of files.
        """
        stack: list[Path] = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=follow_symlinks):
                                # Dot-directories are working space, not footage. The
                                # ingest stages arrivals in `.ingest_staging` inside this
                                # very tree -- same filesystem, so committing a finished
                                # file is a rename rather than a copy -- and a half-written
                                # file must never be indexed as a recording.
                                if entry.name.startswith("."):
                                    continue
                                stack.append(Path(entry.path))
                                continue
                            if not entry.is_file(follow_symlinks=follow_symlinks):
                                continue
                            if os.path.splitext(entry.name)[1].lower() not in extensions:
                                continue
                            stat = entry.stat(follow_symlinks=follow_symlinks)
                            path = Path(entry.path)
                            yield _Entry(
                                path=path,
                                rel_path=path.relative_to(root).as_posix(),
                                size=stat.st_size,
                                mtime_ns=stat.st_mtime_ns,
                            )
                        except OSError:
                            # Continue indexing readable files, but a failed stat is
                            # not evidence that this entry was deleted.
                            (self._walk_errors if errors is None else errors).append(entry.path)
                            continue
            except OSError as exc:
                # Counted, not just logged. A directory that becomes unreadable partway
                # through leaves a partial view of the share, and the caller has to know
                # that before it decides anything is missing.
                (self._walk_errors if errors is None else errors).append(str(current))
                log.warning("could not read directory", path=str(current), error=str(exc))

    @staticmethod
    def _arrivals(
        root: Path, extensions: frozenset[str], names: frozenset[str], errors: list[str]
    ) -> Iterator[_Entry]:
        """Read only the flat files just published by ingest, never directories or links."""
        from app.ingest.adb import is_safe_name

        for name in sorted(names):
            if (
                not is_safe_name(name)
                or name.startswith(".")
                or name.endswith("\n")
                or Path(name).name != name
                or Path(name).suffix.lower() not in extensions
            ):
                continue
            path = root / name
            try:
                info = path.lstat()
            except OSError:
                errors.append(name)
                continue
            if stat.S_ISREG(info.st_mode):
                yield _Entry(path, name, info.st_size, info.st_mtime_ns)

    # -- scan --------------------------------------------------------------------------

    class AlreadyScanning(RuntimeError):
        """A scan is already walking the share."""

    async def scan(
        self, trigger: str = "scheduled", *, arrivals: frozenset[str] | None = None
    ) -> ScanSummary:
        """Walk the share, refusing to start a second walk over the same one.

        Refuses rather than queues. An `asyncio.Lock` alone would be correct and unpleasant:
        the scheduler and `POST /api/scan` share one Scanner, so a manual scan issued during
        a scheduled one would hold the request open for the rest of that walk *and then walk
        the whole share again* -- and three impatient clicks would queue three full scans
        behind each other, while the scheduler's own loop, which awaits its tasks in
        sequence, waited on all of them before it could reclaim a stranded job or prune a
        log.
        """
        if self._lock.locked():
            raise Scanner.AlreadyScanning("a scan is already running")
        async with self._lock:
            return await self._scan(trigger, arrivals)

    async def _scan(self, trigger: str, arrivals: frozenset[str] | None = None) -> ScanSummary:
        started = time.monotonic()
        scan_started_at = datetime.now(UTC)
        summary = ScanSummary()
        walk_errors: list[str] = []
        settings = get_settings_service()

        root = await self._footage_dir()
        extensions = await settings.media_extensions()
        follow_symlinks = bool(settings.get_nowait("scanner.follow_symlinks"))
        settle_s = await settings.settle_seconds()
        sample_bytes = int(settings.get_nowait("scanner.fingerprint_bytes"))
        # Filenames carry local wall-clock time with no zone, exactly like the on-screen
        # overlay. Both have to be interpreted through the same configured timezone or
        # they land hours apart in the database and tear journeys in half.
        tz = await settings.timezone()

        async with session_scope() as session:
            run = ScanRun(trigger=trigger)
            session.add(run)
            await session.flush()
            summary.scan_run_id = run.id
            run_id = run.id

        available = await asyncio.to_thread(lambda: root.exists() and root.is_dir())
        if not available:
            summary.error_message = f"footage directory {root} is not available"
            log.error("scan aborted", reason=summary.error_message)
            await self._finish_run(run_id, summary, started)
            return summary

        now_ns = time.time_ns()
        settle_ns = int(settle_s * 1_000_000_000)
        seen_paths: set[str] = set()
        walker = (
            self._walk(root, extensions, follow_symlinks, walk_errors)
            if arrivals is None
            else self._arrivals(root, extensions, arrivals, walk_errors)
        )
        try:
            while True:
                # os.scandir/stat on a hard NFS mount may block in the kernel. Pull one
                # bounded batch in a worker thread, then return to the loop for database
                # work and API traffic before touching the share again.
                batch = await asyncio.to_thread(lambda: list(itertools.islice(walker, _BATCH_SIZE)))
                if not batch:
                    break
                for entry in batch:
                    summary.seen += 1
                    seen_paths.add(entry.rel_path)
                with writer_context("scanner-batch", run_id):
                    await self._process_batch(batch, summary, now_ns, settle_ns, sample_bytes, tz)
        except Exception as exc:
            summary.errors += 1
            summary.error_message = f"{type(exc).__name__}: {exc}"
            log.exception("scan failed", error=str(exc))
        finally:
            walker.close()

        summary.errors += len(walk_errors)
        if arrivals is not None:
            # A list of successful transfers never authorises a deletion or a missing
            # verdict, even if it happens to cover most of the library. The normal
            # periodic scan still owns reconciliation and the damage policy.
            await self._finish_run(run_id, summary, started)
            log.info(
                "ingest scan complete",
                scan_id=run_id,
                seen=summary.seen,
                new=summary.new,
                changed=summary.changed,
                unsettled=summary.unsettled,
                errors=summary.errors,
                duration_s=round(summary.duration_s, 2),
            )
            return summary
        skip_reason = await self._reconciliation_blocked(summary)
        if skip_reason is None:
            summary.missing = await self._mark_missing(seen_paths, scan_started_at)
            if summary.missing:
                forget_tree_measurements()
        else:
            summary.error_message = summary.error_message or skip_reason
            log.warning("skipped marking files missing", reason=skip_reason, seen=summary.seen)

        # Reconcile after the walk so a stable zero-byte file condemned during this scan
        # is handled immediately, while damage found by the processing worker is picked up
        # here on the next scan. Deletion is independently safety-gated by the policy.
        async with session_scope() as session:
            damaged = await apply_known_damaged_policy(session)
            summary.damaged_hidden = damaged.hidden
            summary.damaged_deleted = damaged.deleted
            summary.damaged_delete_blocked = damaged.blocked
            summary.damaged_restored = damaged.restored
        if summary.damaged_deleted:
            forget_tree_measurements()

        await self._finish_run(run_id, summary, started)

        # Exactly one line per scan. One per file would bury everything else in the log.
        log.info(
            "footage scan complete",
            scan_id=run_id,
            trigger=trigger,
            seen=summary.seen,
            new=summary.new,
            changed=summary.changed,
            unsettled=summary.unsettled,
            invalid=summary.invalid,
            damaged_hidden=summary.damaged_hidden,
            damaged_deleted=summary.damaged_deleted,
            damaged_delete_blocked=summary.damaged_delete_blocked,
            damaged_restored=summary.damaged_restored,
            missing=summary.missing,
            errors=summary.errors,
            duration_s=round(summary.duration_s, 2),
        )
        return summary

    async def _process_batch(
        self,
        batch: list[_Entry],
        summary: ScanSummary,
        now_ns: int,
        settle_ns: int,
        sample_bytes: int,
        tz: tzinfo,
    ) -> None:
        # A subsequent camera SELECT used to autoflush the previous INSERT, holding
        # SQLite's only writer across every remaining NFS fingerprint in the batch.
        # Release even the read session before waiting for the share.
        async with session_scope() as session:
            # Only the fields used by the initial check and _version. Load full rows
            # under the publication lock below for the few files that changed.
            rows = await session.execute(
                select(
                    Recording.rel_path,
                    Recording.video_codec,
                    Recording.id,
                    Recording.first_seen_at,
                    Recording.file_missing,
                    Recording.deleted_at,
                    Recording.size_bytes,
                    Recording.mtime_ns,
                    Recording.fingerprint,
                    Recording.fingerprint_size_bytes,
                    Recording.fingerprint_mtime_ns,
                    Recording.state,
                ).where(Recording.rel_path.in_([e.rel_path for e in batch]))
            )
            existing = {row.rel_path: row for row in rows}

        pending: list[_Observation] = []
        for entry in batch:
            row = existing.get(entry.rel_path)
            if row is not None and (entry.size, entry.mtime_ns) != (row.size_bytes, row.mtime_ns):
                # A filesystem swap precedes its database commit. Never demote
                # that recording or publish the pre-swap scandir observation.
                from app.media.hevc_store import archiving, identity

                try:
                    if await asyncio.to_thread(archiving, entry.path) or (
                        row.video_codec == "hevc"
                        and await asyncio.to_thread(identity, entry.path)
                        != (entry.size, entry.mtime_ns)
                    ):
                        continue
                except OSError:
                    summary.errors += 1
                    continue
            verdict = assess(
                size=entry.size,
                mtime_ns=entry.mtime_ns,
                now_ns=now_ns,
                settle_ns=settle_ns,
                previous_size=row.size_bytes if row is not None else None,
                previous_mtime_ns=row.mtime_ns if row is not None else None,
            )
            observation = _Observation(entry, row, verdict)
            if verdict.ready:
                if (
                    row is not None
                    # A missing file can return with a reused name, length and
                    # coarse camera timestamp. Verify it once before reuse.
                    and not row.file_missing
                    and row.fingerprint is not None
                    and (
                        row.fingerprint_size_bytes,
                        row.fingerprint_mtime_ns,
                    )
                    == (entry.size, entry.mtime_ns)
                ):
                    if row.state is not RecordingState.SETTLING:
                        continue
                else:
                    try:
                        observation.fingerprint = await fingerprint_file(entry.path, sample_bytes)
                    except OSError as exc:
                        summary.errors += 1
                        log.warning("could not index file", file=entry.rel_path, error=str(exc))
                        continue
            pending.append(observation)
            if len(pending) == _PUBLISH_SIZE:
                await self._publish(pending, summary, tz)
                pending.clear()
        if pending:
            await self._publish(pending, summary, tz)

    async def _publish(self, pending: list[_Observation], summary: ScanSummary, tz: tzinfo) -> None:
        # Recheck each sampled path after reading the whole group. This also catches a
        # replacement of an earlier clip during a slow read of a later one.
        ready: list[_Observation] = []
        for observation in pending:
            if observation.fingerprint is not None:
                try:
                    observation.after = await asyncio.to_thread(observation.entry.path.stat)
                except OSError as exc:
                    summary.errors += 1
                    log.warning(
                        "could not index file", file=observation.entry.rel_path, error=str(exc)
                    )
                    continue
            ready.append(observation)
        if not ready:
            return

        try:
            delta = await self._write_observations(ready, tz)
        except IntegrityError as exc:
            # PostgreSQL cannot SELECT FOR UPDATE a row which did not exist. If
            # another scan inserted a recording or camera first, recheck once in a
            # fresh transaction. Other integrity failures must abort the scan.
            if getattr(exc.orig, "sqlstate", None) != "23505":
                raise
            delta = await self._write_observations(ready, tz)
        # Only count rows after a successful commit.
        if (
            delta.new
            or delta.changed
            or delta.invalid
            or delta.unsettled
            or any(item.previous is not None and item.previous.file_missing for item in ready)
        ):
            forget_tree_measurements()
        summary.new += delta.new
        summary.changed += delta.changed
        summary.unsettled += delta.unsettled
        summary.invalid += delta.invalid

    async def _write_observations(
        self, observations: list[_Observation], tz: tzinfo
    ) -> ScanSummary:
        delta = ScanSummary()
        async with session_scope() as session:
            # Fence the recheck and publication together. There is no filesystem
            # access from here to commit, including for previously unseen cameras.
            if session.get_bind().dialect.name == "sqlite":
                await (await session.connection()).exec_driver_sql("BEGIN IMMEDIATE")
            rows = await session.scalars(
                select(Recording)
                .where(Recording.rel_path.in_([o.entry.rel_path for o in observations]))
                .order_by(Recording.id)
                .with_for_update()
            )
            existing = {row.rel_path: row for row in rows}
            camera_ids: dict[str, int] = {}
            stamped = datetime.now(UTC)
            for observation in observations:
                row = existing.get(observation.entry.rel_path)
                if _version(row) != _version(observation.previous):
                    # The old stat must never undo a newer fingerprint or deletion.
                    # Ask the settling follow-up for a fresh observation.
                    delta.unsettled += 1
                    continue
                await self._reconcile(session, observation, row, delta, tz, camera_ids)
                if row is not None and session.is_modified(row, include_collections=False):
                    row.last_scanned_at = stamped
        return delta

    async def _reconcile(
        self,
        session: AsyncSession,
        observation: _Observation,
        row: Recording | None,
        summary: ScanSummary,
        tz: tzinfo,
        camera_ids: dict[str, int],
    ) -> None:
        now = datetime.now(UTC)
        entry = observation.entry
        verdict = observation.verdict

        if row is None:
            parsed = parse_recording_name(entry.path.name)
            if parsed and parsed.camera_key not in camera_ids:
                camera_ids[parsed.camera_key] = (
                    await resolve_camera(session, parsed.camera_key)
                ).id
            recording = Recording(
                rel_path=entry.rel_path,
                filename=entry.path.name,
                camera_id=camera_ids[parsed.camera_key] if parsed else None,
                size_bytes=entry.size,
                mtime_ns=entry.mtime_ns,
                started_at=parsed.started_at.replace(tzinfo=tz).astimezone(UTC) if parsed else None,
                state=RecordingState.DISCOVERED,
                first_seen_at=now,
                last_scanned_at=now,
            )
            if verdict.ready:
                recording.fingerprint = observation.fingerprint
                after = observation.after
                assert after is not None
                if (after.st_size, after.st_mtime_ns) == (entry.size, entry.mtime_ns):
                    recording.fingerprint_size_bytes = entry.size
                    recording.fingerprint_mtime_ns = entry.mtime_ns
                else:
                    recording.size_bytes = after.st_size
                    recording.mtime_ns = after.st_mtime_ns
                    recording.fingerprint = None
                    recording.state = RecordingState.SETTLING
                    summary.unsettled += 1
            elif verdict.invalid:
                self._mark_invalid(recording, verdict.reason, now)
                summary.invalid += 1
            else:
                recording.state = RecordingState.SETTLING
                summary.unsettled += 1
            session.add(recording)
            summary.new += 1
            return

        if row.file_missing:
            # Reappeared — most often a share that was briefly unmounted.
            row.file_missing = False
            row.deleted_at = None
            if row.state is RecordingState.FAILED:
                # It failed because it was not there, and now it is. Nothing else was ever
                # going to notice: the fingerprint has not changed, so every later scan
                # took the cheap path and the recording stayed failed for the lifetime of
                # the index over a mount that came back a minute later.
                row.state = RecordingState.DISCOVERED
                row.error_message = None

        # Always record what was just seen, whatever the verdict: the next scan's
        # stability comparison is made against these two numbers, so failing to update
        # them would freeze a growing file's assessment at its first sighting.
        size_changed = row.size_bytes != entry.size or row.mtime_ns != entry.mtime_ns
        row.size_bytes = entry.size
        row.mtime_ns = entry.mtime_ns

        if verdict.settling:
            summary.unsettled += 1
            # A moved stat is not, on its own, evidence against a verdict about content.
            #
            # A recording the *pipeline* condemned -- no decodable video stream, say --
            # keeps its fingerprint, and demoting it here discarded that verdict: the next
            # scan then had nothing left to distinguish it from an ordinary file and
            # requeued it to fail again. Left alone, the provenance check further down
            # re-reads its bytes on the next scan and decides properly: identical, and the
            # verdict stands; different, and it is reset like any other changed file.
            if row.state in _HOLD_WHILE_CHANGING:
                # Held out of the queue while it moves. `queue_unprocessed` selects on
                # these states plus a non-null fingerprint, so a row that was ready and is
                # now growing again would otherwise be handed to a worker mid-write --
                # which is the whole reason this state exists. Existing queued jobs
                # must also wait for the new generation to be fingerprinted.
                row.state = RecordingState.SETTLING
                row.error_message = None
            elif row.state is RecordingState.INVALID and row.fingerprint is None:
                # A file the *scanner* condemned -- zero bytes -- that has started moving
                # again is no longer a verdict: this is the segment the camera came back
                # and filled in. The withheld fingerprint is exactly what marks it.
                row.state = RecordingState.SETTLING
                row.error_message = None
            return

        if verdict.invalid:
            if row.state is not RecordingState.INVALID or size_changed:
                self._mark_invalid(row, verdict.reason, now)
                summary.invalid += 1
            return

        # Ready. The fast path is a file whose *current* bytes have already been
        # fingerprinted -- one stat and nothing else, which is what makes a scan over a
        # large share affordable.
        #
        # The test is against the stat the fingerprint was taken from, not against the one
        # the previous scan recorded, and that distinction is the whole of the bug this
        # replaced. `size_changed` compares `entry` with `row.size_bytes`/`row.mtime_ns`,
        # which are rewritten unconditionally a few lines above so the *stability* check
        # has a fresh baseline. So a file that changes is "changed" for exactly one scan --
        # the scan that also, correctly, holds it back for a settling observation and
        # returns before it gets anywhere near a fingerprint. On the next scan the stat
        # matches the values that scan wrote, `size_changed` is False, and the file is
        # skipped. Every line below was unreachable for any row that already had a
        # fingerprint: a recording whose file was replaced kept the analysis of bytes that
        # were no longer there, and one that had never been analysed sat in SETTLING
        # forever, invisible to `queue_unprocessed` and excluded from every bulk rebuild.
        #
        # That is not a theoretical sequence. `app.ingest.puller` deliberately overwrites a
        # short local copy with the complete one when a transfer was cut off mid-file.
        #
        # `fingerprint is None` still separates the two kinds of invalid. It is withheld
        # while a file is still moving and cleared when the *scanner* condemns a file, so
        # its absence means "these bytes have never been read". A recording the *pipeline*
        # condemned keeps its fingerprint, so it takes the cheap path and stays invalid --
        # without that distinction every scan would resurrect a file with no video stream,
        # requeue it, and watch it fail again.
        # A settled row whose bytes are already fingerprinted comes out of SETTLING here,
        # before the cheap path — because the cheap path is what it would otherwise be
        # stranded behind.
        #
        # The mtime-age branch of `assess` puts a row into SETTLING without its stat having
        # moved (a file written seconds ago), so its provenance still matches on the very
        # next scan and the early return below fires forever. The row is by definition
        # settled: the bytes on disk are the bytes that were read.
        if row.state is RecordingState.SETTLING and row.fingerprint is not None:
            row.state = RecordingState.DISCOVERED

        if (
            observation.fingerprint is None
            and row.fingerprint is not None
            and (
                row.fingerprint_size_bytes,
                row.fingerprint_mtime_ns,
            )
            == (entry.size, entry.mtime_ns)
        ):
            return

        fingerprint = observation.fingerprint
        # The scandir stat describes the path before the fingerprint read. If the camera,
        # copier or operator replaced it during that read, recording the old stat as the
        # digest's provenance can let the next scan take the unchanged fast path for bytes
        # that were never fingerprinted consistently. Hold it for another observation.
        after = observation.after
        assert fingerprint is not None and after is not None
        if (after.st_size, after.st_mtime_ns) != (entry.size, entry.mtime_ns):
            row.size_bytes = after.st_size
            row.mtime_ns = after.st_mtime_ns
            if row.state in _HOLD_WHILE_CHANGING or row.state is RecordingState.SETTLING:
                row.state = RecordingState.SETTLING
                row.error_message = None
            summary.unsettled += 1
            return
        # Recorded whatever the digest turns out to be, so the next scan takes the cheap
        # path either way. Without this a file that is touched without being changed --
        # `touch`, a share that rewrites mtimes, a restored backup -- would be read again
        # on every scan for the rest of its life.
        row.fingerprint_size_bytes = entry.size
        row.fingerprint_mtime_ns = entry.mtime_ns

        if row.fingerprint == fingerprint:
            # A touched file whose bytes are identical must not re-analyse the recording.
            #
            # It does have to come back out of SETTLING, though, and this is the upgrade
            # path rather than an ordinary one: the branch above no longer puts a
            # fingerprinted row there, but a database written before it did can still hold
            # rows that were stranded that way -- which is exactly what migration 0011
            # leaves un-backfilled so they are re-read here. There is no record of what
            # state they came from, so DISCOVERED is the honest answer: it costs one
            # analysis pass, after which a genuinely unusable file earns the same verdict
            # again from a run that can actually judge it.
            if row.state is RecordingState.SETTLING:
                row.state = RecordingState.DISCOVERED
            return

        # A different fingerprint means the previous probe and policy decision
        # described another recording, even when the camera reused its name.
        forget_damage_verdict(row)
        row.fingerprint = fingerprint
        row.state = RecordingState.DISCOVERED
        row.telemetry_review_state = None
        row.metadata_state = StageState.PENDING
        row.telemetry_state = StageState.PENDING
        row.detection_state = StageState.PENDING
        row.plate_state = StageState.PENDING
        row.error_message = None
        row.error_count = 0
        summary.changed += 1

    @staticmethod
    def _mark_invalid(row: Recording, reason: str | None, now: datetime) -> None:
        """Record that this file can never be processed, and why.

        The reason is stored where the recordings list already shows it. A user looking at
        a file that is not being analysed has to be able to see the difference between "we
        have not got to it" and "there is nothing in it", and the queue has to see the same
        difference so it stops handing out attempts.
        """
        row.state = RecordingState.INVALID
        row.error_message = reason
        row.last_error_at = now
        # Deliberately left unfingerprinted. The fingerprint is what says "these bytes have
        # been read"; withholding it means a file that later gains content is picked up by
        # the ordinary changed-content path rather than needing a special case.
        row.fingerprint = None
        row.fingerprint_size_bytes = None
        row.fingerprint_mtime_ns = None
        log.info("recording cannot be processed", file=row.filename, reason=reason)

    async def _mark_missing(self, seen: set[str], scan_started_at: datetime) -> int:
        """Flag indexed files that are no longer on disk.

        Rows are kept, never deleted: the detections, plates and telemetry derived from a
        recording remain useful history after the video itself is gone.
        """
        # A concurrent scan may have published an arrival after this walk passed
        # its directory. Check the same cutoff on the UPDATE as on the SELECT.
        eligible = (
            Recording.file_missing.is_(False),
            Recording.first_seen_at < scan_started_at,
            or_(Recording.last_scanned_at.is_(None), Recording.last_scanned_at < scan_started_at),
        )
        async with session_scope() as session:
            rows = (
                await session.execute(select(Recording.id, Recording.rel_path).where(*eligible))
            ).all()
            missing_ids = [rid for rid, rel in rows if rel not in seen]
            if not missing_ids:
                return 0
            result = await session.execute(
                update(Recording)
                .where(Recording.id.in_(missing_ids), *eligible)
                .values(file_missing=True, deleted_at=datetime.now(UTC))
                .execution_options(synchronize_session=False)
            )
            return result.rowcount

    async def _finish_run(self, run_id: int, summary: ScanSummary, started: float) -> None:
        summary.duration_s = time.monotonic() - started
        async with session_scope() as session:
            run = await session.get(ScanRun, run_id)
            if run is None:
                return
            run.finished_at = datetime.now(UTC)
            run.files_seen = summary.seen
            run.files_new = summary.new
            run.files_changed = summary.changed
            run.files_missing = summary.missing
            run.files_unsettled = summary.unsettled
            run.errors = summary.errors
            run.duration_s = summary.duration_s
            run.error_message = summary.error_message


async def queue_unprocessed(session: AsyncSession, limit: int | None = None) -> int:
    """Create processing jobs for recordings that need work.

    Skips anything that already has a queued or running job, so calling this repeatedly —
    which the scheduler does on every scan — never stacks duplicates.

    ``SETTLING`` and ``INVALID`` recordings are absent from the state filter rather than
    excluded by a special case: neither is work that is waiting, and a file with no bytes
    in it must not be handed a processing attempt however many times this runs.
    """
    # Repair jobs that a bulk reanalysis incorrectly stole from the new-footage queue.
    # A recording that has never reached ``summarise`` has no thumbnail and no prior
    # analysis to redo. It must keep normal processing priority instead of waiting behind
    # hundreds of already-analysed clips. This also repairs queues created by releases
    # before the bulk endpoint stopped selecting these recordings.
    #
    # Only ``REPROCESS`` jobs, which is what makes this a repair rather than a second
    # opinion about priority. A queue *rebuild* deliberately queues the whole library in
    # one chronological tier -- never-analysed recordings included, at bulk priority, as
    # ``PROCESS`` jobs that already run whatever the recording needs. There is nothing
    # wrong with those, and pulling them to the front on the next scan would take the
    # ordering the user asked for apart mid-run. What is actually broken is a job that
    # claims to be *re*-processing a recording that has never been processed at all.
    never_processed = select(Recording.id).where(
        Recording.processed_at.is_(None),
        Recording.ignored.is_(False),
        Recording.file_missing.is_(False),
    )
    promoted = await session.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.recording_id.in_(never_processed),
            ProcessingJob.state == JobState.QUEUED,
            ProcessingJob.kind == JobKind.REPROCESS,
            ProcessingJob.priority > NEW_FOOTAGE_PRIORITY,
        )
        .values(kind=JobKind.PROCESS, stages=None, priority=NEW_FOOTAGE_PRIORITY)
        .execution_options(synchronize_session=False)
    )
    if promoted.rowcount:
        log.info("restored new-footage queue priority", jobs=promoted.rowcount)

    active = select(ProcessingJob.recording_id).where(
        ProcessingJob.state.in_([JobState.QUEUED, JobState.RUNNING]),
        ProcessingJob.recording_id.isnot(None),
    )

    stmt = (
        select(Recording)
        .where(
            Recording.ignored.is_(False),
            Recording.file_missing.is_(False),
            Recording.state.in_(QUEUEABLE_STATES),
            # A fingerprint is deliberately withheld from a file whose mtime is still
            # inside the settle window, which makes its absence an exact marker for "the
            # dashcam is probably still writing this". Without this the settle window did
            # nothing for *new* files: the row was created, counted as new, and picked up
            # by the very same scan, so every drive's final segment was probed mid-write
            # and cached a truncated duration, a partial telemetry track and a thumbnail
            # from an incomplete file.
            Recording.fingerprint.isnot(None),
            Recording.id.notin_(active),
        )
        .order_by(Recording.started_at.desc().nullslast())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    recordings = (await session.execute(stmt)).scalars().all()
    for recording in recordings:
        session.add(
            ProcessingJob(
                recording_id=recording.id,
                kind=JobKind.PROCESS,
                stages=None,  # None means "whatever this recording still needs"
                state=JobState.QUEUED,
            )
        )
        recording.state = RecordingState.QUEUED
    return len(recordings)


async def pending_count(session: AsyncSession) -> int:
    return int(
        (
            await session.execute(
                select(func.count(Recording.id)).where(
                    Recording.ignored.is_(False),
                    Recording.file_missing.is_(False),
                    Recording.state.in_(
                        [
                            RecordingState.DISCOVERED,
                            RecordingState.METADATA_EXTRACTED,
                            RecordingState.QUEUED,
                        ]
                    ),
                )
            )
        ).scalar()
        or 0
    )
