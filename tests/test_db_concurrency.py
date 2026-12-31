"""Concurrent writers must not lose work to "database is locked".

This reproduces a production failure. Two workers, the scheduler and the log sink all
write, and the job-claim query reads before it writes:

    SELECT id FROM processing_jobs WHERE state='queued' ...   -- shared lock
    UPDATE processing_jobs SET state='running' WHERE id=? ... -- needs a write lock

`busy_timeout` does not cover that upgrade. If another connection is writing when the
UPDATE runs, SQLite returns SQLITE_BUSY *immediately* rather than waiting, because waiting
could deadlock. The result was a steady trickle of `OperationalError: database is locked`
in the worker loop, each one an abandoned job.

`BEGIN IMMEDIATE` was the first answer and was the wrong one: it takes the write lock at
the start of *every* transaction, including the read-only ones every API request opens, so
they queued behind the workers' long writes and then failed on BEGIN itself. The fix lives
where the problem does instead -- `queue.claim_next` chooses its candidate inside the
UPDATE, so there is no snapshot to invalidate and nothing to upgrade.

A note on what these tests do and do not prove. The concurrency cases below exercise real
parallel claims and writes, but they pass with or without the fix on a fast local disk --
the race needs enough contention to interleave, which a loaded server running two decoders
supplies and a test machine does not. Reproducing it deterministically is not possible
either: the failing interleaving is "read, let someone else write, then write", and with
the fix in place the second writer simply *waits*, so a scripted version deadlocks by
design rather than failing.

`TestClaimIsOneStatement` is therefore where the regression guard actually lives: one half
asserts the claim keeps its shape, the other that nothing has re-installed a `begin`
handler. The rest are smoke tests that the claim stays atomic and no work is dropped.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from app.db.models import JobState, ProcessingJob, Recording, RecordingState
from app.db.session import session_scope
from app.workers import queue


@pytest.fixture
async def recordings(db_session):
    made = []
    for i in range(40):
        rec = Recording(
            rel_path=f"conc_{i}.ts",
            filename=f"conc_{i}.ts",
            size_bytes=1024,
            state=RecordingState.QUEUED,
        )
        db_session.add(rec)
        made.append(rec)
    await db_session.flush()
    await db_session.commit()
    return made


class TestConcurrentClaims:
    async def test_many_workers_claim_without_lock_errors(self, db_session, recordings):
        """The failure this file exists for: concurrent claims must not raise."""
        async with session_scope() as session:
            for rec in recordings:
                await queue.enqueue(session, rec.id)

        claimed: list[int] = []
        errors: list[Exception] = []

        async def worker(name: str) -> None:
            while True:
                try:
                    async with session_scope() as session:
                        job = await queue.claim_next(session, name)
                        if job is None:
                            return
                        claimed.append(job.id)
                        await queue.complete(session, job, {"by": name})
                except Exception as exc:
                    errors.append(exc)
                    return

        await asyncio.gather(*(worker(f"w{i}") for i in range(6)))

        assert not errors, f"concurrent claims raised: {errors[0]!r}"
        # Every job claimed exactly once -- the atomic claim still holds under contention.
        assert len(claimed) == len(set(claimed)) == len(recordings)

    async def test_no_job_is_left_queued(self, db_session, recordings):
        async with session_scope() as session:
            for rec in recordings:
                await queue.enqueue(session, rec.id)

        async def drain(name: str) -> None:
            while True:
                async with session_scope() as session:
                    job = await queue.claim_next(session, name)
                    if job is None:
                        return
                    await queue.complete(session, job, None)

        await asyncio.gather(*(drain(f"w{i}") for i in range(4)))

        async with session_scope() as session:
            leftover = int(
                (
                    await session.execute(
                        select(func.count(ProcessingJob.id)).where(
                            ProcessingJob.state == JobState.QUEUED
                        )
                    )
                ).scalar()
                or 0
            )
        assert leftover == 0


class TestConcurrentWrites:
    async def test_parallel_writers_all_commit(self, db_session):
        """Bulk telemetry inserts run alongside job bookkeeping in production."""
        errors: list[Exception] = []

        async def writer(index: int) -> None:
            try:
                for n in range(6):
                    async with session_scope() as session:
                        session.add(
                            Recording(
                                rel_path=f"w{index}_{n}.ts",
                                filename=f"w{index}_{n}.ts",
                                size_bytes=n,
                            )
                        )
            except Exception as exc:
                errors.append(exc)

        await asyncio.gather(*(writer(i) for i in range(8)))

        assert not errors, f"parallel writes raised: {errors[0]!r}"
        async with session_scope() as session:
            total = int(
                (
                    await session.execute(
                        select(func.count(Recording.id)).where(Recording.filename.like("w%_%.ts"))
                    )
                ).scalar()
                or 0
            )
        assert total == 48, "a writer silently lost its rows"


class TestClaimIsOneStatement:
    """The claim must not read a candidate and then update it separately.

    That shape takes a read snapshot and needs a write-lock upgrade afterwards, which
    SQLite refuses immediately (SQLITE_BUSY_SNAPSHOT) rather than waiting -- busy_timeout
    does not apply. Selecting inside the UPDATE keeps it atomic.
    """

    def test_claim_selects_inside_the_update(self):
        import inspect

        source = inspect.getsource(queue.claim_next)
        assert "update(ProcessingJob)" in source, "claim_next no longer issues an UPDATE"

        # The candidate is chosen *inside* the claiming statement, and the UPDATE filters
        # on that subquery rather than on an id fetched beforehand. Those two together are
        # the property: a read whose result is bound into a later write is the shape that
        # takes a snapshot and then needs a lock upgrade.
        assert "scalar_subquery()" in source, (
            "claim_next should select the candidate inside the UPDATE, not beforehand"
        )
        assert "ProcessingJob.id == next_queued" in source, (
            "the UPDATE no longer filters on the embedded subquery"
        )

        # A read-only SELECT before it is fine and is deliberately there: under WAL it
        # takes no write lock at all, and it is what stops an idle worker opening a write
        # transaction thirty times a minute to discover the queue is still empty. Its
        # result decides only whether to bother, never which row is claimed.
        assert "runnable is None" in source

    async def test_transactions_stay_deferred(self, db_session):
        """Forcing BEGIN IMMEDIATE starves readers.

        It fixes the claim race by serialising everything, including read-only API
        requests, which then queue behind long worker writes and fail on BEGIN itself.
        Under WAL a deferred read never takes the write lock at all.
        """
        from app.db.session import get_engine

        engine = get_engine()
        assert not engine.sync_engine.dispatch.begin, (
            "a 'begin' handler is installed; if it forces BEGIN IMMEDIATE it will starve "
            "readers behind the workers' write transactions"
        )


class TestJobDiagnosticsArePersisted:
    """How a job ran, not just that it ran.

    The Queue page shows throughput, decoder and inference device per job. All three used
    to be written only by the heartbeat, which is cancelled the moment the job finishes —
    and realtime speed is not even known until the last stage returns, so persisting it
    was a race against the `finally` that kills the heartbeat. On a real library that race
    was lost every time: `speed_realtime` was empty on all 200 jobs sampled and `decoder`
    on 195, so three columns were blank for every recording ever processed.
    """

    async def test_completion_records_how_the_job_ran(self, db_session):
        rec = Recording(
            rel_path="diag.ts",
            filename="diag.ts",
            size_bytes=1024,
            state=RecordingState.QUEUED,
        )
        db_session.add(rec)
        await db_session.flush()
        # Release the fixture session's write lock before another session writes, or the
        # two deadlock and the failure looks like a queue bug rather than a test one.
        await db_session.commit()
        recording_id = rec.id

        async with session_scope() as session:
            await queue.enqueue(session, recording_id)
        async with session_scope() as session:
            job = await queue.claim_next(session, "w1")
            assert job is not None
            await queue.complete(
                session,
                job,
                {"ok": True},
                speed=27.7,
                decoder="vaapi",
                device="GPU",
            )
            job_id = job.id

        async with session_scope() as session:
            stored = await session.get(ProcessingJob, job_id)
            assert stored is not None
            assert stored.state is JobState.COMPLETED
            assert stored.speed_realtime == pytest.approx(27.7)
            assert stored.decoder == "vaapi"
            assert stored.inference_device == "GPU"

    async def test_completion_without_diagnostics_keeps_what_the_heartbeat_wrote(self, db_session):
        # A telemetry-only job runs no model, so it has no device to report. Passing None
        # must leave the heartbeat's earlier values alone rather than blanking them.
        rec = Recording(
            rel_path="diag2.ts",
            filename="diag2.ts",
            size_bytes=1024,
            state=RecordingState.QUEUED,
        )
        db_session.add(rec)
        await db_session.flush()
        # Release the fixture session's write lock before another session writes, or the
        # two deadlock and the failure looks like a queue bug rather than a test one.
        await db_session.commit()
        recording_id = rec.id

        async with session_scope() as session:
            await queue.enqueue(session, recording_id)
        async with session_scope() as session:
            job = await queue.claim_next(session, "w1")
            assert job is not None
            job_id = job.id
            await queue.heartbeat(
                session, job_id, attempt_id=job.attempt_id, decoder="vaapi", progress=0.5
            )

        async with session_scope() as session:
            job = await session.get(ProcessingJob, job_id)
            await queue.complete(session, job, {"ok": True})

        async with session_scope() as session:
            stored = await session.get(ProcessingJob, job_id)
            assert stored.decoder == "vaapi"
            assert stored.inference_device is None


class TestTheWriteLockIsNotHeldAcrossAStage:
    """A job must not hold SQLite's write lock for its whole duration.

    `run_stages` marks the recording PROCESSING and flushes, which takes the write lock,
    and the worker holds that session across every stage. Without a commit in between, the
    lock is held through all of the ffmpeg decoding and inference — tens of seconds — while
    the second worker, the scheduler and the log sink block on their next write. Two
    workers become one, and any contention surfaces as "database is locked" rather than as
    a wait.
    """

    async def test_another_session_can_write_while_a_stage_runs(self, db_session):
        from app.pipeline import orchestrator

        rec = Recording(
            rel_path="lock.ts",
            filename="lock.ts",
            size_bytes=1024,
            state=RecordingState.QUEUED,
            duration_s=60.0,
        )
        db_session.add(rec)
        await db_session.flush()
        await db_session.commit()
        recording_id = rec.id

        observed: dict[str, object] = {}

        async def slow_stage(session, recording, *, progress=None):
            """Stands in for a real stage: reads first, then does long non-database work.

            The read is the point. Marking the stage RUNNING leaves the recording dirty,
            and the stage's first query autoflushes it -- taking the write lock before the
            long work rather than after it. A fake stage that never queries misses the bug
            entirely, which is exactly what this test used to do.
            """
            from app.db.models import Camera

            await session.execute(select(Camera).limit(1))
            try:
                async with session_scope() as other:
                    other.add(
                        Recording(
                            rel_path="written-during-stage.ts",
                            filename="written-during-stage.ts",
                            size_bytes=1,
                            state=RecordingState.DISCOVERED,
                        )
                    )
                    await other.flush()
                observed["wrote"] = True
            except Exception as exc:
                observed["error"] = f"{type(exc).__name__}: {exc}"
            from app.pipeline.orchestrator import StageResult

            return StageResult("metadata", True)

        async def noop_stage(session, recording, *, progress=None):
            from app.pipeline.orchestrator import StageResult

            return StageResult("summarise", True)

        # "metadata" stands in for a decode: expand_stages only accepts real stage names,
        # and an unknown one silently falls back to running the entire pipeline.
        original = dict(orchestrator.STAGES)
        try:
            orchestrator.STAGES["metadata"] = slow_stage
            orchestrator.STAGES["summarise"] = noop_stage
            async with session_scope() as session:
                recording = await session.get(Recording, recording_id)
                report = await asyncio.wait_for(
                    orchestrator.run_stages(session, recording, ["metadata"]),
                    timeout=20,
                )
            assert report.ok, report.error
        finally:
            orchestrator.STAGES.clear()
            orchestrator.STAGES.update(original)

        assert observed.get("wrote"), (
            "a second session could not write while a stage was running: the job is "
            f"holding the write lock across the whole stage. {observed.get('error')}"
        )


class TestPlateStageWriteLock:
    """The plates stage must not hold the write lock across its per-track loop.

    This was the surviving cause of "database is locked" after the orchestrator fix. The
    stage opened its write transaction with a ``DELETE FROM plate_observations`` and then
    ran an ffmpeg seek, a plate detector and an OCR pass *per tracked vehicle* — up to 410
    of them, about 150 seconds — before anything committed. Everything else that writes
    queued behind it, and the other worker's detection stage lost 150 seconds of finished
    GPU work on its first write after the busy timeout expired.

    Same shape as the orchestrator test above: run the stage for real, and try to write
    from an independent session while it is in the middle of its loop.
    """

    async def test_other_writers_are_not_blocked_during_the_track_loop(
        self, db_session, monkeypatch
    ):
        import numpy as np

        from app.db.models import StageState, TrackedObject
        from app.pipeline import stages

        recording = Recording(
            rel_path="plates_lock.ts",
            filename="plates_lock.ts",
            size_bytes=1024,
            state=RecordingState.PROCESSING,
            duration_s=60.0,
            width=1920,
            height=1080,
        )
        db_session.add(recording)
        await db_session.flush()
        for index in range(3):
            db_session.add(
                TrackedObject(
                    recording_id=recording.id,
                    track_key=index,
                    class_label="car",
                    confidence_max=0.9,
                    confidence_avg=0.8,
                    first_seen_offset_s=float(index),
                    last_seen_offset_s=float(index) + 1.0,
                    duration_s=1.0,
                    frame_count=10,
                    best_frame_offset_s=float(index),
                    best_bbox=[0.05, 0.05, 0.55, 0.55],
                )
            )
        await db_session.flush()
        await db_session.commit()
        recording_id = recording.id

        observed: dict[str, object] = {}
        seen_tracks = {"count": 0}

        class FakeDetector:
            async def detect(self, image, *, min_width_px=0):
                return []

        class FakeOCR:
            async def read(self, image):  # pragma: no cover - no boxes to read
                return "", 0.0

        async def fake_models():
            return FakeDetector(), FakeOCR()

        async def fake_iter_frames(path, **kwargs):
            """Stands in for the decode: the expensive, non-database part of the loop."""
            seen_tracks["count"] += 1
            observed.setdefault("decode_timeouts", []).append(kwargs.get("timeout"))
            observed.setdefault("frame_sizes", []).append(kwargs.get("frame_size"))
            if seen_tracks["count"] == 1:
                # Mid-loop, exactly where the 150 seconds of real work happen.
                try:
                    async with session_scope() as other:
                        other.add(
                            Recording(
                                rel_path="written-during-plates.ts",
                                filename="written-during-plates.ts",
                                size_bytes=1,
                                state=RecordingState.DISCOVERED,
                            )
                        )
                        await other.flush()
                    observed["wrote"] = True
                except Exception as exc:
                    observed["error"] = f"{type(exc).__name__}: {exc}"
            for offset in [0.0, 1.0, 2.0]:
                yield offset, np.zeros((200, 200, 3), dtype=np.uint8)

        monkeypatch.setattr(stages, "_shared_plate_models", fake_models)
        monkeypatch.setattr(stages, "iter_frames", fake_iter_frames)
        monkeypatch.setattr(stages, "resolve_footage_path", lambda *a, **k: "plates_lock.ts")

        async with session_scope() as session:
            rec = await session.get(Recording, recording_id)
            result = await asyncio.wait_for(stages.stage_plates(session, rec), timeout=30)

        assert result.ok, result.detail
        assert seen_tracks["count"] == 1, "plate source reads must share one chronological decode"
        assert observed["decode_timeouts"] == [stages._PLATE_FRAME_SEEK_TIMEOUT_S], (
            "a half-second plate seek inherited the fifteen-minute full-decode timeout; "
            "one bad GOP can hold VAAPI and stop every worker behind it"
        )
        assert observed["frame_sizes"] == [(1920, 1080)], (
            "the plates stage ignored geometry already stored by metadata and will run "
            "ffprobe once per vehicle against the network share"
        )
        assert observed.get("wrote"), (
            "a second session could not write while the plates stage was reading tracks: "
            "the stage is holding the write lock across its whole loop. "
            f"{observed.get('error')}"
        )
        # The stage still did its job.
        async with session_scope() as session:
            rec = await session.get(Recording, recording_id)
            assert rec.plate_state is StageState.DONE


class TestPlateStageReusesDetectionCrops:
    async def test_stored_vehicle_crops_avoid_ffmpeg_and_the_footage_mount(
        self, db_session, monkeypatch
    ):
        import numpy as np

        from app.db.models import TrackedObject
        from app.pipeline import stages

        recording = Recording(
            rel_path="stored_crop.ts",
            filename="stored_crop.ts",
            size_bytes=1024,
            state=RecordingState.PROCESSING,
            duration_s=60.0,
            width=1920,
            height=1080,
        )
        db_session.add(recording)
        await db_session.flush()
        db_session.add(
            TrackedObject(
                recording_id=recording.id,
                track_key=1,
                class_label="car",
                confidence_max=0.9,
                confidence_avg=0.8,
                first_seen_offset_s=1.0,
                last_seen_offset_s=2.0,
                duration_s=1.0,
                frame_count=5,
                best_frame_offset_s=1.0,
                best_bbox=[0.1, 0.2, 0.5, 0.7],
                crop_path="vehicles/00000001/0001.jpg",
            )
        )
        await db_session.flush()

        stored = np.full((120, 240, 3), 80, dtype=np.uint8)
        observed: dict[str, object] = {}

        class FakeDetector:
            async def detect(self, image, *, min_width_px=0):
                observed["image"] = image
                return []

        class FakeOCR:
            async def read(self, image):  # pragma: no cover - detector returns no boxes
                return "", 0.0

        async def fake_models():
            return FakeDetector(), FakeOCR()

        async def fake_load(path):
            observed["path"] = path
            return stored

        async def forbidden_decode(*args, **kwargs):
            raise AssertionError("stored crop unexpectedly fell back to FFmpeg")
            yield  # pragma: no cover - keeps this an async generator

        def forbidden_footage_path(*args, **kwargs):
            raise AssertionError("stored crop unexpectedly touched the NFS footage mount")

        monkeypatch.setattr(stages, "_shared_plate_models", fake_models)
        monkeypatch.setattr(stages, "_load_jpeg", fake_load)
        monkeypatch.setattr(stages, "iter_frames", forbidden_decode)
        monkeypatch.setattr(stages, "resolve_footage_path", forbidden_footage_path)

        result = await stages.stage_plates(db_session, recording)

        assert result.ok
        assert observed["path"] == "vehicles/00000001/0001.jpg"
        assert observed["image"] is stored
        assert result.stats["stored_vehicle_crops"] == 1
        assert result.stats["decoded_vehicle_frames"] == 0
        assert result.stats["missing_vehicle_frames"] == 0
