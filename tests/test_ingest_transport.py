"""The head-unit ingest: delta, transport and the staged commit.

No device and no ADB anywhere in here. The control channel is mocked, but the *transport*
is exercised for real over a loopback socket serving a genuine tar stream, because that is
the part with the interesting failure: the car pulls out of the driveway mid-file and the
question is what the footage directory looks like afterwards.

Why the transport is shaped the way it is, measured against the live unit: everything
routed through ``adbd`` capped at ~10 MB/s no matter how many parallel streams it was given
(``adb pull`` managed 4), while the TF card reads at 60 MB/s and the WiFi link is good for
~50. A plain socket carrying ``tar c | nc`` measured 34.3 MB/s. The unit has no battery, so
it is on the network only while the engine runs -- one to two minutes -- and that
difference is 1.2 GB per window against 4 GB.
"""

from __future__ import annotations

import asyncio
import io
import socket
import tarfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ingest import transport
from app.ingest.models import RemoteFile
from app.ingest.puller import commit, delta


def _tar_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _tar_member_bytes(files: list[tuple[str, bytes]]) -> bytes:
    """Build a stream which can intentionally contain duplicate member names."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, payload in files:
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class FakeProcess:
    """Stands in for the `adb shell` child that carries the listener."""

    def __init__(self, *, dies_on_kill: bool = True) -> None:
        self.pid = 4321
        self.returncode: int | None = None
        self.killed = False
        self._dies_on_kill = dies_on_kill

    def kill(self) -> None:
        self.killed = True
        if self._dies_on_kill:
            self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            await asyncio.sleep(3600)
        return self.returncode or 0


async def _settle() -> None:
    """Let the run's fire-and-forget side effects finish.

    Reporting and the head unit's screen are deliberately not awaited by the transfer, so a
    test that wants to see them has to say so rather than race them.
    """
    from app.ingest import puller

    pending = list(puller._side_tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _serve(payload: bytes, *, truncate_at: int | None = None) -> int:
    """Serve *payload* once on a loopback port, like the unit's `nc -l`. Returns the port."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def run() -> None:
        with listener:
            conn, _ = listener.accept()
            with conn:
                data = payload if truncate_at is None else payload[:truncate_at]
                try:
                    conn.sendall(data)
                except OSError:
                    pass

    threading.Thread(target=run, daemon=True).start()
    return port


class TestTheDelta:
    """Size-based, never checksummed: a truncated arrival re-fetches itself next window."""

    def test_missing_and_wrong_sized_files_are_fetched(self, tmp_path):
        (tmp_path / "20260812120000_camera_0.ts").write_bytes(b"x" * 100)
        (tmp_path / "20260812120100_camera_0.ts").write_bytes(b"x" * 50)  # truncated locally

        remote = [
            RemoteFile("20260812120000_camera_0.ts", 100, 0),  # already have it, same size
            RemoteFile("20260812120100_camera_0.ts", 100, 0),  # short locally -> refetch
            RemoteFile("20260812120200_camera_0.ts", 100, 0),  # absent locally
        ]
        plan = delta(remote, tmp_path, skip_active_s=15, camera="both")

        assert [item.name for item in plan.files] == [
            "20260812120100_camera_0.ts",
            "20260812120200_camera_0.ts",
        ]
        assert plan.bytes == 200
        assert plan.backlog_files == 2

    def test_one_metadata_lookup_checks_both_type_and_size(self, tmp_path, monkeypatch):
        regular = tmp_path / "20260812120000_camera_0.ts"
        directory = tmp_path / "20260812120100_camera_0.ts"
        regular.write_bytes(b"clip")
        directory.mkdir()
        paths = [regular, directory]
        remote = [RemoteFile(path.name, path.stat().st_size, 0) for path in paths]

        original_stat = Path.stat
        looked_up = []

        def counted_stat(path, *args, **kwargs):
            looked_up.append(path)
            return original_stat(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", counted_stat)
            patch.setattr(Path, "is_file", lambda path: pytest.fail("separate file-type lookup"))
            plan = delta(remote, tmp_path, skip_active_s=15, camera="both")

        assert looked_up == paths
        assert plan.duplicate_candidates == [remote[0]]
        assert plan.files == [remote[1]]

    def test_the_guard_is_judged_on_the_units_own_clock(self, tmp_path):
        """The mtimes come from the head unit; comparing them to this machine's clock
        measures the drift between two computers rather than the age of a file.

        The unit has no battery and a hand-set clock, so drift is ordinary -- and at
        fifteen seconds of it the active-segment guard stops firing entirely, which means
        the one file that must never be copied, the segment open in the recorder, is
        copied every single window.
        """
        unit_now = 1_000_000.0
        remote = [
            # Written one second ago *by the unit's clock*: still open in the recorder.
            RemoteFile("20260812120000_camera_0.ts", 100, int(unit_now) - 1),
        ]

        # This machine's clock happens to be two minutes ahead of the unit's.
        with_container_clock = delta(
            remote, tmp_path, skip_active_s=15, camera="both", now=unit_now + 120
        )
        with_unit_clock = delta(remote, tmp_path, skip_active_s=15, camera="both", now=unit_now)

        assert [i.name for i in with_container_clock.files] == ["20260812120000_camera_0.ts"], (
            "this is the bug: a two-minute clock difference defeats the guard"
        )
        assert with_unit_clock.files == [], "the unit's own clock sees the file is open"
        assert with_unit_clock.active_skipped == 1

    def test_the_segment_still_being_recorded_is_left_alone(self, tmp_path):
        """Both lenses write continuously; the newest file of each is open in the recorder.

        Copying it produces a short file that looks complete, and the size-based delta
        would then consider it done.
        """
        now = int(time.time())
        remote = [
            RemoteFile("20260812120000_camera_0.ts", 100, now - 600),
            RemoteFile("20260812120100_camera_0.ts", 100, now - 2),  # being written now
        ]
        plan = delta(remote, tmp_path, skip_active_s=15, camera="both")

        assert [item.name for item in plan.files] == ["20260812120000_camera_0.ts"]
        assert plan.active_skipped == 1

    def test_the_copy_order_can_be_reversed_so_a_big_backlog_does_not_starve(self, tmp_path):
        """Oldest-first is only right while the backlog fits in a window.

        Once it does not, every window goes on the oldest recordings and today's drive is
        never reached at all.
        """
        remote = [
            RemoteFile("20260812120000_camera_0.ts", 100, 0),
            RemoteFile("20260812130000_camera_0.ts", 100, 0),
            RemoteFile("20260812140000_camera_0.ts", 100, 0),
        ]
        names = sorted(item.name for item in remote)

        oldest = delta(remote, tmp_path, skip_active_s=15, camera="both")
        newest = delta(remote, tmp_path, skip_active_s=15, camera="both", newest_first=True)

        assert [item.name for item in oldest.files] == names
        assert [item.name for item in newest.files] == list(reversed(names))

    def test_the_camera_filter_still_counts_the_backlog(self, tmp_path):
        """Filtering changes what is fetched, not what is known to be outstanding."""
        remote = [
            RemoteFile("20260812120000_camera_0.ts", 100, 0),
            RemoteFile("20260812120000_camera_1.ts", 100, 0),
        ]
        plan = delta(remote, tmp_path, skip_active_s=15, camera="camera_0")

        assert [item.name for item in plan.files] == ["20260812120000_camera_0.ts"]
        assert plan.backlog_files == 2, "the interior lens is still sitting on the card"


class TestFittingThePlanToFreeSpace:
    """The footage volume is this server's, and filling it to the last byte takes the
    database and the playback cache down with it. The plan is cut to what fits above a
    reserve, in the plan's own order, and the rest stays on the card as backlog."""

    def _files(self, *sizes):
        return [
            RemoteFile(f"2026081212{i:02d}00_camera_0.ts", size, 0) for i, size in enumerate(sizes)
        ]

    def test_a_plan_that_fits_is_returned_untouched(self):
        from app.ingest.puller import fit_to_free_space

        files = self._files(100, 100, 100)
        fit = fit_to_free_space(files, free_bytes=1_000, reserve_bytes=500)

        assert fit.fits == files
        assert fit.deferred == []
        assert fit.nothing_fits is False

    def test_the_cut_is_made_in_plan_order_not_by_size(self):
        """Oldest-first and newest-first are policies the operator chose; skipping a big
        file to squeeze a small later one in would quietly undo them."""
        from app.ingest.puller import fit_to_free_space

        files = self._files(100, 400, 50, 50)
        fit = fit_to_free_space(files, free_bytes=800, reserve_bytes=500)

        assert [item.size for item in fit.fits] == [100]
        assert [item.size for item in fit.deferred] == [400, 50, 50]
        assert fit.deferred_bytes == 500
        assert fit.nothing_fits is False

    def test_nothing_fitting_is_distinguishable_from_an_empty_plan(self):
        from app.ingest.puller import fit_to_free_space

        fit = fit_to_free_space(self._files(100), free_bytes=550, reserve_bytes=500)
        assert fit.fits == [] and fit.nothing_fits is True

        empty = fit_to_free_space([], free_bytes=0, reserve_bytes=500)
        assert empty.nothing_fits is False, "an empty plan is idle, not full"

    def test_a_zero_reserve_switches_the_check_off(self):
        from app.ingest.puller import fit_to_free_space

        files = self._files(100, 100)
        fit = fit_to_free_space(files, free_bytes=0, reserve_bytes=0)

        assert fit.fits == files
        assert fit.deferred == []


@pytest.mark.usefixtures("app_config")
class TestTheStagedCommit:
    """Nothing reaches the footage directory until it is byte-complete."""

    def test_only_whole_files_are_published(self, tmp_path):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (staging / "whole.ts").write_bytes(b"x" * 100)
        (staging / "short.ts").write_bytes(b"x" * 40)  # the window closed mid-file

        committed = commit(staging, footage, {"whole.ts": 100, "short.ts": 100})

        assert committed == ["whole.ts"]
        assert (footage / "whole.ts").exists()
        assert not (footage / "short.ts").exists(), "a truncated recording was published"
        assert not (staging / "short.ts").exists(), "the truncated file was left to rot"
        assert list(staging.iterdir()) == []

    def test_an_unexpected_file_is_never_published(self, tmp_path):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (staging / "surprise.ts").write_bytes(b"x" * 10)

        assert commit(staging, footage, {}) == []
        assert not (footage / "surprise.ts").exists()

    def test_an_unmounted_share_commits_nothing(self, tmp_path):
        """The mount point inside the container is an ordinary empty directory.

        Creating it would write a whole card into the container's writable layer, report
        success, and -- with delete-after-verify on -- then erase the originals.
        """
        staging, footage = tmp_path / "staging", tmp_path / "not-mounted"
        staging.mkdir()
        (staging / "clip.ts").write_bytes(b"x" * 100)

        assert commit(staging, footage, {"clip.ts": 100}) == []
        assert not footage.exists(), "the footage root was created behind a missing mount"
        assert (staging / "clip.ts").exists(), "the only copy was thrown away"

    def test_a_complete_recording_already_in_the_library_is_not_replaced(self, tmp_path):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (footage / "clip.ts").write_bytes(b"original" * 20)
        (staging / "clip.ts").write_bytes(b"x" * 160)

        assert commit(staging, footage, {"clip.ts": 160}) == []
        assert (footage / "clip.ts").read_bytes() == b"original" * 20
        assert (staging / ".conflicts" / "clip.ts").read_bytes() == b"x" * 160

        # A later chunk's commit must not delete the preserved conflicting arrival.
        (staging / "next.ts").write_bytes(b"next")
        assert commit(staging, footage, {"next.ts": 4}) == ["next.ts"]
        assert (staging / ".conflicts" / "clip.ts").read_bytes() == b"x" * 160

    def test_an_identical_same_size_collision_can_be_safely_reclaimed(self, tmp_path):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        body = b"the same bytes" * 20
        (footage / "clip.ts").write_bytes(body)
        (staging / "clip.ts").write_bytes(body)

        assert commit(staging, footage, {"clip.ts": len(body)}) == ["clip.ts"]
        assert not (staging / "clip.ts").exists()

    def test_a_directory_sync_failure_never_reports_the_copy_committed(self, tmp_path, monkeypatch):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (staging / "clip.ts").write_bytes(b"x" * 100)

        def failed_sync(path):
            raise OSError("storage I/O error")

        monkeypatch.setattr("app.ingest.puller._sync_directory", failed_sync)

        assert commit(staging, footage, {"clip.ts": 100}) == []

    def test_an_existing_copy_must_be_durable_before_it_is_reclaimable(self, tmp_path, monkeypatch):
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        body = b"identical" * 20
        (staging / "clip.ts").write_bytes(body)
        (footage / "clip.ts").write_bytes(body)

        def failed_sync(path):
            raise OSError("storage I/O error")

        monkeypatch.setattr("app.ingest.puller._sync_file_and_parent", failed_sync)

        assert commit(staging, footage, {"clip.ts": len(body)}) == []
        assert (staging / "clip.ts").exists()

    def test_a_truncated_local_copy_is_completed(self, tmp_path):
        """This is what the size-based delta is for, so it must still work."""
        staging, footage = tmp_path / "staging", tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (footage / "clip.ts").write_bytes(b"x" * 40)  # a window that closed early
        (staging / "clip.ts").write_bytes(b"x" * 40 + b"y" * 60)

        assert commit(staging, footage, {"clip.ts": 100}) == ["clip.ts"]
        assert (footage / "clip.ts").read_bytes() == b"x" * 40 + b"y" * 60


class TestTheTransport:
    async def test_retry_cannot_truncate_an_interrupted_protected_publication(self, tmp_path):
        staged = tmp_path / "clip.ts"
        preserved = tmp_path / "incident.original"
        preserved.write_bytes(b"protected")
        staged.hardlink_to(preserved)
        payload = _tar_bytes({"clip.ts": b"new content"})
        result = transport.receive("127.0.0.1", _serve(payload), tmp_path)
        assert not result.complete and not result.files
        assert preserved.read_bytes() == b"protected"

        staged.unlink()
        staged.write_bytes(b"partial transfer")
        result = transport.receive("127.0.0.1", _serve(payload), tmp_path)
        assert result.complete and staged.read_bytes() == b"new content"
        assert preserved.read_bytes() == b"protected"

    async def test_a_complete_stream_lands_every_file(self, tmp_path):
        payload = {f"2026081212{i:02d}00_camera_0.ts": bytes([i]) * 4096 for i in range(5)}
        port = _serve(_tar_bytes(payload))

        seen: list[str] = []
        result = transport.receive("127.0.0.1", port, tmp_path, on_file_done=seen.append)

        assert result.complete
        assert sorted(result.files) == sorted(payload)
        assert sorted(seen) == sorted(payload)
        assert result.bytes_received > 0
        for name, body in payload.items():
            assert (tmp_path / name).read_bytes() == body

    async def test_a_window_that_closes_mid_file_keeps_what_arrived(self, tmp_path):
        """The normal ending, not an error: the engine stopped and the unit went away."""
        payload = {f"2026081212{i:02d}00_camera_0.ts": bytes([i]) * 8192 for i in range(6)}
        blob = _tar_bytes(payload)
        port = _serve(blob, truncate_at=len(blob) // 3)

        result = transport.receive("127.0.0.1", port, tmp_path)

        assert not result.complete
        assert result.error, "an interrupted transfer should say why it stopped"
        assert 0 < len(result.files) < len(payload)
        # Everything it *claims* to have finished really is whole; commit() checks sizes
        # again anyway, which is what keeps a partial tail out of the library.
        for name in result.files:
            assert (tmp_path / name).read_bytes() == payload[name]

    async def test_cancellation_stops_the_transfer(self, tmp_path):
        payload = {f"2026081212{i:02d}00_camera_0.ts": bytes([i]) * 65536 for i in range(20)}
        port = _serve(_tar_bytes(payload))

        cancel = threading.Event()
        cancel.set()  # already cancelled: the first read must refuse

        result = transport.receive("127.0.0.1", port, tmp_path, cancel=cancel)

        assert not result.complete
        assert result.files == []
        assert "cancel" in (result.error or "").lower()

    async def test_a_refused_connection_is_reported_not_raised(self, tmp_path, monkeypatch):
        monkeypatch.setattr(transport, "CONNECT_RETRY_S", 0.2)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()

        result = transport.receive("127.0.0.1", port, tmp_path)

        assert not result.complete
        assert result.error
        assert result.files == []

    async def test_a_member_with_a_path_is_refused(self, tmp_path):
        """The unit is asked for a flat list of its own recordings and nothing else."""
        port = _serve(_tar_bytes({"../../etc/passwd": b"nope", "good.ts": b"yes"}))

        result = transport.receive("127.0.0.1", port, tmp_path)

        assert result.files == []
        assert "unsafe member path" in (result.error or "")
        assert not (tmp_path.parent / "passwd").exists()
        assert not (Path("/etc") / "passwd").is_symlink()

    async def test_non_file_member_aborts_without_streaming_its_payload(self, tmp_path):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            member = tarfile.TarInfo("unexpected-link")
            member.type = tarfile.SYMTYPE
            member.linkname = "elsewhere"
            archive.addfile(member)
        port = _serve(buffer.getvalue())

        result = transport.receive("127.0.0.1", port, tmp_path)

        assert result.files == []
        assert "unsupported member type" in (result.error or "")
        assert list(tmp_path.iterdir()) == []

    def test_counting_reader_aborts_continuous_raw_bytes_at_stream_ceiling(self):
        class Continuous:
            def read(self, size):
                return b"x" * size

            def close(self):
                return None

        reader = transport._CountingReader(Continuous(), None, None, 2048)

        assert len(reader.read(1024)) == 1024
        assert len(reader.read(1024)) == 1024
        with pytest.raises(transport.UnsafeArchiveError, match="raw archive stream"):
            reader.read(1)

    @pytest.mark.parametrize(
        ("payload", "expected", "member_limit", "total_limit", "error"),
        [
            (
                [("surprise.ts", b"x" * 8), ("good.ts", b"yes")],
                {"good.ts": 3},
                1024,
                1024,
                "unrequested",
            ),
            (
                [("good.ts", b"larger-than-inventory")],
                {"good.ts": 3},
                1024,
                1024,
                "inventoried size",
            ),
            (
                [("good.ts", b"one"), ("good.ts", b"two")],
                {"good.ts": 3},
                1024,
                1024,
                "repeats",
            ),
            (
                [("large.ts", b"1234")],
                {"large.ts"},
                3,
                1024,
                "member large.ts exceeds",
            ),
            (
                [("one.ts", b"123"), ("two.ts", b"456")],
                {"one.ts", "two.ts"},
                1024,
                5,
                "total byte limit",
            ),
        ],
    )
    async def test_hostile_archive_is_bounded_before_member_write(
        self,
        tmp_path,
        payload,
        expected,
        member_limit,
        total_limit,
        error,
    ):
        port = _serve(_tar_member_bytes(payload))

        result = transport.receive(
            "127.0.0.1",
            port,
            tmp_path,
            expected=expected,
            max_member_bytes=member_limit,
            max_total_bytes=total_limit,
        )

        assert not result.complete
        assert error in (result.error or "")
        if error in {"unrequested", "inventoried size", "member large.ts exceeds"}:
            assert list(tmp_path.iterdir()) == []
        assert "two.ts" not in result.files


class TestSingleFlight:
    async def test_a_second_pull_cannot_start_on_top_of_the_first(self):
        """The poll fires every few seconds while the unit sits on the network."""
        from app.ingest.models import RunResult, RunState
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        assert status.try_begin()
        assert not status.try_begin(), "two pullers would extract into the same staging dir"

        status.finish(RunResult(state=RunState.OK, files=1, bytes=1, seconds=1.0))
        assert status.try_begin()

    async def test_cancel_only_applies_while_running(self):
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        assert not status.cancel()
        assert status.try_begin()
        assert status.cancel()
        assert status.cancel_event.is_set()


class TestTheStatusSnapshot:
    """One snapshot feeds the API, the UI and the webhook."""

    def test_it_carries_everything_the_sensor_needs(self):
        from app.ingest.models import DeltaPlan
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        status.try_begin()
        status.plan(
            DeltaPlan(
                files=[RemoteFile("a.ts", 1000, 0), RemoteFile("b.ts", 2000, 0)],
                backlog_files=2,
                backlog_bytes=3000,
            )
        )
        status.add_bytes(1000)
        status.file_done("a.ts")

        snapshot = status.snapshot()
        for key in (
            "state",
            "unit_online",
            "files_total",
            "files_done",
            "bytes_total",
            "bytes_done",
            "throughput_mbs",
            "current_file",
            "backlog_files",
            "backlog_bytes",
            "backlog_known",
            "recorder_health",
            "recorder_health_ok",
            "last_success_ts",
            "last_error",
        ):
            assert key in snapshot, f"external status clients read {key}"
        assert snapshot["files_total"] == 2
        assert snapshot["files_done"] == 1
        assert snapshot["bytes_total"] == 3000
        assert snapshot["bytes_done"] == 1000
        assert snapshot["backlog_known"] is True

    def test_backlog_is_unknown_until_this_run_lists_the_card(self):
        from app.ingest.models import DeltaPlan, RunResult, RunState
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        assert status.snapshot()["backlog_known"] is False

        assert status.try_begin()
        assert status.snapshot()["backlog_known"] is False
        status.plan(DeltaPlan(files=[], backlog_files=0, backlog_bytes=0))
        assert status.snapshot()["backlog_known"] is True

        status.finish(RunResult(state=RunState.IDLE))
        assert status.try_begin()
        assert status.snapshot()["backlog_known"] is False


class TestStatusStartupHydration:
    async def test_latest_nonempty_success_survives_a_process_restart(self, db_session):
        from datetime import UTC, datetime, timedelta

        from app.db.models import IngestRun
        from app.ingest.status import get_status, hydrate_last_success, reset_status_for_tests

        now = datetime.now(UTC)
        selected = now - timedelta(hours=2)
        db_session.add_all(
            [
                IngestRun(
                    started_at=now - timedelta(hours=4),
                    finished_at=now - timedelta(hours=3),
                    state="ok",
                    files_transferred=2,
                ),
                IngestRun(
                    started_at=selected - timedelta(minutes=1),
                    finished_at=selected,
                    state="ok",
                    files_transferred=1,
                ),
                # Newer rows that did not copy a file are not a last-copy event.
                IngestRun(
                    started_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(hours=1),
                    state="ok",
                    files_transferred=0,
                ),
                IngestRun(
                    started_at=now - timedelta(minutes=30),
                    finished_at=now - timedelta(minutes=30),
                    state="error",
                    files_transferred=3,
                ),
                IngestRun(
                    started_at=now - timedelta(minutes=10),
                    finished_at=None,
                    state="ok",
                    files_transferred=4,
                ),
            ]
        )
        await db_session.commit()
        reset_status_for_tests()

        observed = await hydrate_last_success(db_session)

        assert observed == selected
        assert get_status().snapshot()["last_success_ts"] == selected.isoformat()

    async def test_no_durable_success_clears_an_unhydrated_value(self, db_session):
        from datetime import UTC, datetime

        from app.ingest.status import get_status, hydrate_last_success, reset_status_for_tests

        reset_status_for_tests()
        get_status().set_last_success(datetime.now(UTC))

        assert await hydrate_last_success(db_session) is None
        assert get_status().snapshot()["last_success_ts"] is None


class TestTheAdbControlChannel:
    def test_the_source_probe_prefers_the_stable_symlink(self):
        """The volume id changes at every reformat; the symlink does not."""
        from app.ingest.adb import SOURCE_PROBE

        assert SOURCE_PROBE.index("/storage/Tfcard/DCIM/Video") < SOURCE_PROBE.index("/storage/*")

    async def test_the_inventory_parses_stat_output(self, monkeypatch):
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            assert "stat -c" in command
            return "104857600|20260812120000_camera_0.ts|1786000000\nrubbish\n"

        monkeypatch.setattr(adb, "shell", fake_shell)
        files = await adb.inventory("unit:5555", "/storage/Tfcard/DCIM/Video")

        assert len(files) == 1
        # Tagged with where it came from: the card keeps ordinary segments and locked ones
        # in different directories, and every later step -- the tar, the rm -- is rooted at
        # a directory rather than given a path.
        assert files[0] == RemoteFile(
            "20260812120000_camera_0.ts",
            104857600,
            1786000000,
            "/storage/Tfcard/DCIM/Video",
        )

    async def test_the_card_is_listed_with_one_process_not_one_per_file(self, monkeypatch):
        """A full card is ~140 recordings, and this runs inside the driveway window.

        The loop this replaced spawned a `stat` per recording on a SoC that is not quick
        at spawning anything.
        """
        from app.ingest import adb

        captured: list[str] = []

        async def fake_shell(address, command, **kwargs):
            captured.append(command)
            return ""

        monkeypatch.setattr(adb, "shell", fake_shell)
        await adb.inventory("unit:5555", "/src")

        assert "for f in" not in captured[0], "the per-file loop is back"
        assert captured[0].count("stat -c") == 1
        assert captured[0].rstrip().endswith("exit 0"), "an empty card must not fail the call"

    async def test_the_listener_is_launched_without_waiting_for_adb(self, monkeypatch):
        """`adb shell` does not return for this, and waiting for it is what broke.

        Measured against the live head unit: the call had not returned after twenty
        seconds, while a connection to port 9000 was answered immediately with a valid tar
        header naming the first file. The listener was up and serving the whole time; only
        the local wait was stuck, and the run aborted around a transfer that was ready to
        go. So nothing is backgrounded remotely and nothing is awaited locally -- the adb
        session becomes the listener's lifetime.
        """
        from app.ingest import adb

        captured: list[list[str]] = []

        async def fake_spawn(*args, **kwargs):
            captured.append(list(args))
            return FakeProcess()

        async def forbidden_shell(address, command, **kwargs):
            raise AssertionError("the listener must not be launched through a waited call")

        monkeypatch.setattr(adb.asyncio, "create_subprocess_exec", fake_spawn)
        monkeypatch.setattr(adb, "shell", forbidden_shell)
        monkeypatch.setattr(adb, "adb_path", lambda: "adb")

        proc = await adb.launch_listener(
            "unit:5555", "/src", ["a.ts", "b.ts"], port=9000, timeout_s=180
        )

        assert proc is not None, "the caller needs the handle to end the session afterwards"
        argv = captured[0]
        assert argv[:4] == ["adb", "-s", "unit:5555", "shell"]
        command = argv[4]
        assert "tar c a.ts b.ts" in command
        assert "nc -l -p 9000 -w 180" in command
        assert "timeout 180" not in command
        # Nothing backgrounded remotely: that is exactly what adb would not return from.
        assert not command.rstrip().endswith("&")
        assert "setsid" not in command

    async def test_the_listener_session_is_ended_after_the_stream(self):
        """The adb session is the listener's lifetime, so it has to be closed explicitly."""
        from app.ingest import adb

        proc = FakeProcess(dies_on_kill=True)
        was_serving = await adb.stop_listener(proc)

        assert proc.killed
        assert proc.returncode is not None
        assert was_serving, "a session we had to kill means the unit was still serving"

    async def test_a_listener_that_died_on_its_own_is_reported_as_such(self):
        """Which side stopped first is the difference between a fault and a normal ending.

        Still serving when we stopped reading = the car pulled away. Already gone = the
        unit gave up, and that is somebody's problem.
        """
        from app.ingest import adb

        proc = FakeProcess()
        proc.returncode = 1  # `tar` failed, or the remote `timeout` fired

        assert await adb.stop_listener(proc) is False
        assert not proc.killed, "an exited session must not be killed again"

    async def test_a_stale_listener_is_cleared_first(self, monkeypatch):
        """An orphan is serving a *previous* run's file list, not this one's."""
        from app.ingest import adb

        captured: list[str] = []

        async def fake_shell(address, command, **kwargs):
            captured.append(command)
            return ""

        monkeypatch.setattr(adb, "shell", fake_shell)
        await adb.clear_listener("unit:5555")

        assert "pidof nc" in captured[0]
        assert captured[0].rstrip().endswith("exit 0"), "an empty pidof must not fail the call"

    @pytest.mark.parametrize(
        "hostile",
        ["a b.ts", "*.ts", "'; rm -rf /; '", "../../etc/passwd", "a$(id).ts", "a'b.ts"],
    )
    async def test_a_hostile_card_filename_never_reaches_a_shell(self, monkeypatch, hostile):
        """Card contents are whatever happens to be on a removable card.

        Unquoted and unchecked, one odd filename turns `rm -f` into a broad delete and a
        `*` into "erase the card".
        """
        from app.ingest import adb

        async def fail(*args, **kwargs):
            raise AssertionError(f"{hostile!r} was put into a shell command")

        monkeypatch.setattr(adb, "shell", fail)

        with pytest.raises(adb.AdbError):
            await adb.launch_listener("u:5555", "/src", [hostile], port=9000, timeout_s=60)
        with pytest.raises(adb.AdbError):
            await adb.delete("u:5555", "/src", [hostile])
        with pytest.raises(adb.AdbError):
            await adb.delete_if_unchanged("u:5555", "/src", [RemoteFile(hostile, 1, 2)])

    async def test_an_empty_card_is_not_a_control_failure(self, monkeypatch):
        """Once delete-after-verify is on, an empty card is the steady state.

        The inventory loop's last statement fails when the glob matches nothing, so
        without the explicit `exit 0` every run after the first would have reported a
        control-channel failure instead of "nothing to do".
        """
        from app.ingest import adb

        captured: list[str] = []

        async def fake_shell(address, command, **kwargs):
            captured.append(command)
            return ""

        monkeypatch.setattr(adb, "shell", fake_shell)
        assert await adb.inventory("u:5555", "/src") == []
        assert captured[0].rstrip().endswith("exit 0")

    async def test_an_unlocatable_card_is_its_own_failure(self, monkeypatch):
        """ "The card is missing" and "the car is not here" need different answers."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            return ""

        async def fake_state(address):
            from app.ingest.models import UnitState

            return UnitState.DEVICE

        monkeypatch.setattr(adb, "shell", fake_shell)
        monkeypatch.setattr(adb, "state", fake_state)
        monkeypatch.setattr(adb, "probe_shell", lambda address: asyncio.sleep(0, result=True))
        monkeypatch.setattr(adb, "reconnect", lambda address: asyncio.sleep(0))

        info = await adb.describe("u:5555")

        assert info.online
        assert info.source is None
        assert info.card_error, "the operator would have been told the unit was offline"

    async def test_no_listener_is_launched_for_an_empty_plan(self, monkeypatch):
        from app.ingest import adb

        async def fail(*args, **kwargs):
            raise AssertionError("a listener was started with nothing to send")

        monkeypatch.setattr(adb, "shell", fail)
        await adb.launch_listener("unit:5555", "/src", [], port=9000, timeout_s=180)


class TestThePresenceProbe:
    """The tick that runs all day. It has to be cheap, and it has to be right about absence."""

    async def test_an_open_port_is_seen(self):
        from app.ingest import adb

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        try:
            assert await adb.is_listening(f"127.0.0.1:{listener.getsockname()[1]}")
        finally:
            listener.close()

    async def test_a_closed_port_reads_as_the_car_being_out(self, monkeypatch):
        from app.ingest import adb

        monkeypatch.setattr(adb, "PRESENCE_TIMEOUT_S", 0.3)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.close()

        assert not await adb.is_listening(f"127.0.0.1:{port}")

    @pytest.mark.parametrize("address", ["", "   ", ":5555"])
    async def test_an_unconfigured_address_never_connects_to_ourselves(self, address):
        """An empty host is not localhost, whatever asyncio would otherwise make of it."""
        from app.ingest import adb

        assert not await adb.is_listening(address)

    async def test_it_spawns_nothing(self, monkeypatch):
        """The entire point: the car is absent for all but a few minutes of the day.

        This used to be three `adb` process spawns per tick, which is what kept the
        interval long enough to lose a meaningful slice of the window to it.
        """
        from app.ingest import adb

        async def forbidden(*args, **kwargs):
            raise AssertionError("the cheap presence check spawned a subprocess")

        monkeypatch.setattr(adb.asyncio, "create_subprocess_exec", forbidden)
        monkeypatch.setattr(adb, "PRESENCE_TIMEOUT_S", 0.3)

        await adb.is_listening("127.0.0.1:1")


class TestTheUnitDisplay:
    """Putting the Backup page on the head unit's own screen while a transfer runs.

    The only way to show a real progress bar on the car without installing anything: AOSP's
    `cmd notification post` has no setProgress, no setOngoing and no setOnlyAlertOnce, so a
    notification could only ever be text that re-alerts on every update.
    """

    @pytest.mark.parametrize(
        "hostile",
        [
            "http://h:8098/b'; rm -rf /storage/Tfcard; echo '",
            "http://h:8098/$(reboot)",
            "http://h:8098/`id`",
            "http://h:8098/a b",
            "http://h:8098/x\nam force-stop com.example",
            "http://h:8098/x; reboot",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "",
            "http://" + "a" * 400,
        ],
    )
    def test_only_a_plain_web_address_is_accepted(self, hostile):
        from app.ingest.adb import is_safe_url

        assert not is_safe_url(hostile)

    @pytest.mark.parametrize(
        "good",
        [
            "http://192.168.1.10:8098/backup",
            "https://dashcam.example.com/backup",
            "http://nas:8098/backup?tab=history",
            "http://nas:8098",
        ],
    )
    def test_an_ordinary_lan_address_is_allowed(self, good):
        from app.ingest.adb import is_safe_url

        assert is_safe_url(good)

    async def test_a_refused_url_never_reaches_a_shell(self, monkeypatch):
        from app.ingest import adb

        async def fail(*args, **kwargs):
            raise AssertionError("a URL that is not a plain web address reached a shell")

        monkeypatch.setattr(adb, "shell", fail)
        await adb.show_url("u:5555", "http://h/'; reboot; echo '")

    async def test_a_unit_with_no_browser_is_not_a_transfer_failure(self, monkeypatch):
        """`am` reports this on stdout with a zero exit status, so it is easy to miss."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            assert "am start -a android.intent.action.VIEW" in command
            return "Error: Activity not started, unable to resolve Intent"

        monkeypatch.setattr(adb, "shell", fake_shell)
        await adb.show_url("u:5555", "http://nas:8098/backup")

    async def test_a_control_channel_failure_is_swallowed(self, monkeypatch):
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            raise adb.AdbError("device offline")

        monkeypatch.setattr(adb, "shell", fake_shell)
        await adb.show_url("u:5555", "http://nas:8098/backup")

    async def test_it_reuses_one_tab_instead_of_opening_a_new_one_each_window(self, monkeypatch):
        """Without this the car ends up with a tab per transfer, on a screen nobody tidies.

        Measured against the live unit: three intents produced three tabs without the
        application id and exactly one with it, and re-firing the same URL reloaded that
        tab rather than only focusing it — so this is the refresh as well as the fix.
        """
        from app.ingest import adb

        captured: list[str] = []

        async def fake_shell(address, command, **kwargs):
            captured.append(command)
            return "Starting: Intent { ... }"

        monkeypatch.setattr(adb, "shell", fake_shell)
        await adb.show_url("u:5555", "http://nas:8098/backup")

        assert f"--es {adb.BROWSER_APPLICATION_ID_EXTRA} '{adb.APPLICATION_ID}'" in captured[0]

    async def test_chrome_foreground_check_requires_the_visible_activity(self, monkeypatch):
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            assert "dumpsys activity activities" in command
            return (
                "    topResumedActivity=ActivityRecord{a174746 u0 "
                "com.android.chrome/org.chromium.chrome.browser.ChromeTabbedActivity t114 d0}\n"
                "  mFocusedApp=ActivityRecord{a174746 u0 "
                "com.android.chrome/org.chromium.chrome.browser.ChromeTabbedActivity t114 d0}"
            )

        monkeypatch.setattr(adb, "shell", fake_shell)
        assert await adb.chrome_is_foreground("u:5555")

    async def test_chrome_foreground_check_ignores_a_focused_overlay_window(self, monkeypatch):
        """With CarPlay connected the vendor app keeps a floating window that holds *window*
        focus while our page is the resumed activity. The old window-focus check said "not
        visible" and the display path reloaded the page on every tick."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            return (
                "    topResumedActivity=ActivityRecord{a174746 u0 "
                "com.android.chrome/org.chromium.chrome.browser.ChromeTabbedActivity t114 d0}\n"
                "  mFocusedApp=ActivityRecord{8553841 u0 "
                "com.zjinnova.zlink/com.zjinnova.android.zlink.features.main.MainActivity t122 d0}"
            )

        monkeypatch.setattr(adb, "shell", fake_shell)
        assert await adb.chrome_is_foreground("u:5555")

    async def test_chrome_foreground_check_does_not_trust_a_successful_intent(self, monkeypatch):
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            return (
                "    topResumedActivity=ActivityRecord{8553841 u0 "
                "com.zjinnova.zlink/com.zjinnova.android.zlink.features.main.MainActivity t122 d0}\n"
                "  mFocusedApp=ActivityRecord{8553841 u0 "
                "com.zjinnova.zlink/com.zjinnova.android.zlink.features.main.MainActivity t122 d0}"
            )

        monkeypatch.setattr(adb, "shell", fake_shell)
        assert not await adb.chrome_is_foreground("u:5555")

    def test_the_application_id_carries_nothing_into_the_shell(self):
        """It is interpolated into a command, so it may not contain anything a shell reads."""
        import re

        from app.ingest import adb

        assert re.fullmatch(r"[A-Za-z0-9._-]+", adb.APPLICATION_ID)
        assert re.fullmatch(r"[A-Za-z0-9._-]+", adb.BROWSER_APPLICATION_ID_EXTRA)


class TestTheAppsOwnAddress:
    """Learned from the browser, because a bridged container cannot know it.

    The addresses on this app's own interfaces are the container's; the one that reaches it
    is the host's LAN address and the *published* port, and neither exists inside the
    container. Whatever address the dashboard was opened on is, by definition, one that
    works on this network.
    """

    def setup_method(self):
        from app.ingest import origin

        origin.reset_for_tests()

    async def test_the_dashboard_address_becomes_the_cars_address(self):
        from app.ingest import origin

        await origin.remember("http", "192.168.1.16:8199")

        assert origin.backup_url() == "http://192.168.1.16:8199/backup?kiosk=1"

    async def test_it_is_a_url_the_control_channel_will_accept(self):
        """Whatever is learned still has to survive the allowlist before it is used."""
        from app.ingest import origin
        from app.ingest.adb import is_safe_url

        await origin.remember("http", "192.168.1.16:8199")

        assert is_safe_url(origin.backup_url())

    @pytest.mark.parametrize(
        "host",
        ["localhost:8199", "127.0.0.1:8199", "[::1]:8199", "0.0.0.0:8199", "", "   "],
    )
    async def test_an_address_only_this_machine_can_use_is_refused(self, host):
        """The head unit resolving "localhost" would reach itself, not this app."""
        from app.ingest import origin

        await origin.remember("http", host)

        assert origin.backup_url() == ""

    async def test_moving_the_app_is_picked_up_on_the_next_page_load(self):
        from app.ingest import origin

        await origin.remember("http", "192.168.1.16:8199")
        await origin.remember("http", "192.168.1.20:9000")

        assert origin.backup_url() == "http://192.168.1.20:9000/backup?kiosk=1"

    async def test_nothing_is_known_before_anybody_opens_the_dashboard(self):
        from app.ingest import origin

        assert origin.backup_url() == ""


class TestLearningTheAddressFromTheDashboard:
    """The hook sits on the route that serves the dashboard, and deliberately nowhere else."""

    @pytest.fixture(autouse=True)
    def _forget(self):
        # Import before the reset, not after. `app.main` sets the build tag as an import
        # side effect (`create_app()` runs at module scope), and these tests import it in
        # their own bodies -- so on a worker where nothing had imported it yet, the reset
        # ran first and the import then put the tag straight back, and the assertion saw
        # `?v=2d697de5&kiosk=1`. Serially it passed only because some earlier test had
        # already spent the side effect. Spending it here makes that luck unnecessary.
        from app import main  # noqa: F401
        from app.ingest import origin

        origin.reset_for_tests()
        yield
        origin.reset_for_tests()

    async def test_an_api_call_never_teaches_it_an_address(self, client):
        """External monitors poll this app under whatever name they were configured with.

        Usually a container name or a Docker-internal host that nothing in a car could
        resolve, and inheriting it would send the head unit somewhere unreachable while
        looking entirely correct.
        """
        from app.ingest import origin

        await client.get("/api/ingest/status")

        assert origin.backup_url() == ""

    async def test_opening_the_dashboard_teaches_it(self, client):
        from app.ingest import origin
        from app.main import FRONTEND_DIST

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

        await client.get("/backup")

        assert origin.backup_url() == "http://test/backup?kiosk=1"

    async def test_it_survives_a_restart(self, client):
        """The reason this feature never once fired on the deployment it was written for.

        The dashboard is opened when somebody wants to look at footage; the car arrives
        when somebody comes home. There is no reason the first has happened since the last
        restart, and on the real unit it had not — two windows of sixty-two files each ran
        with an empty address and nothing on the screen, and the app only learned where it
        lived ninety-three seconds after the second one had started moving.
        """
        from app.ingest import origin
        from app.main import FRONTEND_DIST

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

        await client.get("/backup")
        # What a restart actually does: process memory goes, the database stays.
        origin.reset_for_tests()

        assert origin.backup_url() == "http://test/backup?kiosk=1"

    async def test_a_later_page_load_overwrites_a_stored_address(self, client):
        """Staleness is what memory-only was protecting against, and it still is."""
        from app.ingest import origin
        from app.main import FRONTEND_DIST

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

        await origin.remember("http", "192.168.1.16:8199")
        await origin.remember("http", "192.168.1.20:9000")
        origin.reset_for_tests()

        assert origin.backup_url() == "http://192.168.1.20:9000/backup?kiosk=1"

    async def test_the_car_is_sent_the_api_key_when_one_is_set(self, client):
        """The head unit has no other way to present it — no keyboard, and no header on a
        browser's first navigation."""
        from app.auth.service import MIN_API_KEY_LENGTH
        from app.ingest import origin

        key = "iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"
        assert len(key) >= MIN_API_KEY_LENGTH
        await client.put("/api/settings", json={"values": {"security.api_key": key}})
        await origin.remember("http", "192.168.1.16:8199")

        assert origin.backup_url() == f"http://192.168.1.16:8199/backup?kiosk=1&k={key}"

    async def test_the_url_with_a_key_still_survives_the_control_channel_allowlist(self, client):
        """`show_url` refuses anything that is not a plain web address, key or no key."""
        from app.ingest import origin
        from app.ingest.adb import is_safe_url

        await client.put(
            "/api/settings",
            json={"values": {"security.api_key": "iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"}},
        )
        await origin.remember("http", "192.168.1.16:8199")

        assert is_safe_url(origin.backup_url())

    async def test_a_key_too_short_to_be_accepted_is_not_appended(self, client):
        """Appending it would send the car to a login form by way of a URL that looks
        like it should have worked."""
        from app.ingest import origin

        await client.put("/api/settings", json={"values": {"security.api_key": "short"}})
        await origin.remember("http", "192.168.1.16:8199")

        assert origin.backup_url() == "http://192.168.1.16:8199/backup?kiosk=1"


class TestTheLiveNumbers:
    """What the Backup page reads while a window is open."""

    def test_the_speed_shown_is_recent_rather_than_the_run_average(self, monkeypatch):
        """The average is dragged down for the whole run by the seconds before any bytes.

        That is exactly when somebody is deciding whether this is working.
        """
        from app.ingest.status import IngestStatus

        clock = {"now": 1000.0}
        monkeypatch.setattr("app.ingest.status.time.monotonic", lambda: clock["now"])

        status = IngestStatus()
        status.try_begin()
        clock["now"] += 10.0  # ten seconds of connecting and listing, no bytes
        for _ in range(4):
            clock["now"] += 1.0
            status.add_bytes(30_000_000)

        assert status.throughput_mbs() < 10.0, "the run average is the misleading one"
        assert 29.0 <= status.speed_recent_mbs() <= 31.0

    def test_an_eta_is_only_offered_while_bytes_are_actually_moving(self, monkeypatch):
        from app.ingest.models import DeltaPlan, Phase
        from app.ingest.status import IngestStatus

        clock = {"now": 0.0}
        monkeypatch.setattr("app.ingest.status.time.monotonic", lambda: clock["now"])

        status = IngestStatus()
        status.try_begin()
        status.plan(DeltaPlan(files=[RemoteFile("a.ts", 400_000_000, 0)]))

        assert status.eta_seconds() is None, "an estimate during the connect is fiction"

        status.set_phase(Phase.TRANSFERRING)
        for _ in range(4):
            clock["now"] += 1.0
            status.add_bytes(20_000_000)

        eta = status.eta_seconds()
        assert eta is not None
        assert 15.0 <= eta <= 17.0, "320 MB left at ~20 MB/s"

    def test_the_current_file_is_cleared_when_it_finishes(self):
        """It used to hold the file that had just *finished*.

        So between files the page named the previous recording, which reads to anyone
        watching as though the transfer had gone backwards.
        """
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        status.try_begin()
        status.file_started("a.ts")
        assert status.snapshot()["current_file"] == "a.ts"

        status.file_done("a.ts")
        assert status.snapshot()["current_file"] is None
        assert status.snapshot()["files_done"] == 1

    def test_the_phase_leaves_the_state_the_sensor_reads_alone(self):
        """`state` is the public API contract and keeps exactly its old meaning."""
        from app.ingest.models import Phase
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        status.try_begin()
        status.set_phase(Phase.SCANNING)

        snapshot = status.snapshot()
        assert snapshot["state"] == "running", "an established consumer would have broken"
        assert snapshot["phase"] == "scanning"

    def test_recordings_left_alone_are_visible(self):
        """Otherwise "2 of 5 files" looks like three went missing."""
        from app.ingest.models import DeltaPlan
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        status.try_begin()
        status.plan(DeltaPlan(files=[RemoteFile("a.ts", 10, 0)], active_skipped=2))

        assert status.snapshot()["active_skipped"] == 2


class TestTheScannerIgnoresStaging:
    def test_dot_directories_are_not_walked(self, tmp_path):
        """Half-written arrivals live in `<footage>/.ingest_staging` on the same filesystem."""
        from app.ingest.puller import STAGING_DIRNAME
        from app.scanner.discovery import Scanner

        (tmp_path / STAGING_DIRNAME).mkdir()
        (tmp_path / STAGING_DIRNAME / "half.ts").write_bytes(b"x" * 10)
        (tmp_path / "done.ts").write_bytes(b"x" * 10)

        scanner = Scanner(tmp_path)
        scanner._walk_errors = 0
        found = {entry.rel_path for entry in scanner._walk(tmp_path, frozenset({".ts"}), False)}

        assert found == {"done.ts"}, "the scanner indexed a file that was still arriving"


@pytest.mark.parametrize(
    ("state", "expected"),
    [("device", True), ("offline", False), ("unauthorized", False)],
)
def test_unit_online_only_means_device(state, expected):
    from app.ingest.models import UnitInfo, UnitState

    assert UnitInfo(address="x", state=UnitState(state)).online is expected


@pytest.mark.parametrize(
    "state",
    ["parked", "probing", "ecu_online", "backoff", "disabled", "future_state"],
)
def test_obd_logger_ownership_reserves_bluetooth_in_every_state(state):
    """Ownership is the contract; parked/backoff are not permission to break detection."""
    from app.ingest.puller import _obd_logger_owns_bluetooth

    assert _obd_logger_owns_bluetooth({"ownership_enabled": True, "state": state})


def test_only_an_explicit_boolean_ownership_signal_reserves_bluetooth():
    from app.ingest.puller import _obd_logger_owns_bluetooth

    assert not _obd_logger_owns_bluetooth(None)
    assert not _obd_logger_owns_bluetooth({})
    assert not _obd_logger_owns_bluetooth({"ownership_enabled": False, "state": "parked"})
    assert not _obd_logger_owns_bluetooth({"ownership_enabled": "true", "state": "ecu_online"})


class TestARunEndToEnd:
    """The whole orchestration against a fake unit: delta, transfer, commit, history.

    ADB is mocked because there is no car in CI, but the socket, the tar stream, the
    staging directory and the database are all real.
    """

    @pytest.fixture
    def unit(self, monkeypatch, app_config):
        """A head unit holding two recordings, serving them over a loopback socket."""
        from app.ingest import adb, puller
        from app.ingest.models import UnitInfo, UnitState
        from app.ingest.obd_transfer import get_obd_transfer_status
        from app.ingest.status import reset_status_for_tests

        reset_status_for_tests()
        get_obd_transfer_status().set_logger(None)
        payload = {
            "20260812120000_camera_0.ts": b"a" * 4096,
            "20260812120100_camera_0.ts": b"b" * 4096,
        }
        served: dict[str, object] = {"port": None, "names": None, "truncate": None}

        async def describe(address, override=""):
            return UnitInfo(
                address="127.0.0.1:5555",
                state=UnitState.DEVICE,
                source="/storage/Tfcard/DCIM/Video",
            )

        async def inventory(address, source):
            return [RemoteFile(name, len(body), 0) for name, body in payload.items()]

        async def launch_listener(address, source, names, *, port, timeout_s):
            served["names"] = list(names)
            blob = _tar_bytes({name: payload[name] for name in names})
            served["port"] = _serve(blob, truncate_at=served["truncate"])

        deleted: list[str] = []

        async def delete(address, source, items):
            deleted.extend(item.name for item in items)
            return len(items)

        sleep_window = {"seconds": 300}

        async def current_sleep_window(address):
            assert address == "127.0.0.1:5555"
            return sleep_window["seconds"]

        async def set_sleep_window(address, seconds):
            assert address == "127.0.0.1:5555"
            sleep_window["seconds"] = seconds
            return True

        async def parked(address):
            assert address == "127.0.0.1:5555"
            return True

        # The ignition gate reads the ACC line before anything else touches the unit.
        # Off by default so every existing run test still runs; flipped by the gate tests.
        ignition = {"state": "off"}

        async def ignition_state(address):
            assert address == "127.0.0.1:5555"
            return ignition["state"]

        monkeypatch.setattr(adb, "ignition_state", ignition_state)
        monkeypatch.setattr(adb, "describe", describe)
        monkeypatch.setattr(adb, "inventory", inventory)
        monkeypatch.setattr(adb, "launch_listener", launch_listener)
        monkeypatch.setattr(adb, "delete_if_unchanged", delete)
        monkeypatch.setattr(adb, "sleep_countdown", current_sleep_window)
        monkeypatch.setattr(adb, "set_sleep_countdown", set_sleep_window)
        monkeypatch.setattr(adb, "is_parked", parked)

        # The listener chooses its own ephemeral port, so the receiver must be told it.
        real_receive = transport.receive

        def receive(host, port, staging, **kwargs):
            return real_receive(host, served["port"], staging, **kwargs)

        monkeypatch.setattr(puller.transport, "receive", receive)
        return SimpleNamespace(payload=payload, served=served, deleted=deleted, ignition=ignition)

    async def _enable(self, **overrides):
        from app.core.settings_service import get_settings_service

        values = {
            "ingest.enabled": True,
            "ingest.unit_adb_address": "127.0.0.1:5555",
            # The test footage directory is an ordinary tmpdir, not a mount, which is the
            # supported "footage on a local disk" configuration.
            "storage.require_mountpoint": False,
        }
        values.update(overrides)
        await get_settings_service().set_many(values)

    async def test_the_ignition_being_on_holds_the_backup_and_touches_nothing(
        self, db_session, unit, app_config
    ):
        """Wireless CarPlay runs over the Bluetooth and hotspot a backup switches off.
        Observed: eight quiet/restore cycles in fifteen minutes with the operator in the
        car, each dropping CarPlay. While the ignition is on, nothing is touched at all."""
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable()
        unit.ignition["state"] = "on"

        result = await run_pull(trigger="manual")

        assert result.state is RunState.IDLE, result.error
        assert result.error is None, "a hold is a postponement, not a fault"
        assert get_status().ignition_hold is True
        assert "CarPlay" in (get_status().ignition_hold_reason or "")
        # The fixture seeds `served` with None values and the fake listener fills them in;
        # a run that never launched one leaves them untouched.
        assert unit.served["names"] is None, "no listener, no transfer, no radio touched"
        assert unit.served["port"] is None
        assert unit.deleted == []

    async def test_the_ignition_going_off_releases_the_hold(self, db_session, unit, app_config):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable()
        unit.ignition["state"] = "on"
        assert (await run_pull(trigger="manual")).state is RunState.IDLE
        unit.ignition["state"] = "off"

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert get_status().ignition_hold is False
        assert get_status().ignition_hold_reason is None

    async def test_an_unreadable_ignition_holds_and_says_so(self, db_session, unit, app_config):
        """A backup starts on one condition only -- a clear ignition-off. An unreadable line
        is not that, so it holds; but it holds *visibly*, with a reason the operator can
        act on, rather than silently never backing up."""
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable()
        unit.ignition["state"] = "unknown"

        result = await run_pull(trigger="manual")

        assert result.state is RunState.IDLE
        assert get_status().ignition_hold is True
        assert "Could not read" in (get_status().ignition_hold_reason or "")
        assert unit.served["names"] is None, "nothing touched"

    async def test_the_gate_can_be_switched_off(self, db_session, unit, app_config):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.only_when_parked": False})
        unit.ignition["state"] = "on"

        assert (await run_pull(trigger="manual")).state is RunState.OK

    async def test_a_successful_window_lands_the_footage_and_is_recorded(
        self, db_session, unit, app_config
    ):
        from sqlalchemy import select

        from app.db.models import IngestRun
        from app.db.session import session_scope
        from app.ingest.models import RunState
        from app.ingest.puller import STAGING_DIRNAME, run_pull

        await self._enable()
        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 2
        footage = app_config.footage_dir
        for name, body in unit.payload.items():
            assert (footage / name).read_bytes() == body
        # Staging is left clean, and it is a dot-directory the scanner skips anyway.
        assert list((footage / STAGING_DIRNAME).iterdir()) == []
        assert unit.deleted == [], "nothing may be removed from the card by default"

        async with session_scope() as session:
            runs = list((await session.execute(select(IngestRun))).scalars())
        assert len(runs) == 1
        assert runs[0].state == "ok"
        assert runs[0].files_transferred == 2

    async def test_a_second_run_finds_nothing_to_do(self, db_session, unit, app_config):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable()
        assert (await run_pull(trigger="manual")).state is RunState.OK

        again = await run_pull(trigger="manual")

        assert again.state is RunState.IDLE
        assert again.files == 0
        assert unit.served["names"] is not None

    async def test_incident_provenance_and_post_archive_card_revisit(
        self, db_session, unit, app_config, monkeypatch
    ):
        from uuid import uuid4

        from app.ingest import adb, puller
        from app.ingest.models import RunState
        from app.media import hevc_store

        ordinary, incident = unit.payload
        locked = "/storage/Tfcard/DCIM/LockVideo"

        async def resolve_locked(address, source):
            return locked

        async def inventory(address, source):
            return [
                RemoteFile(name, len(body), 0, source)
                for name, body in unit.payload.items()
                if (source == locked) == (name == incident)
            ]

        monkeypatch.setattr(adb, "resolve_locked", resolve_locked)
        monkeypatch.setattr(adb, "inventory", inventory)
        await self._enable(**{"ingest.include_locked": True})
        first = await puller.run_pull(trigger="manual")
        assert first.state is RunState.OK and first.files == 2
        root = app_config.footage_dir
        assert hevc_store.locked(root / incident)
        assert not hevc_store.locked(root / ordinary)

        # Only the ordinary recording is eligible. Simulate its completed publication
        # between visits while the original H.264 is still present on the card.
        path = root / ordinary
        swap = hevc_store.Swap(path, uuid4().hex)
        swap.target.write_bytes(b"validated HEVC")
        encoded = hevc_store.identity(swap.target)
        with hevc_store.publication_lock(path):
            swap.publish(hevc_store.identity(path), encoded)
            swap.finish((len(unit.payload[ordinary]), *encoded))
        del unit.payload[incident]
        unit.served["names"] = None
        await self._enable(**{"ingest.delete_after_verify": True})
        second = await puller.run_pull(trigger="manual")
        assert second.state is RunState.IDLE and second.files == 0
        assert unit.served["names"] is None
        assert unit.deleted == []
        assert path.read_bytes() == b"validated HEVC"

    async def test_a_late_camera_lock_preserves_the_original_separately(
        self, db_session, unit, app_config, monkeypatch
    ):
        import hashlib
        import uuid

        from app.ingest import adb, protected_originals, puller
        from app.ingest.models import RunState
        from app.ingest.status import get_status
        from app.media import hevc_store
        from app.workers import scheduler

        name, other = unit.payload
        del unit.payload[other]
        locked = "/storage/Tfcard/DCIM/LockVideo"
        source = unit.payload[name]
        root = app_config.footage_dir
        path = root / name
        card_locked = False
        proof = source

        async def resolve_locked(address, source):
            return locked

        async def inventory(address, source):
            if (source == locked) != card_locked:
                return []
            return [RemoteFile(name, len(unit.payload[name]), 0, source)]

        async def locked_digest(address, item):
            assert item.directory == locked
            return hashlib.sha256(proof).hexdigest() if proof is not None else None

        async def offline(*args, **kwargs):
            raise adb.AdbError("test shell offline")

        monkeypatch.setattr(adb, "shell", offline)
        monkeypatch.setattr(adb, "resolve_locked", resolve_locked)
        monkeypatch.setattr(adb, "inventory", inventory)
        monkeypatch.setattr(adb, "locked_digest", locked_digest)
        await self._enable(**{"ingest.include_locked": True, "ingest.sweep_passes": 0})
        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        swap = hevc_store.Swap(path, uuid.uuid4().hex)
        swap.target.write_bytes(b"verified H.265")
        encoded = hevc_store.identity(swap.target)
        with hevc_store.publication_lock(path):
            swap.publish(hevc_store.identity(path), encoded)
            swap.finish((len(source), *encoded))

        requested = []
        monkeypatch.setattr(scheduler, "request_ingest_scan", requested.append)
        await self._enable(**{"ingest.delete_after_verify": True})
        card_locked = True
        store = root / protected_originals.DIRECTORY

        # No digest proof or a partial delivery cannot clear the incident backlog.
        proof = None
        unit.served["names"] = None
        assert (await puller.run_pull(trigger="manual")).files == 0
        assert unit.served["names"] is None
        assert get_status().backlog_files == 1
        assert get_status().backlog_bytes == len(source)
        proof = source
        unit.served["truncate"] = 750
        assert (await puller.run_pull(trigger="manual")).files == 0
        assert get_status().backlog_files == 1
        assert not store.exists()

        # A camera rewrite after the hash, even with the same name and size,
        # cannot become an authenticated copy of the older incident.
        unit.served["truncate"] = None
        unit.payload[name] = b"c" * len(source)
        assert (await puller.run_pull(trigger="manual")).files == 0
        assert get_status().backlog_files == 1
        assert not store.exists()

        unit.payload[name] = source
        await self._enable(**{"ingest.sweep_passes": 2})
        saved = await puller.run_pull(trigger="manual")
        assert saved.state is RunState.OK, saved.error
        assert saved.files == 1 and saved.bytes == len(source)
        preserved = store / f"{name}.{hashlib.sha256(source).hexdigest()}.original"
        assert preserved.read_bytes() == source
        assert get_status().backlog_files == 0
        assert hevc_store.locked(path)
        unit.served["names"] = None
        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE
        assert unit.served["names"] is None
        assert get_status().backlog_files == 0

        # A reused name can coexist with the earlier incident without overwriting it.
        proof = unit.payload[name] = b"d" * len(source)
        assert (await puller.run_pull(trigger="manual")).files == 1
        assert {item.read_bytes() for item in store.iterdir()} == {source, proof}
        assert not requested
        assert not unit.deleted
        assert path.read_bytes() == b"verified H.265"
        assert hevc_store.archive_identity(path) == (len(source), *encoded)

    def _shrinking_disk(self, monkeypatch, footage, free_bytes: int):
        """A footage volume with ``free_bytes`` to spare before anything is copied,
        and less by exactly what the run has committed since."""
        from app.ingest import puller

        def free(path):
            return free_bytes - sum(p.stat().st_size for p in footage.glob("*.ts"))

        monkeypatch.setattr(puller, "_free_bytes", free)

    async def test_a_nearly_full_disk_copies_what_fits_and_holds_the_rest(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Two 4 KB recordings, room above the reserve for one. The run is a success --
        one file is safely in the library -- and the other is visibly held, not lost."""
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable(**{"ingest.min_free_gb": 5_000 / 1e9})
        self._shrinking_disk(monkeypatch, app_config.footage_dir, free_bytes=9_096)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 1
        assert result.error is None, "a partial hold is a postponement, not a fault"
        assert sorted(p.name for p in app_config.footage_dir.glob("*.ts")) == [
            "20260812120000_camera_0.ts"
        ]
        status = get_status()
        assert status.space_hold is True
        assert "stay on the card" in (status.space_hold_reason or "") or "fit" in (
            status.space_hold_reason or ""
        )
        assert status.backlog_files == 1, "the held recording is still owed"
        snapshot = status.snapshot()
        assert snapshot["space_hold"] is True
        assert snapshot["destination_free_bytes"] == 9_096 - 4_096

    async def test_a_full_disk_refuses_before_touching_the_unit(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Nothing fits: that is a fault worth reporting, because nothing will move until
        somebody frees space, and an idle result would hide it behind 'up to date'."""
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable(**{"ingest.min_free_gb": 5_000 / 1e9})
        self._shrinking_disk(monkeypatch, app_config.footage_dir, free_bytes=5_000)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.ERROR
        assert "GB free" in (result.error or "")
        assert unit.served["names"] is None, "no listener, no transfer"
        assert unit.deleted == []
        assert list(app_config.footage_dir.glob("*.ts")) == []
        assert get_status().space_hold is True

    async def test_space_held_recordings_are_copied_once_room_is_made(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable(**{"ingest.min_free_gb": 5_000 / 1e9})
        self._shrinking_disk(monkeypatch, app_config.footage_dir, free_bytes=9_096)
        assert (await run_pull(trigger="manual")).files == 1

        self._shrinking_disk(monkeypatch, app_config.footage_dir, free_bytes=100_000)
        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 1
        assert len(list(app_config.footage_dir.glob("*.ts"))) == 2
        assert get_status().space_hold is False
        assert get_status().space_hold_reason is None

    async def test_a_zero_reserve_copies_onto_a_disk_reported_full(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull
        from app.ingest.status import get_status

        await self._enable(**{"ingest.min_free_gb": 0})
        self._shrinking_disk(monkeypatch, app_config.footage_dir, free_bytes=0)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 2
        assert get_status().space_hold is False
        assert get_status().destination_free_bytes == 0, "measured and shown even when not enforced"

    async def test_an_unmeasurable_volume_does_not_block_the_backup(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import puller
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.min_free_gb": 5_000 / 1e9})
        monkeypatch.setattr(puller, "_free_bytes", lambda path: None)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 2

    async def test_pending_radio_recovery_does_not_publish_a_fake_empty_backlog(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import adb, puller
        from app.ingest.models import RunState
        from app.ingest.status import get_status

        events: list[str] = []

        async def current_window(_address):
            return 300

        async def set_window(_address, seconds):
            events.append(f"window:{seconds}")
            return True

        async def recovery_still_pending(*, address):
            assert address == "127.0.0.1:5555"
            events.append("reconcile")
            return False

        async def forbidden_sleep(_address):
            raise AssertionError("unknown backlog and pending recovery must never sleep the unit")

        await self._enable()
        monkeypatch.setattr(adb, "sleep_countdown", current_window)
        monkeypatch.setattr(adb, "set_sleep_countdown", set_window)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", recovery_still_pending)

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.IDLE
        assert result.error == "an earlier ingest radio transition still requires recovery"
        assert events == ["window:1200", "reconcile"]
        assert get_status().snapshot()["backlog_known"] is False
        assert unit.served["names"] is None, "the card was never inventoried"

    async def test_a_recording_closed_during_the_transfer_is_swept_up_in_the_same_run(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The clip of actually parking. It was still being written when the plan was
        drawn, so it was skipped; by the time the transfer ends it has been closed. Without
        the sweep it waited for a re-drain (now a minute away) or the next drive."""
        from app.ingest import adb
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.sweep_passes": 2})
        listings = {"count": 0}
        real_inventory = adb.inventory

        async def inventory(address, source):
            listings["count"] += 1
            if listings["count"] == 2:
                # Between the first listing and the sweep, the camera closed the segment it
                # was writing when the car arrived.
                unit.payload["20260812120200_camera_0.ts"] = b"c" * 4096
            return await real_inventory(address, source)

        monkeypatch.setattr(adb, "inventory", inventory)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 3, "the swept-up recording must count in the same run"
        assert (app_config.footage_dir / "20260812120200_camera_0.ts").read_bytes() == b"c" * 4096
        # Each plan is listed and then listed again by the still-growing check: arrival
        # (1, 2), the sweep that found the new clip (3, 4), the sweep that found nothing (5).
        assert listings["count"] == 5

    async def test_sweep_keeps_copying_while_a_prior_recording_is_being_committed(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import adb, puller
        from app.ingest.models import Phase, RunState
        from app.ingest.status import get_status

        await self._enable(
            **{"ingest.chunk_size": 1, "ingest.sweep_passes": 1, "ingest.delete_after_verify": True}
        )
        first = "20260812120200_camera_0.ts"
        second = "20260812120300_camera_0.ts"
        inventory = adb.inventory

        async def list_with_new_recordings(address, source):
            if unit.served["names"] is not None:
                unit.payload.update({first: b"c" * 4096, second: b"d" * 4096})
            return await inventory(address, source)

        monkeypatch.setattr(adb, "inventory", list_with_new_recordings)
        committing = threading.Event()
        release = threading.Event()
        commit = puller.commit

        def block_first_commit(staging, footage, expected):
            if first in expected:
                committing.set()
                assert release.wait(10)
            return commit(staging, footage, expected)

        monkeypatch.setattr(puller, "commit", block_first_commit)
        receive = transport.receive
        status = get_status()
        received_second = threading.Event()

        def observe_second_receive(host, port, staging, **kwargs):
            if second in kwargs["expected"]:
                assert committing.wait(5)
                assert status.snapshot()["phase"] == Phase.TRANSFERRING.value
            result = receive(host, port, staging, **kwargs)
            if second in result.files:
                received_second.set()
            return result

        monkeypatch.setattr(transport, "receive", observe_second_receive)
        draining = asyncio.Event()
        set_phase = status.set_phase

        def observe_phase(phase):
            set_phase(phase)
            if phase is Phase.VERIFYING and first in unit.payload:
                assert received_second.is_set(), "the sweep still has recordings to receive"
                draining.set()

        monkeypatch.setattr(status, "set_phase", observe_phase)
        run = asyncio.create_task(puller.run_pull(trigger="manual"))
        try:
            await asyncio.wait_for(draining.wait(), timeout=8)
            assert not run.done()
            assert first not in unit.deleted and second not in unit.deleted
        finally:
            release.set()
            result = await run
        assert result.state is RunState.OK, result.error
        assert result.files == 4
        assert unit.deleted[-2:] == [first, second]
        for name in (first, second):
            assert (app_config.footage_dir / name).read_bytes() == unit.payload[name]

    async def test_a_cut_short_recording_is_rescued_under_its_proper_name(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The stranded partial: the camera lost the shutdown race and left it beside
        Video, valid TS up to the cut. It must land in the library under the name the
        camera would have given it -- never as a `pre_` file the scanner cannot parse."""
        from app.ingest import adb
        from app.ingest.models import RemoteFile, RunState
        from app.ingest.puller import run_pull

        await self._enable()
        unit.payload["pre_20260812115900_camera_1.ts"] = b"p" * 2048
        # The listener can serve the partial, but the Video listing must not show it --
        # in reality the stranded file lives one level up, outside what inventory sees.
        listed = adb.inventory

        async def inventory(address, source):
            return [i for i in await listed(address, source) if not i.name.startswith("pre_")]

        monkeypatch.setattr(adb, "inventory", inventory)

        async def orphans(address, source, *, unit_now, min_age_s=180):
            return [RemoteFile("pre_20260812115900_camera_1.ts", 2048, 0, "/storage/Tfcard/DCIM")]

        monkeypatch.setattr(adb, "list_orphan_partials", orphans)

        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK, result.error
        assert result.files == 3, "the rescued partial must count with the run"
        rescued = app_config.footage_dir / "20260812115900_camera_1.ts"
        assert rescued.read_bytes() == b"p" * 2048
        assert not (app_config.footage_dir / "pre_20260812115900_camera_1.ts").exists()
        assert unit.deleted == [], "rescue must not delete from the card by default"

    async def test_a_rescue_already_in_the_library_is_not_repeated(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Idempotence with delete-after-verify off: the orphan stays on the card, so the
        next window sees it again and must recognise its target already landed."""
        from app.ingest import adb
        from app.ingest.models import RemoteFile, RunState
        from app.ingest.puller import run_pull

        await self._enable()
        unit.payload["pre_20260812115900_camera_1.ts"] = b"p" * 2048
        listed = adb.inventory

        async def inventory(address, source):
            return [i for i in await listed(address, source) if not i.name.startswith("pre_")]

        monkeypatch.setattr(adb, "inventory", inventory)

        async def orphans(address, source, *, unit_now, min_age_s=180):
            return [RemoteFile("pre_20260812115900_camera_1.ts", 2048, 0, "/storage/Tfcard/DCIM")]

        monkeypatch.setattr(adb, "list_orphan_partials", orphans)
        assert (await run_pull(trigger="manual")).state is RunState.OK

        second = await run_pull(trigger="manual")

        assert second.state is RunState.IDLE, "nothing new: the rescue must not repeat"
        assert second.files == 0

    async def test_rescue_can_be_switched_off(self, db_session, unit, app_config, monkeypatch):
        from app.ingest import adb
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.rescue_partials": False})
        called = {"n": 0}

        async def orphans(address, source, *, unit_now, min_age_s=180):
            called["n"] += 1
            return []

        monkeypatch.setattr(adb, "list_orphan_partials", orphans)

        assert (await run_pull(trigger="manual")).state is RunState.OK
        assert called["n"] == 0, "switched off means the card is never even asked"

    async def test_sweeps_can_be_switched_off(self, db_session, unit, app_config, monkeypatch):
        from app.ingest import adb
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.sweep_passes": 0})
        listings = {"count": 0}
        real_inventory = adb.inventory

        async def inventory(address, source):
            listings["count"] += 1
            return await real_inventory(address, source)

        monkeypatch.setattr(adb, "inventory", inventory)

        assert (await run_pull(trigger="manual")).state is RunState.OK
        # The arrival listing plus the still-growing check's second look, and nothing more.
        assert listings["count"] == 2, "no sweep listing when sweeps are off"

    async def test_a_window_that_closes_early_commits_only_whole_files(
        self, db_session, unit, app_config
    ):
        """The car pulled away mid-transfer. Whatever arrived whole is kept."""
        from app.ingest.models import RunState
        from app.ingest.puller import STAGING_DIRNAME, run_pull

        blob = _tar_bytes(unit.payload)
        unit.served["truncate"] = len(blob) // 2
        await self._enable()

        result = await run_pull(trigger="manual")

        assert result.state is RunState.PARTIAL
        footage = app_config.footage_dir
        landed = sorted(p.name for p in footage.glob("*.ts"))
        assert 0 < len(landed) < 2
        for name in landed:
            assert (footage / name).read_bytes() == unit.payload[name], "a partial file landed"
        assert list((footage / STAGING_DIRNAME).iterdir()) == [], "staging was left dirty"

    async def test_obd_bytes_do_not_reduce_the_footage_backlog(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Telemetry shares the run summary, but never the footage backlog counter."""
        from app.ingest import puller
        from app.ingest.models import RemoteFile, RunState
        from app.ingest.obd_transfer import OBDTransferResult
        from app.ingest.status import get_status

        blob = _tar_bytes(unit.payload)
        unit.served["truncate"] = len(blob) // 2

        async def obd_inventory(_address, source):
            return [RemoteFile("drive-1.obd2.zip", 1_000_000, 0, source)]

        async def obd_sync(_info, **_kwargs):
            return OBDTransferResult(copied=1, bytes=1_000_000, seconds=0.1)

        monkeypatch.setattr(puller, "inventory_remote_bundles", obd_inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", obd_sync)
        await self._enable()

        result = await puller.run_pull(trigger="manual")

        landed_footage_bytes = sum(
            path.stat().st_size for path in app_config.footage_dir.glob("*.ts")
        )
        expected_footage_backlog = sum(map(len, unit.payload.values())) - landed_footage_bytes
        assert result.state is RunState.PARTIAL
        assert result.bytes == landed_footage_bytes + 1_000_000
        assert get_status().backlog_bytes == expected_footage_backlog

    async def test_late_drive_bundle_is_copied_with_explicit_radio_quieting_opt_out(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import puller, radios
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import OBDTransferResult, get_obd_transfer_status
        from app.ingest.status import get_status

        events = []
        inventory_count = 0

        async def inventory(_address, source):
            nonlocal inventory_count
            inventory_count += 1
            events.append(f"inventory:{inventory_count}")
            if inventory_count == 1:
                return []
            assert list(app_config.footage_dir.glob("*.ts"))
            return [RemoteFile("return-drive.obd2.zip", 321, 0, source)]

        async def sync(_info, *, ingest_status, remote):
            assert not ingest_status.cancel_event.is_set()
            assert [item.name for item in remote] == ["return-drive.obd2.zip"]
            events.append("late-copy")
            return OBDTransferResult(
                discovered=1, copied=1, removed_from_unit=1, bytes=321, seconds=0.2
            )

        async def forbidden_transition(**_kwargs):
            raise AssertionError("catch-up must not start a radio transition")

        monkeypatch.setattr(puller, "inventory_remote_bundles", inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", sync)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: False)
        monkeypatch.setattr(puller.radio_coordinator, "begin", forbidden_transition)
        await self._enable(**{"ingest.quiet_radios": False})

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.OK
        assert result.files == len(unit.payload) + 1
        assert result.bytes == sum(map(len, unit.payload.values())) + 321
        assert events == ["inventory:1", "inventory:2", "late-copy"]
        assert get_obd_transfer_status().snapshot()["waiting_on_unit"] == 0
        assert get_status().backlog_bytes == 0

    async def test_late_obd_catch_up_retains_earlier_exports_without_double_counting(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import puller
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import OBDTransferResult, get_obd_transfer_status

        inventories = 0
        copied_names = []
        close_requests = []

        async def inventory(_address, source):
            nonlocal inventories
            inventories += 1
            names = ["outbound.obd2.zip"]
            if inventories > 1:
                names.append("return.obd2.zip")
            return [RemoteFile(name, 100, 0, source) for name in names]

        async def sync(_info, *, ingest_status, remote):
            names = [item.name for item in remote]
            copied_names.append(names)
            return OBDTransferResult(
                discovered=1,
                copied=1,
                bytes=100,
                seconds=0.1,
                removed_from_unit=int(names == ["return.obd2.zip"]),
            )

        async def close(_address, *, drained):
            close_requests.append(drained)

        monkeypatch.setattr(puller, "inventory_remote_bundles", inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", sync)
        monkeypatch.setattr(puller, "close_sleep_window", close)
        await self._enable()

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.OK
        assert copied_names == [["outbound.obd2.zip"], ["return.obd2.zip"]]
        assert result.files == len(unit.payload) + 2
        assert result.bytes == sum(map(len, unit.payload.values())) + 200
        assert get_obd_transfer_status().snapshot()["waiting_on_unit"] == 1
        assert close_requests == [False]

    @pytest.mark.parametrize("failure", ["inventory", "transfer"])
    async def test_late_obd_failure_keeps_footage_success_and_sleep_window_open(
        self, db_session, unit, app_config, monkeypatch, failure
    ):
        from app.ingest import puller
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import OBDTransferResult

        inventory_count = 0
        close_requests = []

        async def inventory(_address, source):
            nonlocal inventory_count
            inventory_count += 1
            if inventory_count == 1:
                return []
            if failure == "inventory":
                raise TimeoutError("unit slept before final inventory")
            return [RemoteFile("return.obd2.zip", 100, 0, source)]

        async def sync(_info, **_kwargs):
            return OBDTransferResult(failed=1, complete=False, error="interrupted telemetry copy")

        async def close(_address, *, drained):
            close_requests.append(drained)

        monkeypatch.setattr(puller, "inventory_remote_bundles", inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", sync)
        monkeypatch.setattr(puller, "close_sleep_window", close)
        await self._enable()

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.OK
        assert result.files == len(unit.payload)
        assert len(list(app_config.footage_dir.glob("*.ts"))) == len(unit.payload)
        assert close_requests == [False]

    async def test_cancellation_during_late_inventory_does_not_start_another_copy(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import puller
        from app.ingest.models import RunState
        from app.ingest.status import get_status

        inventory_count = 0

        async def inventory(_address, source):
            nonlocal inventory_count
            inventory_count += 1
            if inventory_count == 1:
                return []
            get_status().cancel()
            return [RemoteFile("return.obd2.zip", 100, 0, source)]

        async def forbidden_copy(*_args, **_kwargs):
            raise AssertionError("cancelled catch-up must not start a listener")

        monkeypatch.setattr(puller, "inventory_remote_bundles", inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", forbidden_copy)
        await self._enable()

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.CANCELLED
        assert len(list(app_config.footage_dir.glob("*.ts"))) == len(unit.payload)

    async def test_task_cancellation_during_late_inventory_preserves_durable_totals(
        self, db_session, unit, app_config, monkeypatch
    ):
        import asyncio
        from unittest.mock import AsyncMock

        from app.ingest import puller
        from app.ingest.models import RunState

        inventory_count = 0
        reached_inventory = asyncio.Event()
        release_inventory = asyncio.Event()

        async def inventory(_address, _source):
            nonlocal inventory_count
            inventory_count += 1
            if inventory_count == 1:
                return []
            reached_inventory.set()
            await release_inventory.wait()
            return []

        recorded = AsyncMock()
        monkeypatch.setattr(puller, "inventory_remote_bundles", inventory)
        monkeypatch.setattr(puller, "_record_run_completion", recorded)
        await self._enable()

        task = asyncio.create_task(puller.run_pull(trigger="manual"))
        await asyncio.wait_for(reached_inventory.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        recorded.assert_awaited_once()
        result = recorded.await_args.args[0]
        assert result.state is RunState.CANCELLED
        assert result.files == len(unit.payload)
        assert result.bytes == sum(map(len, unit.payload.values()))
        assert len(list(app_config.footage_dir.glob("*.ts"))) == len(unit.payload)

    async def test_an_unmounted_share_stops_the_run_before_anything_moves(
        self, db_session, unit, app_config
    ):
        """The one path in the app that can destroy footage with no dry run.

        If the share is not mounted, the mount point inside the container is an ordinary
        empty directory. Writing a card there would report success, and with
        delete-after-verify on would then erase the originals -- leaving no copy anywhere
        once the real share mounts back over the top.
        """
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        # `storage.require_mountpoint` is the operator saying "footage lives on a mount".
        await self._enable(
            **{"storage.require_mountpoint": True, "ingest.delete_after_verify": True}
        )

        result = await run_pull(trigger="manual")

        assert result.state is RunState.ERROR
        assert "mount" in (result.error or "").lower()
        assert unit.served["names"] is None, "a listener was started against an unsafe share"
        assert unit.deleted == [], "the card was cleared against an unmounted share"
        assert list(app_config.footage_dir.glob("*.ts")) == []

    async def test_a_window_with_nothing_new_notifies_nobody(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The car arriving with nothing new is not an event.

        Everything that is not OK reports as an error, so without this an ordinary "up to
        date" window would put an error notification on a phone every time the engine
        started.
        """
        from app.ingest import puller
        from app.ingest.models import RunState

        events: list[str] = []

        async def record(event, **kwargs):
            events.append(event)

        monkeypatch.setattr(puller, "report_event", record)
        await self._enable()

        first = await puller.run_pull(trigger="manual")
        await _settle()
        assert first.state is RunState.OK
        assert sorted(events) == ["finished", "started"]

        events.clear()
        second = await puller.run_pull(trigger="manual")
        await _settle()

        assert second.state is RunState.IDLE
        assert events == [], f"an idle window announced {events}"

    async def test_the_radios_go_quiet_for_the_transfer_and_come_back(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Bluetooth off while bytes move, back on when the run ends.

        The guard is collapsed to zero because a loopback transfer is over in
        milliseconds; what is under test here is the wiring — the quiet begins once a
        transfer is decided, and the run's own `finally` undoes it.
        """
        from app.ingest import adb, obd_transfer, puller, radios
        from app.ingest.models import RunState

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        commands: list[str] = []
        bluetooth_on = True

        async def shell(address, command, **kwargs):
            nonlocal bluetooth_on
            commands.append(command)
            if "pm path" in command:
                return obd_transfer._STATUS_NOT_INSTALLED
            if "kernel/random/boot_id" in command:
                return "dashcam-unit\n01234567-89ab-cdef-0123-456789abcdef"
            if "bluetooth_manager disable" in command:
                bluetooth_on = False
                return ""
            if "bluetooth_manager enable" in command:
                bluetooth_on = True
                return ""
            if "bluetooth_on" in command:
                return "1" if bluetooth_on else "0"
            if "ip -o addr" in command:
                # A parsed inventory with no serving AP is proof of OFF. An empty ADB
                # reply is intentionally unknown and must abort durable radio quieting.
                return "1: lo    inet 127.0.0.1/8 scope host lo\n"
            if "printf cleared" in command:
                return "cleared"
            return ""

        monkeypatch.setattr(adb, "shell", shell)

        watchdog = radios.WatchdogHandle("0123456789abcdef0123456789abcdef", 4321)

        async def armed_watchdog(address, deadline_s, **kwargs):
            return watchdog

        monkeypatch.setattr(radios, "_arm_watchdog", armed_watchdog)
        await self._enable(**{"ingest.quiet_radios": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK

        disables = [i for i, c in enumerate(commands) if "bluetooth_manager disable" in c]
        enables = [i for i, c in enumerate(commands) if "bluetooth_manager enable" in c]
        assert disables, "Bluetooth was never turned off for the transfer"
        assert enables, "Bluetooth was never turned back on afterwards"
        assert disables[0] < enables[0]

    async def test_an_obd_owner_keeps_bluetooth_and_hotspot_on(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Footage waits when the live logger owner cannot safely yield Bluetooth."""
        from app.ingest import adb, puller, radios
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import get_obd_transfer_status

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        commands: list[str] = []
        observed: dict[str, str] = {}

        async def shell(address, command, **kwargs):
            commands.append(command)
            return "1" if "bluetooth_on" in command else ""

        async def logger_status(address, path):
            observed.update(address=address, path=path)
            return {"ownership_enabled": True, "state": "ecu_online"}

        monkeypatch.setattr(adb, "shell", shell)
        monkeypatch.setattr(puller, "read_logger_status", logger_status)
        await self._enable(**{"ingest.quiet_radios": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE
        assert unit.served["names"] is None
        assert not list(app_config.footage_dir.glob("*.ts"))

        assert observed["address"] == "127.0.0.1:5555"
        assert observed["path"] == app_config.obd_remote_status_file
        assert not any("bluetooth_manager disable" in command for command in commands)
        assert not any("svc bluetooth disable" in command for command in commands)
        assert not any("service call tethering" in command for command in commands)
        assert get_obd_transfer_status().snapshot()["logger"] == {
            "ownership_enabled": True,
            "state": "ecu_online",
        }

    async def test_a_transient_status_read_keeps_last_known_obd_ownership(
        self, db_session, unit, app_config, monkeypatch
    ):
        """One failed ADB read cannot become permission to interrupt an active drive."""
        from app.ingest import adb, puller, radios
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import get_obd_transfer_status

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        commands: list[str] = []

        async def shell(address, command, **kwargs):
            commands.append(command)
            return "1" if "bluetooth_on" in command else ""

        async def missing_status(address, path):
            return None

        get_obd_transfer_status().set_logger({"ownership_enabled": True, "state": "backoff"})
        monkeypatch.setattr(adb, "shell", shell)
        monkeypatch.setattr(puller, "read_logger_status", missing_status)
        await self._enable(**{"ingest.quiet_radios": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE
        assert unit.served["names"] is None
        assert not list(app_config.footage_dir.glob("*.ts"))
        assert not any("bluetooth_manager disable" in command for command in commands)
        assert get_obd_transfer_status().snapshot()["logger"] == {
            "ownership_enabled": True,
            "state": "backoff",
        }

    async def test_capable_logger_finalises_and_backs_up_before_awaited_radio_quiet(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The ack's bundle is discovered on the second inventory, copied, then radios
        become quiet before the first footage byte. This is the ordering that prevents
        ingestion from manufacturing an interrupted drive itself."""
        from app.ingest import obd_control, puller, radios
        from app.ingest.models import RunState
        from app.ingest.obd_transfer import OBDTransferResult

        events: list[str] = []
        inventories = 0

        async def logger_status(_address, _path):
            return {
                "schema_version": 2,
                "state": "ecu_online",
                "ownership_enabled": True,
                "capabilities": [obd_control.CAPABILITY],
            }

        async def obd_inventory(_address, source):
            nonlocal inventories
            inventories += 1
            events.append(f"inventory:{inventories}")
            if inventories == 1:
                return []
            return [RemoteFile("drive-1.obd2.zip", 100, 0, source)]

        async def obd_sync(_info, **_kwargs):
            events.append("obd-copy")
            return OBDTransferResult(copied=1, bytes=100, seconds=0.01)

        async def verified(filename, bundle_sha256):
            assert filename == "drive-1.obd2.zip"
            assert bundle_sha256 == "0" * 64
            events.append("bundle-verified")
            return True

        class Transition:
            def raise_if_lease_lost(self):
                return None

            async def prepare_logger(self):
                events.append("logger-ack")
                return obd_control.LoggerAck(
                    request_id="request-1",
                    state="ready",
                    ready_at_utc="2026-08-30T01:02:03Z",
                    drive_id="drive-1",
                    last_sample_at_utc="2026-08-30T01:02:02Z",
                    bundle_filename="drive-1.obd2.zip",
                    bundle_sha256="0" * 64,
                    error=None,
                )

            async def mark_obd_transfer_complete(self):
                events.append("obd-durable")

            async def capture_and_quiet(self):
                events.append("radios-quiet")

            async def verify_footage_quiet(self):
                self.raise_if_lease_lost()

            async def restore(self, **_kwargs):
                events.append("radios-restored")
                return True

        async def begin(**_kwargs):
            assert _kwargs["allow_zlink_rearm"] is True
            events.append("transition-claimed")
            return Transition()

        real_move = puller._move

        async def move(*args, **kwargs):
            events.append("footage-copy")
            return await real_move(*args, **kwargs)

        async def hand_screen_back(_address):
            assert events[-1] == "radios-restored"
            events.append("screen-cleanup")
            # An unavailable launcher must not consume the radio restore window.
            raise TimeoutError("launcher did not answer")

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        monkeypatch.setattr(puller, "read_logger_status", logger_status)
        monkeypatch.setattr(puller, "inventory_remote_bundles", obd_inventory)
        monkeypatch.setattr(puller, "sync_remote_bundles", obd_sync)
        monkeypatch.setattr(puller, "verified_bundle_matches", verified)
        monkeypatch.setattr(puller.radio_coordinator, "begin", begin)
        monkeypatch.setattr(puller, "_move", move)
        monkeypatch.setattr(puller, "display_url", lambda: "http://server/backup")
        monkeypatch.setattr(puller.adb, "hand_screen_back", hand_screen_back)
        await self._enable(
            **{
                "ingest.quiet_radios": True,
                "ingest.zlink_hotspot_rearm": True,
                "ingest.show_on_unit": True,
                "ingest.hand_screen_back": True,
            }
        )

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.OK
        assert events.index("logger-ack") < events.index("inventory:2")
        assert events.index("inventory:2") < events.index("obd-copy")
        assert events.index("obd-copy") < events.index("bundle-verified")
        assert events.index("bundle-verified") < events.index("obd-durable")
        assert events.index("obd-durable") < events.index("radios-quiet")
        assert events.index("radios-quiet") < events.index("footage-copy")
        assert inventories == 2, "checkpointed logger must not delay restoration with a catch-up"
        assert events[-2:] == ["radios-restored", "screen-cleanup"]

    async def test_lease_loss_after_commit_cancels_pull_before_card_reclaim(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import puller, radios
        from app.ingest.models import RunState

        holder = {}

        class Transition:
            def __init__(self, callback):
                self.callback = callback
                self.lost = False
                self.restored = False

            def raise_if_lease_lost(self):
                if self.lost:
                    raise puller.radio_coordinator.RadioTransitionError("test lease lost")

            async def mark_obd_transfer_complete(self):
                return None

            async def capture_and_quiet(self):
                return None

            async def verify_footage_quiet(self):
                self.raise_if_lease_lost()

            async def restore(self, **_kwargs):
                self.restored = True
                return True

        async def begin(**kwargs):
            transition = Transition(kwargs["lease_loss_callback"])
            holder["transition"] = transition
            return transition

        async def no_logger(_address, _path):
            return None

        async def no_obd(_address, _path):
            return []

        real_commit = puller.commit

        def lose_lease_after_commit(*args, **kwargs):
            committed = real_commit(*args, **kwargs)
            transition = holder["transition"]
            transition.lost = True
            transition.callback()
            return committed

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        monkeypatch.setattr(puller, "read_logger_status", no_logger)
        monkeypatch.setattr(puller, "inventory_remote_bundles", no_obd)
        monkeypatch.setattr(puller.radio_coordinator, "begin", begin)
        monkeypatch.setattr(puller, "commit", lose_lease_after_commit)
        await self._enable(
            **{
                "ingest.quiet_radios": True,
                "ingest.delete_after_verify": True,
            }
        )

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.PARTIAL
        assert result.files == len(unit.payload)
        assert result.bytes == sum(map(len, unit.payload.values()))
        assert "lease lost" in (result.error or "")
        assert unit.deleted == []
        assert holder["transition"].restored

    @pytest.mark.parametrize(
        "during_sweep,initially_growing", [(False, False), (True, False), (True, True)]
    )
    async def test_lost_quiet_proof_preserves_previously_committed_and_reclaimed_counts(
        self, db_session, unit, app_config, monkeypatch, during_sweep, initially_growing
    ):
        import asyncio
        from unittest.mock import AsyncMock

        from app.ingest import puller, radios
        from app.ingest.models import RunState

        names = list(unit.payload)
        if during_sweep:
            third = "20260812120200_camera_0.ts"
            unit.payload[third] = b"c" * 4096
            names.append(third)
        expected_names = names[:-1]
        reclaimed = asyncio.Event()
        checks = 0

        async def verify():
            nonlocal checks
            checks += 1
            if checks == len(names):
                await asyncio.wait_for(reclaimed.wait(), 1)
                raise puller.radio_coordinator.RadioTransitionError("quiet proof lost")

        transition = SimpleNamespace(
            raise_if_lease_lost=lambda: None,
            mark_obd_transfer_complete=AsyncMock(),
            capture_and_quiet=AsyncMock(),
            verify_footage_quiet=verify,
            restore=AsyncMock(return_value=True),
        )
        real_delete = puller.adb.delete_if_unchanged

        async def delete(*args):
            count = await real_delete(*args)
            if len(unit.deleted) == len(expected_names):
                reclaimed.set()
            return count

        async def inventory(_address, source):
            visible = (
                names[:1]
                if during_sweep and not initially_growing and unit.served["names"] is None
                else names
            )
            return [RemoteFile(name, len(unit.payload[name]), 0, source) for name in visible]

        async def drop_growing(_info, plan, _sources):
            if initially_growing and unit.served["names"] is None:
                # The second size check removes growing files from the transfer,
                # but those files are already included in the initial backlog.
                assert plan.backlog_files == len(names)
                plan.files[:] = [item for item in plan.files if item.name == names[0]]
                plan.active_skipped += len(names) - 1

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        monkeypatch.setattr(puller, "read_logger_status", AsyncMock(return_value=None))
        monkeypatch.setattr(puller, "inventory_remote_bundles", AsyncMock(return_value=[]))
        monkeypatch.setattr(puller, "_drop_still_growing", drop_growing)
        monkeypatch.setattr(puller.adb, "inventory", inventory)
        monkeypatch.setattr(puller.adb, "delete_if_unchanged", delete)
        monkeypatch.setattr(puller.radio_coordinator, "begin", AsyncMock(return_value=transition))
        await self._enable(
            **{
                "ingest.quiet_radios": True,
                "ingest.delete_after_verify": True,
                "ingest.chunk_size": 1,
                "ingest.sweep_passes": int(during_sweep),
                "ingest.rescue_partials": False,
            }
        )
        result = await puller.run_pull(trigger="manual")
        assert result.state is RunState.PARTIAL
        assert "quiet proof lost" in result.error
        assert result.files == len(expected_names)
        assert result.bytes == sum(len(unit.payload[name]) for name in expected_names)
        assert unit.deleted == expected_names
        assert unit.served["names"] == expected_names[-1:]
        assert not (app_config.footage_dir / names[-1]).exists()
        for name in expected_names:
            assert (app_config.footage_dir / name).read_bytes() == unit.payload[name]
        assert puller.get_status().backlog_files == 1
        assert puller.get_status().backlog_bytes == len(unit.payload[names[-1]])
        transition.restore.assert_awaited_once()

    async def test_quiesce_failure_restores_logger_and_holds_footage(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import obd_control, puller, radios
        from app.ingest.models import RunState

        events: list[str] = []

        async def logger_status(_address, _path):
            return {
                "schema_version": 2,
                "state": "ecu_online",
                "ownership_enabled": True,
                "capabilities": [obd_control.CAPABILITY],
            }

        class Transition:
            def raise_if_lease_lost(self):
                return None

            async def prepare_logger(self):
                events.append("quiesce-failed")
                raise RuntimeError("ack timeout")

            async def capture_and_quiet(self):
                events.append("unexpected-radio-change")

            async def restore(self, **_kwargs):
                events.append("request-cleared")
                return True

        async def begin(**_kwargs):
            return Transition()

        real_move = puller._move

        async def move(*args, **kwargs):
            events.append("footage-copy")
            return await real_move(*args, **kwargs)

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        monkeypatch.setattr(puller, "read_logger_status", logger_status)
        monkeypatch.setattr(puller.radio_coordinator, "begin", begin)
        monkeypatch.setattr(puller, "_move", move)
        await self._enable(**{"ingest.quiet_radios": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE
        assert unit.served["names"] is None
        assert events == ["quiesce-failed", "request-cleared"]

    async def test_an_idle_window_never_touches_the_radios(
        self, db_session, unit, app_config, monkeypatch
    ):
        """A card the library already holds is drained every thirty seconds for as long
        as the car sits there; flapping Bluetooth on each of those checks would make the
        feature worse than the contention it removes."""
        from app.ingest import adb, puller, radios
        from app.ingest.models import RunState

        monkeypatch.setattr(radios, "QUIET_AFTER_ONLINE_S", 0.0)
        monkeypatch.setattr(radios, "new_quieting_allowed", lambda: True)
        commands: list[str] = []

        async def shell(address, command, **kwargs):
            commands.append(command)
            return "1" if "bluetooth_on" in command else ""

        monkeypatch.setattr(adb, "shell", shell)

        async def no_watchdog(address, deadline_s, **kwargs):
            return None

        monkeypatch.setattr(radios, "_arm_watchdog", no_watchdog)
        await self._enable(**{"ingest.quiet_radios": False})

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        await self._enable(**{"ingest.quiet_radios": True})
        commands.clear()

        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE

        touched = [c for c in commands if "bluetooth" in c or "softap" in c]
        assert touched == [], f"an idle window touched the radios: {touched}"

    async def test_a_recording_that_grew_since_the_listing_is_left_for_next_time(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The camera is still writing it, whatever its mtime says.

        mtime is stamped by a hand-set clock onto a vfat card behind FUSE, where it has
        two-second granularity and need not advance on every write. Two sizes a moment
        apart are evidence instead: a file that grew between them is open right now, and
        copying it produces the one thing this design exists to prevent -- a recording
        that arrives looking complete and is not.
        """
        from app.ingest import adb, puller
        from app.ingest.models import RunState

        listings = {"n": 0}
        first = adb.inventory_all

        async def inventory_all(address, sources):
            listings["n"] += 1
            items = await first(address, sources)
            if listings["n"] == 1:
                return items
            # The second look finds one of them larger: still being recorded.
            return [
                RemoteFile(i.name, i.size + 4096, i.mtime, i.directory)
                if i.name == "20260812120000_camera_0.ts"
                else i
                for i in items
            ]

        monkeypatch.setattr(adb, "inventory_all", inventory_all)
        # Sweeps off: this test is about the growing check alone, and the fake above only
        # grows the file once, which a later sweep would (correctly) read as stable.
        await self._enable(**{"ingest.sweep_passes": 0})

        result = await puller.run_pull(trigger="manual")

        assert listings["n"] == 2, "the card was never looked at a second time"
        footage = app_config.footage_dir
        landed = sorted(path.name for path in footage.glob("*.ts"))
        assert landed == ["20260812120100_camera_0.ts"], (
            "the recording that was still growing was copied anyway"
        )
        assert result.state is RunState.OK

    async def test_a_recording_recycled_off_the_card_mid_run_is_dropped(
        self, db_session, unit, app_config, monkeypatch
    ):
        """A full card recycles the oldest file out from under a run, and that is how
        footage is permanently lost -- so it is dropped from the plan and said out loud
        rather than transferred into a failure."""
        from app.ingest import adb, puller
        from app.ingest.models import RunState

        listings = {"n": 0}
        first = adb.inventory_all

        async def inventory_all(address, sources):
            listings["n"] += 1
            items = await first(address, sources)
            if listings["n"] == 1:
                return items
            return [i for i in items if i.name != "20260812120000_camera_0.ts"]

        monkeypatch.setattr(adb, "inventory_all", inventory_all)
        await self._enable()

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.OK
        landed = sorted(path.name for path in app_config.footage_dir.glob("*.ts"))
        assert landed == ["20260812120100_camera_0.ts"]

    async def test_a_staged_file_of_the_wrong_size_says_so_before_discarding_it(
        self, tmp_path, monkeypatch
    ):
        """The one place a recording that never lands would vanish without trace.

        The window ends, the operator sees a hole in the footage, and nothing anywhere
        explains it -- the same shape of silent failure this project has already been
        bitten by twice.
        """
        from app.ingest import puller

        staging = tmp_path / "staging"
        footage = tmp_path / "footage"
        staging.mkdir()
        footage.mkdir()
        (staging / "20260812120000_camera_0.ts").write_bytes(b"x" * 50)

        logged: list[tuple[str, dict]] = []

        class Recorder:
            def __getattr__(self, level):
                def emit(message, **kwargs):
                    logged.append((message, kwargs))

                return emit

        monkeypatch.setattr(puller, "log", Recorder())

        committed = puller.commit(staging, footage, {"20260812120000_camera_0.ts": 100})

        assert committed == []
        assert list(staging.iterdir()) == [], "the short file was left in staging"
        said = [kwargs for message, kwargs in logged if "discarding" in message]
        assert said, f"the discard was silent: {logged}"
        assert said[0]["listed_bytes"] == 100
        assert said[0]["staged_bytes"] == 50

    async def test_a_slow_webhook_does_not_delay_the_first_byte(
        self, db_session, unit, app_config, monkeypatch
    ):
        """A ten-second httpx timeout used to sit between a decided transfer and its start.

        The one failure this has in practice -- an unreachable webhook host -- is precisely
        the one that takes the full ten seconds, and at 34 MB/s that is 340 MB of footage
        left on the card so a notification could go out marginally sooner.
        """
        from app.ingest import adb, puller
        from app.ingest.models import RunState

        order: list[str] = []
        launched = adb.launch_listener

        async def slow_report(event, **kwargs):
            if event != "started":
                return
            await asyncio.sleep(0.3)
            order.append("webhook")

        async def launch(address, source, names, *, port, timeout_s):
            order.append("listener")
            return await launched(address, source, names, port=port, timeout_s=timeout_s)

        monkeypatch.setattr(puller, "report_event", slow_report)
        monkeypatch.setattr(adb, "launch_listener", launch)
        await self._enable()

        result = await puller.run_pull(trigger="manual")
        await _settle()

        assert result.state is RunState.OK
        assert order == ["listener", "webhook"], "the transfer waited for the notification"

    async def test_the_local_checks_overlap_the_card_listing(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Not one of them needs the card, and they used to wait for it anyway.

        Two database reads and a walk of the staging directory on what is a hard NFS mount
        in the deployment, run in series between the listing and the first byte purely
        because of the order they were written in.
        """
        from app.ingest import adb, puller
        from app.ingest.models import RunState

        order: list[str] = []
        listed = adb.inventory
        looked_up = puller._deliberately_removed

        async def inventory(address, source):
            order.append("card:start")
            await asyncio.sleep(0.05)
            order.append("card:end")
            return await listed(address, source)

        async def removed():
            order.append("database")
            return await looked_up()

        monkeypatch.setattr(adb, "inventory", inventory)
        monkeypatch.setattr(puller, "_deliberately_removed", removed)
        await self._enable()

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        assert order.index("database") < order.index("card:end"), (
            "the local checks waited for the head unit to answer"
        )

    async def test_an_idle_window_collects_the_checks_it_never_needed(
        self, db_session, unit, app_config
    ):
        """Nothing to copy, so the safety check and the staging clean are never awaited.

        They still have to be collected, or a short run leaves tasks complaining about
        results nobody retrieved.
        """
        from app.ingest import puller
        from app.ingest.models import RunState

        await self._enable()
        assert (await puller.run_pull(trigger="manual")).state is RunState.OK

        second = await puller.run_pull(trigger="manual")

        assert second.state is RunState.IDLE
        assert not [task for task in puller._side_tasks if not task.done()]

    async def test_the_unit_is_not_described_twice_when_the_poll_already_did(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The poll describes the unit one line before it starts the run.

        Re-deriving it inside the run meant a second `disconnect`/`connect` against a link
        that had only just been proven good, at the most expensive moment of the day.
        """
        from app.ingest import adb, puller
        from app.ingest.models import RunState, UnitInfo, UnitState

        calls = 0

        async def counting(address, override=""):
            nonlocal calls
            calls += 1
            return UnitInfo(address=address, state=UnitState.DEVICE, source="/src")

        monkeypatch.setattr(adb, "describe", counting)
        await self._enable()

        known = UnitInfo(
            address="127.0.0.1:5555",
            state=UnitState.DEVICE,
            source="/storage/Tfcard/DCIM/Video",
        )
        result = await puller.run_pull(trigger="manual", info=known)

        assert result.state is RunState.OK
        assert calls == 0, "the run re-described a unit the caller had already described"

    async def test_the_car_is_sent_to_the_address_the_dashboard_was_opened_on(
        self, db_session, unit, app_config, monkeypatch
    ):
        """The one address a bridged container cannot discover about itself.

        Also: coming home with nothing new must not hijack the head unit's display.
        """
        from app.ingest import adb, origin, puller
        from app.ingest.models import RunState

        shown: list[str] = []

        async def record(address, url):
            shown.append(url)

        async def in_front_once_shown(address):
            # The display path now looks before it opens; a page already showing is never
            # reloaded. Model a unit that shows nothing until told to.
            return bool(shown)

        monkeypatch.setattr(adb, "show_url", record)
        monkeypatch.setattr(adb, "chrome_is_foreground", in_front_once_shown)
        origin.reset_for_tests()
        await origin.remember("http", "192.168.1.16:8199")
        await self._enable(**{"ingest.show_on_unit": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        await _settle()
        assert shown == ["http://192.168.1.16:8199/backup?kiosk=1"]

        shown.clear()
        assert (await puller.run_pull(trigger="manual")).state is RunState.IDLE
        await _settle()
        assert shown == [], "an idle window took the car's screen over for nothing"

    async def test_an_explicit_address_wins_over_the_learned_one(
        self, db_session, unit, app_config, monkeypatch
    ):
        """For a reverse proxy whose hostname the head unit cannot resolve."""
        from app.ingest import adb, origin, puller
        from app.ingest.models import RunState

        shown: list[str] = []

        async def record(address, url):
            shown.append(url)

        async def in_front_once_shown(address):
            return bool(shown)

        monkeypatch.setattr(adb, "show_url", record)
        monkeypatch.setattr(adb, "chrome_is_foreground", in_front_once_shown)
        origin.reset_for_tests()
        await origin.remember("https", "dashcam.example.com")
        await self._enable(
            **{
                "ingest.show_on_unit": True,
                "ingest.unit_display_url": "http://192.168.1.16:8199/backup",
            }
        )

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        await _settle()
        assert shown == ["http://192.168.1.16:8199/backup?kiosk=1"]

    async def test_a_transfer_still_runs_when_the_address_is_not_known_yet(
        self, db_session, unit, app_config, monkeypatch
    ):
        """Nobody has opened the dashboard since this process started. Copy anyway."""
        from app.ingest import adb, origin, puller
        from app.ingest.models import RunState

        async def fail(address, url):
            raise AssertionError("the car was sent to an address nobody knows")

        monkeypatch.setattr(adb, "show_url", fail)
        origin.reset_for_tests()
        await self._enable(**{"ingest.show_on_unit": True})

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        await _settle()

    async def test_the_car_screen_is_left_alone_unless_asked_for(
        self, db_session, unit, app_config, monkeypatch
    ):
        from app.ingest import adb, origin, puller
        from app.ingest.models import RunState

        async def fail(address, url):
            raise AssertionError("the head unit's screen was taken over without being asked")

        monkeypatch.setattr(adb, "show_url", fail)
        origin.reset_for_tests()
        await origin.remember("http", "192.168.1.16:8199")
        await self._enable()

        assert (await puller.run_pull(trigger="manual")).state is RunState.OK
        await _settle()

    async def test_disabled_does_nothing_at_all(self, db_session, unit):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        result = await run_pull(trigger="manual")

        assert result.state is RunState.DISABLED
        assert unit.served["names"] is None, "the head unit was contacted while disabled"

    async def test_deleting_from_the_card_only_covers_committed_files(
        self, db_session, unit, app_config
    ):
        from app.ingest.models import RunState
        from app.ingest.puller import run_pull

        await self._enable(**{"ingest.delete_after_verify": True})
        result = await run_pull(trigger="manual")

        assert result.state is RunState.OK
        assert sorted(unit.deleted) == sorted(unit.payload)

    async def test_chunked_progressive_commit_and_reclaim_on_interrupted_pull(
        self, db_session, unit, app_config, monkeypatch
    ):
        """When a transfer is interrupted, previously completed chunks are already committed
        to footage and reclaimed from the card, so they are not re-downloaded next run."""
        from app.ingest import puller, transport
        from app.ingest.models import RunState

        unit.payload.clear()
        unit.payload.update(
            {
                "20260903120000_camera_0.ts": b"X" * 1000,
                "20260903120100_camera_0.ts": b"Y" * 1000,
                "20260903120200_camera_0.ts": b"Z" * 1000,
                "20260903120300_camera_0.ts": b"W" * 1000,
            }
        )
        await self._enable(
            **{
                "ingest.delete_after_verify": True,
                "ingest.chunk_size": 2,
            }
        )

        existing_receive = puller.transport.receive
        calls = {"count": 0}

        def failing_receive(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                res = transport.TransferResult()
                res.error = "Connection reset by peer"
                res.complete = False
                return res
            return existing_receive(*args, **kwargs)

        monkeypatch.setattr(puller.transport, "receive", failing_receive)

        result = await puller.run_pull(trigger="manual")

        assert result.state is RunState.PARTIAL
        assert result.files == 2
        assert sorted(unit.deleted) == [
            "20260903120000_camera_0.ts",
            "20260903120100_camera_0.ts",
        ]
        footage = app_config.footage_dir
        assert (footage / "20260903120000_camera_0.ts").exists()
        assert (footage / "20260903120100_camera_0.ts").exists()

        monkeypatch.setattr(puller.transport, "receive", existing_receive)
        unit.deleted.clear()
        for name in ["20260903120000_camera_0.ts", "20260903120100_camera_0.ts"]:
            del unit.payload[name]

        second_result = await puller.run_pull(trigger="manual")
        assert second_result.state is RunState.OK
        assert second_result.files == 2
        assert sorted(unit.deleted) == [
            "20260903120200_camera_0.ts",
            "20260903120300_camera_0.ts",
        ]
        assert (footage / "20260903120200_camera_0.ts").exists()
        assert (footage / "20260903120300_camera_0.ts").exists()


class TestTheShellIsNotCachedIntoABlankScreen:
    """`index.html` is the only unhashed file in the build, and that makes it dangerous.

    Nothing here used to send `Cache-Control` at all, and "no header" does not mean "do not
    cache" — browsers fall back to a heuristic fraction of the file's age. So a shell that
    had been deployed a while was served from cache without revalidating, and since every
    page is a content-hashed lazy chunk, it asked for filenames the new build no longer
    had. The 404 unmounted React to a white screen, and a manual refresh "fixed" it only
    because refreshing forces the revalidation that should never have been skipped.
    """

    @pytest.fixture(autouse=True)
    def _needs_spa(self):
        from app.main import FRONTEND_DIST

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

    async def test_the_shell_must_be_revalidated(self, client):
        response = await client.get("/backup")

        assert response.headers["cache-control"] == "no-cache"

    async def test_the_root_is_the_same(self, client):
        assert (await client.get("/")).headers["cache-control"] == "no-cache"

    async def test_hashed_assets_are_cached_hard(self, client):
        """Otherwise revalidating the shell every navigation refetches the whole app."""
        import re

        shell = (await client.get("/")).text
        match = re.search(r"/assets/(index-[A-Za-z0-9_-]+\.js)", shell)
        assert match, "no hashed entry chunk in the shell"

        response = await client.get(f"/assets/{match.group(1)}")

        assert response.status_code == 200
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"

    async def test_revalidating_costs_about_a_kilobyte(self, client):
        """`no-cache` is not `no-store`, and what it costs has to stay negligible.

        Only a full page load fetches the shell at all — moving between pages is
        client-side routing — so this is the whole price of never seeing a white screen.
        """
        response = await client.get("/")

        assert response.status_code == 200
        assert len(response.content) < 8_000, "the shell has grown enough to be worth caching"


async def test_car_screen_retries_until_chrome_is_visible(monkeypatch):
    from app.ingest import adb, puller

    attempts: list[str] = []

    async def show(address, url):
        attempts.append(url)
        return ""

    async def foreground(address):
        return len(attempts) == 2

    monkeypatch.setattr(adb, "show_url", show)
    monkeypatch.setattr(adb, "chrome_is_foreground", foreground)
    monkeypatch.setattr(puller, "DISPLAY_RETRY_DELAYS_S", (0.0, 0.0, 0.0))
    # Awaited directly, so the hold -- which only ends when the transfer cancels the task --
    # must be off for this to return at all.
    monkeypatch.setattr(puller, "_hold_page_foreground", lambda: False)

    await puller._show_backup_page_during_transfer("u:5555", "http://nas:8199/backup")

    assert len(attempts) == 2


async def _run_hold(puller, ticks: int = 30):
    """Run the show-and-hold task for a few scheduler turns, then cancel it as the
    transfer's end would."""
    import asyncio

    task = asyncio.create_task(
        puller._show_backup_page_during_transfer("u:5555", "http://nas:8199/backup")
    )
    for _ in range(ticks):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() or task.done()


async def test_car_screen_is_put_back_when_covered(monkeypatch):
    """Zlink raises its dashboard over the page mid-backup. The hold notices on its next
    check and opens the page again by URL -- one re-open for the one time it was covered,
    none while it stays visible -- and the task stops cleanly when the transfer cancels it.
    """
    from app.ingest import adb, puller

    shows: list[str] = []
    checks = {"n": 0}

    async def show(address, url):
        shows.append(url)
        return ""

    async def foreground(address):
        checks["n"] += 1
        # Not showing before the first open (check 1); visible after it (check 2);
        # covered by Zlink on a hold tick (check 3); visible again once re-opened.
        return checks["n"] not in (1, 3)

    monkeypatch.setattr(adb, "show_url", show)
    monkeypatch.setattr(adb, "chrome_is_foreground", foreground)
    monkeypatch.setattr(puller, "DISPLAY_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(puller, "HOLD_FOREGROUND_INTERVAL_S", 0.0)
    monkeypatch.setattr(puller, "HOLD_REOPEN_MIN_S", 0.0)
    monkeypatch.setattr(puller, "_hold_page_foreground", lambda: True)

    await _run_hold(puller)

    assert shows == ["http://nas:8199/backup"] * 2, "initial open plus exactly one re-open"


async def test_car_screen_is_not_reopened_when_it_is_already_showing(monkeypatch):
    """The refresh the operator watched: the poller re-runs about once a minute with the
    engine idling, and each run fired the open unconditionally -- a reload every time."""
    from app.ingest import adb, puller

    shows: list[str] = []

    async def show(address, url):
        shows.append(url)
        return ""

    async def foreground(address):
        return True

    monkeypatch.setattr(adb, "show_url", show)
    monkeypatch.setattr(adb, "chrome_is_foreground", foreground)
    monkeypatch.setattr(puller, "DISPLAY_RETRY_DELAYS_S", (0.0, 0.0, 0.0))
    monkeypatch.setattr(puller, "HOLD_FOREGROUND_INTERVAL_S", 0.0)
    monkeypatch.setattr(puller, "_hold_page_foreground", lambda: True)

    await _run_hold(puller)

    assert shows == [], "a page that is already showing must never be reloaded"


async def test_car_screen_reopens_are_rate_limited(monkeypatch):
    """Even if the foreground check is wrong every tick, re-opens are capped: the backstop
    that turns a bad answer into one reload a minute rather than one every eight seconds."""
    from app.ingest import adb, puller

    shows: list[str] = []
    checks = {"n": 0}

    async def show(address, url):
        shows.append(url)
        return ""

    async def foreground(address):
        checks["n"] += 1
        # Visible right after the initial open, then "covered" forever.
        return checks["n"] == 2

    monkeypatch.setattr(adb, "show_url", show)
    monkeypatch.setattr(adb, "chrome_is_foreground", foreground)
    monkeypatch.setattr(puller, "DISPLAY_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(puller, "HOLD_FOREGROUND_INTERVAL_S", 0.0)
    monkeypatch.setattr(puller, "HOLD_REOPEN_MIN_S", 1000.0)
    monkeypatch.setattr(puller, "_hold_page_foreground", lambda: True)

    await _run_hold(puller, ticks=60)

    assert shows == ["http://nas:8199/backup"] * 2, "initial open plus one capped re-open"


async def test_car_screen_hold_is_off_by_default_without_settings(monkeypatch):
    """With the hold off the function returns after the initial open, exactly as before."""
    from app.ingest import adb, puller

    shows: list[str] = []

    async def show(address, url):
        shows.append(url)
        return ""

    async def foreground(address):
        return bool(shows)

    monkeypatch.setattr(adb, "show_url", show)
    monkeypatch.setattr(adb, "chrome_is_foreground", foreground)
    monkeypatch.setattr(puller, "DISPLAY_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(puller, "_hold_page_foreground", lambda: False)

    await puller._show_backup_page_during_transfer("u:5555", "http://nas:8199/backup")

    assert shows == ["http://nas:8199/backup"]


class TestTheCarScreenTestButton:
    """Firing the head unit's screen by hand, because the real thing is unobservable.

    It only fires when a transfer has files to copy, and a card with nothing new on it is
    the steady state — so confirming it works otherwise means waiting for the car to arrive
    carrying footage and catching a sixty-second window.
    """

    async def _enable(self, **values):
        from app.core.settings_service import get_settings_service

        await get_settings_service().set_many({"ingest.enabled": True, **values})

    async def test_it_reports_success_and_hides_the_key(self, db_session, monkeypatch, client):
        from app.ingest import adb, origin

        shown: list[str] = []

        async def record(address, url):
            shown.append(url)
            return ""

        monkeypatch.setattr(adb, "show_url", record)
        monkeypatch.setattr(adb, "chrome_is_foreground", _true)
        monkeypatch.setattr(adb, "is_listening", lambda address: _true())
        origin.reset_for_tests()
        await self._enable(**{"ingest.unit_adb_address": "10.0.0.5:5555"})
        await client.put(
            "/api/settings",
            json={"values": {"security.api_key": "iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"}},
        )
        await origin.remember("http", "192.168.1.16:8199")

        response = await client.post("/api/ingest/show-test")

        assert response.status_code == 200
        # The unit gets the real key...
        assert shown == [
            "http://192.168.1.16:8199/backup?kiosk=1&k=iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"
        ]
        # ...and the screen the operator is looking at does not.
        assert response.json()["url"] == "http://192.168.1.16:8199/backup?kiosk=1&k=<key>"

    async def test_it_says_so_when_the_address_is_not_known(self, db_session, monkeypatch, client):
        from app.ingest import origin

        origin.reset_for_tests()
        await self._enable()
        await client.put("/api/settings", json={"values": {"ingest.learned_origin": ""}})

        response = await client.post("/api/ingest/show-test")

        assert response.status_code == 409
        assert "does not know its own address" in response.json()["detail"]

    async def test_it_says_so_when_the_car_is_not_here(self, db_session, monkeypatch, client):
        from app.ingest import adb, origin

        monkeypatch.setattr(adb, "is_listening", lambda address: _false())
        origin.reset_for_tests()
        await self._enable(**{"ingest.unit_adb_address": "10.0.0.5:5555"})
        await origin.remember("http", "192.168.1.16:8199")

        response = await client.post("/api/ingest/show-test")

        assert response.status_code == 409
        assert "Nothing is answering" in response.json()["detail"]

    async def test_a_unit_with_no_browser_is_reported_rather_than_swallowed(
        self, db_session, monkeypatch, client
    ):
        """The transfer path deliberately ignores this. The test button must not."""
        from app.ingest import adb, origin

        async def refuse(address, url):
            return "The head unit refused to open it: Error: Activity not started"

        monkeypatch.setattr(adb, "show_url", refuse)
        monkeypatch.setattr(adb, "is_listening", lambda address: _true())
        origin.reset_for_tests()
        await self._enable(**{"ingest.unit_adb_address": "10.0.0.5:5555"})
        await origin.remember("http", "192.168.1.16:8199")

        response = await client.post("/api/ingest/show-test")

        assert response.status_code == 502
        assert "Activity not started" in response.json()["detail"]


class TestIngestWebhook:
    async def test_webhook_triggers_run(self, db_session, monkeypatch, client):
        import asyncio

        from app.ingest import puller, status

        status.reset_status_for_tests()
        started_triggers: list[str] = []

        completed = asyncio.get_running_loop().create_future()
        completed.set_result(None)

        def fake_start_run(*, trigger="manual", **kwargs):
            started_triggers.append(trigger)
            return completed

        monkeypatch.setattr(puller, "start_run", fake_start_run)

        try:
            response = await client.post(
                "/api/ingest/webhook",
                json={"trigger": "obd_app_ignition_off", "vehicle_id": "test_car"},
            )
            assert response.status_code == 200
            data = response.json()
            assert data["started"] is True
            assert data["already_running"] is False
            assert started_triggers == ["obd_app_ignition_off"]
        finally:
            status.reset_status_for_tests()

    async def test_webhook_when_already_running_returns_ok_not_409(
        self, db_session, monkeypatch, client
    ):
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        st = get_status()
        assert st.try_begin()

        try:
            response = await client.post("/api/ingest/webhook")
            assert response.status_code == 200
            data = response.json()
            assert data["started"] is False
            assert data["already_running"] is True
        finally:
            reset_status_for_tests()


class TestSleepCountdownAndPrediction:
    def test_sleep_countdown_remaining_and_ignition_states(self):
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()

            # Offline -> None
            assert status.sleep_countdown_remaining_s() is None

            # Online, ignition on -> full window (1200s)
            status.set_unit_online(True)
            status.set_ignition_state("on")
            status.set_sleep_window(1200)
            assert status.sleep_countdown_remaining_s() == 1200.0

            # Ignition goes off -> monotonic countdown starts
            status.set_ignition_state("off")
            rem1 = status.sleep_countdown_remaining_s()
            assert rem1 is not None and 1199.0 <= rem1 <= 1200.0

            # Monotonic time advances by 100 seconds
            status.ignition_off_monotonic = time.monotonic() - 100.0
            rem2 = status.sleep_countdown_remaining_s()
            assert rem2 is not None and 1099.0 <= rem2 <= 1101.0

            # Countdown expires -> clamps to 0.0
            status.ignition_off_monotonic = time.monotonic() - 1500.0
            assert status.sleep_countdown_remaining_s() == 0.0

            # Unit goes offline -> resets to None
            status.set_unit_online(False)
            assert status.sleep_countdown_remaining_s() is None
        finally:
            reset_status_for_tests()

    def test_rewriting_the_window_restarts_the_countdown(self):
        """Observed live: the dashboard sat on ``0s`` while the unit had five minutes left.

        The unit counts from when its property was written. The app counted from
        ignition-off, so once a backup widened the window to 1200 s and then restored the
        300 s idle one, more than 300 s had already passed since the ignition went off and
        the countdown floored at zero for the rest of the park.
        """
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_ignition_state("off")
            # Twelve minutes since the ignition went off, mid-backup on the wide window.
            status.ignition_off_monotonic = time.monotonic() - 722.0
            status.set_sleep_window(1200, restarted=True)
            status.sleep_window_started_monotonic = status.ignition_off_monotonic

            remaining = status.sleep_countdown_remaining_s()
            assert remaining is not None and 477.0 <= remaining <= 479.0

            # The transfer ends and the idle window is written back.
            status.set_sleep_window(300, restarted=True)

            restored = status.sleep_countdown_remaining_s()
            assert restored is not None and 299.0 <= restored <= 300.0, (
                "the unit restarted its countdown at the write, so the app must too"
            )
        finally:
            reset_status_for_tests()

    def test_reading_the_same_window_back_does_not_extend_it(self):
        """Finding the property already correct changes nothing on the unit."""
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_ignition_state("off")
            # Ignition went off first, the window was written after it: the unit is
            # counting from the write.
            status.ignition_off_monotonic = time.monotonic() - 400.0
            status.set_sleep_window(300, restarted=True)
            status.sleep_window_started_monotonic = time.monotonic() - 120.0

            status.set_sleep_window(300)

            remaining = status.sleep_countdown_remaining_s()
            assert remaining is not None and 179.0 <= remaining <= 181.0
        finally:
            reset_status_for_tests()

    def test_a_window_that_changed_re_anchors_even_without_the_flag(self):
        """The on-unit app writes this property too, and reports only the value."""
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_ignition_state("off")
            status.ignition_off_monotonic = time.monotonic() - 400.0
            status.set_sleep_window(300, restarted=True)
            status.sleep_window_started_monotonic = time.monotonic() - 280.0

            # Observed from the OBD app's status.json, with no write of our own.
            status.set_sleep_window(1200)

            remaining = status.sleep_countdown_remaining_s()
            assert remaining is not None and 1199.0 <= remaining <= 1200.0
        finally:
            reset_status_for_tests()

    def test_the_watchdog_is_handed_the_countdowns_age_not_the_ignitions(self):
        """The reverse of what an earlier version of this test asserted.

        It held that the watchdog's anchor must stay on ignition-off so it would not fire
        late. Live, that was the wrong direction: a top-up twenty minutes into a park was
        handed twenty minutes of elapsed time against a window it had just rewritten,
        concluded the unit had already slept, and fired on its first poll mid-transfer --
        which the server read as its watchdog vanishing and aborted a healthy run over,
        six times in fifteen minutes. The countdown restarts on the write, so its age is
        what the watchdog needs. Ignition-off is still recorded; it is just not the anchor.
        """
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_ignition_state("off")
            status.ignition_off_monotonic = time.monotonic() - 1100.0

            # The bulk upload widened the window a moment ago: the countdown is young.
            status.set_sleep_window(900, restarted=True)

            assert status.sleep_countdown_elapsed_s() <= 1, (
                "aim at the write, or the watchdog decides sleep is already behind it"
            )
            assert 1095 <= status.ignition_off_elapsed_s() <= 1105
        finally:
            reset_status_for_tests()

    def test_the_countdowns_age_is_ignition_off_when_nothing_was_written_since(self):
        """A write before ignition-off does not start a countdown; ignition-off does."""
        import time

        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_sleep_window(300, restarted=True)
            status.sleep_window_started_monotonic = time.monotonic() - 600.0
            status.set_ignition_state("off")
            status.ignition_off_monotonic = time.monotonic() - 40.0

            assert 38 <= status.sleep_countdown_elapsed_s() <= 42
        finally:
            reset_status_for_tests()

    def test_sleep_window_prediction_will_pass(self):
        import time

        from app.ingest.models import Phase
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_sleep_window(1200)
            status.set_ignition_state("off")
            status.ignition_off_monotonic = time.monotonic()

            assert status.try_begin()
            status.set_phase(Phase.TRANSFERRING)
            status.bytes_total = 100_000_000
            status.bytes_done = 0

            # Fake recent samples: 20 MB/s speed (takes 5.0 seconds for 100 MB)
            now = time.monotonic()
            status._samples.append((now - 1.0, 0))
            status._samples.append((now, 20_000_000))
            assert status.speed_recent_mbs() == 20.0
            assert status.eta_seconds() == 5.0

            pred = status.sleep_window_prediction()
            assert pred is not None
            assert pred["will_pass"] is True
            assert 1190.0 <= pred["headroom_s"] <= 1200.0
            assert pred["estimated_duration_s"] == 5.0
            assert "Will complete with" in pred["summary"]
            assert "headroom before sleep" in pred["summary"]

            snapshot = status.snapshot()
            assert snapshot["sleep_window_seconds"] == 1200
            # An internal watchdog estimate is not evidence of a current vendor timer.
            # Public prediction requires a fresh same-boot ACC edge (covered separately).
            assert snapshot["sleep_countdown_remaining_s"] is None
            assert snapshot["ignition_state"] == "unknown"
            assert snapshot["sleep_countdown_source"] == "unknown"
            assert snapshot["sleep_window_prediction"] is None
        finally:
            reset_status_for_tests()

    def test_sleep_window_prediction_exceeds_window(self):
        import time

        from app.ingest.models import Phase
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        try:
            status = get_status()
            status.set_unit_online(True)
            status.set_sleep_window(300)
            status.set_ignition_state("off")
            status.ignition_off_monotonic = time.monotonic()

            assert status.try_begin()
            status.set_phase(Phase.TRANSFERRING)
            # 10 GB at 5 MB/s = 2000s, window is only 300s
            status.bytes_total = 10_000_000_000
            status.bytes_done = 0

            now = time.monotonic()
            status._samples.append((now - 1.0, 0))
            status._samples.append((now, 5_000_000))
            assert status.eta_seconds() == 2000.0

            pred = status.sleep_window_prediction()
            assert pred is not None
            assert pred["will_pass"] is False
            assert pred["headroom_s"] < 0
            assert "Exceeds sleep window by" in pred["summary"]
        finally:
            reset_status_for_tests()

    async def test_webhook_arms_ignition_off_countdown(self, monkeypatch):
        import asyncio

        from app.api.routes.ingest import ingest_webhook
        from app.api.schemas import IngestWebhookRequest
        from app.ingest import puller, status

        status.reset_status_for_tests()
        try:
            completed = asyncio.get_running_loop().create_future()
            completed.set_result(None)
            monkeypatch.setattr(puller, "start_run", lambda **kwargs: completed)

            st = status.get_status()
            st.set_unit_online(True)
            st.set_ignition_state("on")
            assert st.ignition_state == "on"

            response = await ingest_webhook(
                IngestWebhookRequest(trigger="obd_app_ignition_off", vehicle_id="test_car")
            )
            assert response.started is True
            assert st.ignition_state == "off"
            assert st.ignition_off_monotonic is not None
            rem = st.sleep_countdown_remaining_s()
            assert rem is not None and 1195.0 <= rem <= 1200.0
        finally:
            status.reset_status_for_tests()


async def _true() -> bool:
    return True


async def _false() -> bool:
    return False


class TestTheCarsUrlChangesWithTheBuild:
    """`Cache-Control` on the shell cannot reach a copy a browser already holds.

    Which is exactly the client that matters here. Observed on the live unit: Chrome kept
    an `index.html` from before the header existed, requested `Backup-E4HX69ll.js` and
    `ui-RYhSyzFl.js`, got two 404s and rendered a white screen — in a vehicle, where there
    is nobody to press refresh. A new build has to mean a new URL.
    """

    @pytest.fixture(autouse=True)
    def _forget(self):
        from app.ingest import origin

        origin.reset_for_tests()
        origin.set_build_tag("")
        yield
        origin.set_build_tag("")

    async def test_a_new_build_is_a_new_url(self, client):
        from app.ingest import origin

        await origin.remember("http", "192.168.1.16:8199")

        origin.set_build_tag("aaaaaaaa")
        before = origin.backup_url()
        origin.set_build_tag("bbbbbbbb")
        after = origin.backup_url()

        assert before == "http://192.168.1.16:8199/backup?v=aaaaaaaa&kiosk=1"
        assert after != before, "the head unit would have been sent to its cached shell"

    async def test_the_key_still_rides_alongside_it(self, client):
        from app.ingest import origin

        await client.put(
            "/api/settings",
            json={"values": {"security.api_key": "iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"}},
        )
        await origin.remember("http", "192.168.1.16:8199")
        origin.set_build_tag("aaaaaaaa")

        url = origin.backup_url()

        assert url == (
            "http://192.168.1.16:8199/backup?v=aaaaaaaa&kiosk=1&k=iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"
        )
        from app.ingest.adb import is_safe_url

        assert is_safe_url(url), "the control channel would refuse to open it"

    async def test_the_fingerprint_survives_the_key_being_stripped(self, client):
        """The redirect drops `k` and must keep everything else, or the cache-bust is lost."""
        from app.main import FRONTEND_DIST

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

        key = "iL9nQm3xWvB7tR2kZ4pY6hJ8sD5fG1aC"
        await _configure_account_for_key(client, key)

        response = await client.get(
            "/backup", params={"k": key, "v": "aaaaaaaa"}, follow_redirects=False
        )

        assert response.status_code == 303
        assert response.headers["location"] == "/backup?v=aaaaaaaa"

    async def test_the_real_build_tag_is_a_stable_fingerprint(self):
        """Same shell, same tag — or every restart would push a fresh load at the car."""
        from app.main import FRONTEND_DIST, _build_tag

        if not FRONTEND_DIST.is_dir():
            pytest.skip("the SPA is not built in this tree")

        index = FRONTEND_DIST / "index.html"

        assert _build_tag(index) == _build_tag(index)
        assert len(_build_tag(index)) == 8


async def _configure_account_for_key(client, key: str) -> None:
    response = await client.put(
        "/api/auth/credential", json={"username": "joshua", "password": "correct-horse-battery"}
    )
    assert response.status_code == 204, response.text
    assert (
        await client.put("/api/settings", json={"values": {"security.require_login": True}})
    ).status_code == 200
    assert (
        await client.put("/api/settings", json={"values": {"security.api_key": key}})
    ).status_code == 200
    assert (await client.post("/api/auth/logout")).status_code == 204
    client.cookies.clear()


class TestDisabledPollerRadioRecovery:
    async def test_disabled_without_pending_transition_never_contacts_the_unit(self, monkeypatch):
        from app.ingest import adb, radio_coordinator
        from app.ingest.poller import IngestPoller

        async def no_pending():
            return None

        async def contacted(_address):
            raise AssertionError("disabled poller contacted the unit without durable recovery")

        monkeypatch.setattr(radio_coordinator, "pending_recovery_address", no_pending)
        monkeypatch.setattr(adb, "is_listening", contacted)

        assert not await IngestPoller()._recover_pending_while_disabled()

    async def test_disabled_poller_reconciles_pending_transition_on_next_arrival(self, monkeypatch):
        from app.ingest import adb, puller, radio_coordinator
        from app.ingest.poller import IngestPoller

        probes: list[str] = []
        recovery_steps: list[str] = []

        async def pending():
            return "last-known:5555"

        async def listening(address):
            probes.append(address)
            return address == "last-known:5555"

        async def widen(address):
            recovery_steps.append(f"widen:{address}")
            return True

        async def reconcile(*, address):
            recovery_steps.append(f"reconcile:{address}")
            return True

        poller = IngestPoller()
        monkeypatch.setattr(poller, "_address", lambda: "configured:5555")
        monkeypatch.setattr(radio_coordinator, "pending_recovery_address", pending)
        monkeypatch.setattr(radio_coordinator, "reconcile_pending", reconcile)
        monkeypatch.setattr(adb, "is_listening", listening)
        monkeypatch.setattr(puller, "widen_sleep_window", widen)

        assert await poller._recover_pending_while_disabled()
        assert probes == ["configured:5555", "last-known:5555"]
        assert recovery_steps == [
            "widen:last-known:5555",
            "reconcile:last-known:5555",
        ]

    async def test_feature_gate_runs_pending_recovery_ticker_before_sleep(self, monkeypatch):
        from app.ingest.poller import IngestPoller

        poller = IngestPoller()
        poller._running = True
        calls: list[str] = []

        async def recover():
            calls.append("recover")
            poller._running = False
            return True

        async def no_wait(_delay):
            calls.append("sleep")

        monkeypatch.setattr(poller, "_enabled", lambda: False)
        monkeypatch.setattr(poller, "_recover_pending_while_disabled", recover)
        monkeypatch.setattr("app.ingest.poller.asyncio.sleep", no_wait)

        await poller._loop()
        assert calls == ["recover", "sleep"]


class TestDrainingWhileTheCarIsStillHere:
    """A window is not over when the first pull finishes.

    The poller used to fire once on arrival and then sit idle for as long as the unit
    stayed on the network. Everything that made that expensive is ordinary: the segment
    being recorded when the plan is drawn is skipped on purpose, the camera closes another
    every five minutes and writes ~2 MB/s throughout, and a run the link cut short has
    files it never reached. All of it waited for the next window — the next time somebody
    drove. One measured run moved 13.5 GB over seven minutes, leaving ~840 MB behind with
    the car still sitting on the driveway.
    """

    def _poller(self):
        from app.ingest.poller import IngestPoller

        poller = IngestPoller()
        poller._was_online = True
        return poller

    def _status(self, state):
        from app.ingest.status import IngestStatus

        status = IngestStatus()
        status.state = state
        return status

    def _parked(self, state, *, remaining_s, ignition="off"):
        """A status whose unit is parked with this much of its sleep countdown left."""
        import time

        status = self._status(state)
        status.set_unit_online(True)
        status.ignition_state = ignition
        status.sleep_window_s = 300
        status.ignition_off_monotonic = time.monotonic() - (300.0 - remaining_s)
        return status

    def test_a_top_up_is_not_started_inside_the_last_moments_before_sleep(self):
        """A top-up no longer extends the window, so this one would only get cut off.

        It would quiet both radios, move a segment or two, and be interrupted by a sleep
        it could not postpone -- churn with nothing to show, and the next arrival collects
        the same files anyway.
        """
        from app.ingest.models import RunState

        poller = self._poller()
        status = self._parked(RunState.OK, remaining_s=30.0)

        assert poller._should_drain_again(status) is False

    def test_a_top_up_goes_ahead_with_time_to_finish(self):
        from app.ingest.models import RunState

        poller = self._poller()
        status = self._parked(RunState.OK, remaining_s=200.0)

        assert poller._should_drain_again(status) is True

    def test_the_sleep_guard_only_applies_while_the_ignition_is_off(self):
        """While driving the countdown is not running; the full window never trips it."""
        from app.ingest.models import RunState

        poller = self._poller()
        status = self._parked(RunState.OK, remaining_s=30.0, ignition="on")

        assert poller._should_drain_again(status) is True

    def test_a_visit_stops_copying_once_it_has_had_its_passes(self):
        """The camera keeps recording while the car sits there, so "is there more?" never
        stops being true. Two passes is the arrival backup plus one for what the camera
        wrote during it; everything after that is footage of a stationary car, which the
        parked-session retention rule deletes again later.
        """
        from app.ingest.models import RunState

        poller = self._poller()
        poller._backups_this_visit = 2

        assert poller._should_drain_again(self._status(RunState.OK)) is False

    def test_the_pass_that_catches_the_drives_tail_is_still_allowed(self):
        """The second pass is the one the whole feature exists for.

        The arrival backup lists the card before the recorder has closed the segment it was
        writing as the car pulled up, so the end of the drive is only ever collected by the
        pass after it.
        """
        from app.ingest.models import RunState

        poller = self._poller()
        poller._backups_this_visit = 1

        assert poller._should_drain_again(self._status(RunState.OK)) is True

    def test_zero_means_no_limit(self, monkeypatch):
        """The behaviour before the cap existed, kept reachable for anyone who wants it."""
        from app.ingest import poller as poller_module
        from app.ingest.models import RunState

        monkeypatch.setattr(poller_module.IngestPoller, "_max_backups_per_visit", lambda self: 0)
        poller = self._poller()
        poller._backups_this_visit = 99

        assert poller._should_drain_again(self._status(RunState.OK)) is True

    def test_the_cap_does_not_touch_the_error_retry_budget(self):
        """A failed pass is not a pass that copied anything, and stranding files that a
        receive timeout interrupted is the failure this retry budget exists to prevent.
        """
        from app.ingest.models import RunState

        poller = self._poller()
        poller._backups_this_visit = 99
        status = self._status(RunState.ERROR)

        assert poller._should_drain_again(status) is True

    def test_the_counter_is_spent_per_visit_not_for_all_time(self):
        """Reset wherever the visit ends, or the second day would never back up at all."""
        import inspect

        from app.ingest import poller as poller_module

        source = inspect.getsource(poller_module.IngestPoller._loop)
        resets = source.count("self._backups_this_visit = 0")
        budgets = source.count("self._error_retries_started = 0")

        assert resets == budgets, (
            "every place the visit's error budget is cleared is a visit boundary, and the "
            f"backup allowance has to be cleared there too ({resets} vs {budgets})"
        )

    def test_a_run_that_moved_files_goes_again(self):
        """It stopped for a reason that more copying is the answer to. (No run has actually
        finished on this status, so there is no cooldown to wait out.)"""
        from app.ingest.models import RunState

        poller = self._poller()

        assert poller._should_drain_again(self._status(RunState.OK)) is True

    def test_a_run_the_car_cut_short_goes_again(self):
        from app.ingest.models import RunState

        poller = self._poller()

        assert poller._should_drain_again(self._status(RunState.PARTIAL)) is True

    def test_a_just_finished_run_waits_out_the_cooldown(self, monkeypatch):
        """Each run cuts the radios and restores them on the way out; going again the
        instant it finished had Bluetooth and the hotspot flicking on and off, and the
        screen reloading, for as long as the card kept yielding. So the next pass waits."""
        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        monkeypatch.setattr(poller, "_redrain_cooldown_s", lambda: 60.0)
        status = self._status(RunState.OK)
        status.try_begin()
        status.finish(RunResult(state=RunState.OK, files=3))  # ended just now

        assert poller._should_drain_again(status) is False, "the radios were only just restored"

    def test_the_cooldown_passes_and_the_drain_resumes(self, monkeypatch):
        import time as _time

        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        monkeypatch.setattr(poller, "_redrain_cooldown_s", lambda: 60.0)
        status = self._status(RunState.OK)
        status.try_begin()
        status.finish(RunResult(state=RunState.OK, files=3))
        status._finished_at = _time.monotonic() - 61.0

        assert poller._should_drain_again(status) is True

    def test_a_zero_cooldown_is_the_old_immediate_behaviour(self, monkeypatch):
        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        monkeypatch.setattr(poller, "_redrain_cooldown_s", lambda: 0.0)
        status = self._status(RunState.OK)
        status.try_begin()
        status.finish(RunResult(state=RunState.OK, files=3))

        assert poller._should_drain_again(status) is True

    def test_an_empty_card_is_not_listed_every_two_seconds(self):
        """A run that found nothing proved the card is drained. Asking again straight away
        would `stat` the whole card for as long as the car sits there."""
        from app.ingest.models import RunState

        poller = self._poller()
        status = self._status(RunState.IDLE)

        assert poller._should_drain_again(status) is True, "the first look is allowed"
        assert poller._should_drain_again(status) is False
        assert poller._should_drain_again(status) is False

    def test_the_empty_card_is_re_checked_once_the_backoff_passes(self):
        """The camera closes a segment every five minutes; the backoff is well inside it."""
        import time as _time

        from app.ingest import poller as poller_mod
        from app.ingest.models import RunState

        poller = self._poller()
        status = self._status(RunState.IDLE)
        assert poller._should_drain_again(status) is True
        poller._idle_since = _time.monotonic() - poller_mod.IDLE_RECHECK_S - 1

        assert poller._should_drain_again(status) is True

    def test_pressing_stop_is_not_undone_two_seconds_later(self):
        """Restarting a cancelled transfer is not a re-drain, it is ignoring the operator."""
        from app.ingest.models import RunState

        poller = self._poller()

        assert poller._should_drain_again(self._status(RunState.CANCELLED)) is False

    def test_a_failed_run_waits_before_its_first_retry(self):
        """The observed timeout is recoverable, but never on the next poll tick."""
        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        status = self._status(RunState.IDLE)
        status.try_begin()
        status.finish(RunResult(state=RunState.ERROR, error="TimeoutError"))

        assert poller._should_drain_again(status) is False

    def test_consecutive_failures_get_only_the_bounded_retry_schedule(self):
        """Each retry waits longer, and exhausting the schedule ends work for the visit."""
        import time as _time

        from app.ingest import poller as poller_mod
        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        status = self._status(RunState.IDLE)
        status.try_begin()
        status.finish(RunResult(state=RunState.ERROR, error="TimeoutError"))

        for delay in poller_mod.ERROR_RETRY_DELAYS_S:
            status._finished_at = _time.monotonic() - delay - 1
            assert poller._should_drain_again(status) is True

            # The retry failed too. `finish` anchors the next, longer delay to this new
            # failure rather than to the first one in the streak.
            status.try_begin()
            status.finish(RunResult(state=RunState.ERROR, error="TimeoutError"))
            assert poller._should_drain_again(status) is False

        status._finished_at = _time.monotonic() - max(poller_mod.ERROR_RETRY_DELAYS_S) - 100
        assert poller._should_drain_again(status) is False

    def test_a_non_error_result_rearms_the_retry_budget(self):
        """A later independent failure is not punished for an earlier recovered streak."""
        import time as _time

        from app.ingest import poller as poller_mod
        from app.ingest.models import RunResult, RunState

        poller = self._poller()
        poller._error_retries_started = len(poller_mod.ERROR_RETRY_DELAYS_S)

        assert poller._should_drain_again(self._status(RunState.OK)) is True

        status = self._status(RunState.IDLE)
        status.try_begin()
        status.finish(RunResult(state=RunState.ERROR, error="TimeoutError"))
        status._finished_at = _time.monotonic() - poller_mod.ERROR_RETRY_DELAYS_S[0] - 1

        assert poller._should_drain_again(status) is True

    def test_non_retryable_failures_still_wait_for_a_new_visit(self):
        from app.ingest.models import RunState

        poller = self._poller()

        for state in (RunState.OFFLINE, RunState.UNAUTHORIZED):
            assert poller._should_drain_again(self._status(state)) is False, state

    def test_moving_files_clears_an_earlier_idle_backoff(self):
        """Otherwise one empty look would hold off the drain that follows a real transfer."""
        from app.ingest.models import RunState

        poller = self._poller()
        assert poller._should_drain_again(self._status(RunState.IDLE)) is True
        assert poller._should_drain_again(self._status(RunState.OK)) is True

        assert poller._should_drain_again(self._status(RunState.IDLE)) is True


class TestListingOrphanPartials:
    """Which stranded `pre_` files count as rescuable, straight off the stat output."""

    def _reply(self, monkeypatch, text):
        from app.ingest import adb

        async def shell(address, command, **kwargs):
            assert "pre_*.ts" in command and "/storage/Tfcard/DCIM" in command
            return text

        monkeypatch.setattr(adb, "shell", shell)

    async def test_an_abandoned_partial_is_found_and_its_target_name_derived(self, monkeypatch):
        from app.ingest import adb

        self._reply(monkeypatch, "22544384|pre_20260825113830_camera_1.ts|1000\n")
        found = await adb.list_orphan_partials(
            "u:5555", "/storage/Tfcard/DCIM/Video", unit_now=2000
        )
        assert [f.name for f in found] == ["pre_20260825113830_camera_1.ts"]
        assert found[0].directory == "/storage/Tfcard/DCIM"

    async def test_zero_byte_placeholders_and_the_live_segment_are_left_alone(self, monkeypatch):
        from app.ingest import adb

        self._reply(
            monkeypatch,
            "0|pre_20260825113930_camera_1.ts|1000\n"  # placeholder: nothing in it
            "39813120|pre_20260825133512_camera_0.ts|1990\n",  # 10s old: being written NOW
        )
        found = await adb.list_orphan_partials(
            "u:5555", "/storage/Tfcard/DCIM/Video", unit_now=2000
        )
        assert found == []

    async def test_a_hostile_or_unmappable_name_is_dropped(self, monkeypatch):
        from app.ingest import adb

        self._reply(
            monkeypatch,
            "4096|pre_a b.ts|1000\n"  # space: would word-split in a shell
            "4096|pre_.ts|1000\n"  # strips to an empty target name
            "4096|notpre_20260825113830.ts|1000\n",
        )
        found = await adb.list_orphan_partials(
            "u:5555", "/storage/Tfcard/DCIM/Video", unit_now=2000
        )
        assert found == []

    async def test_a_dead_control_channel_is_an_empty_list_not_an_error(self, monkeypatch):
        from app.ingest import adb

        async def shell(address, command, **kwargs):
            raise adb.AdbError("car has left")

        monkeypatch.setattr(adb, "shell", shell)
        assert (
            await adb.list_orphan_partials("u:5555", "/storage/Tfcard/DCIM/Video", unit_now=2000)
        ) == []


class TestFindingTheFootageDirectory:
    """Where the probe looks, and why internal storage needs naming explicitly."""

    def test_internal_shared_storage_is_reachable_by_the_probe(self):
        """`/storage/*/DCIM/Video` cannot find it: the user directory is one level deeper,
        at `/storage/emulated/0/DCIM/Video`, and the glob only descends one level."""
        from app.ingest.adb import SOURCE_PROBE

        assert "/storage/emulated/0/DCIM/Video" in SOURCE_PROBE

    def test_the_removable_card_is_still_preferred(self):
        """It is where this camera records unmodified; internal is the fallback."""
        from app.ingest.adb import SOURCE_PROBE

        assert SOURCE_PROBE.index("/storage/Tfcard/DCIM/Video") < SOURCE_PROBE.index(
            "/storage/emulated/0/DCIM/Video"
        )


class TestProtectedRecordings:
    """The camera *moves* a clip you protect into `DCIM/LockVideo`.

    So it leaves the ordinary listing entirely, and the one recording anybody deliberately
    marked as worth keeping was the one recording that never got backed up. Found on the
    live card: two locked clips sitting there from five days earlier, on a card that was
    96% full and recycling.
    """

    async def test_the_locked_directory_is_found_beside_the_video_one(self, monkeypatch):
        from app.ingest import adb

        asked: list[str] = []

        async def fake_shell(address, command, **kwargs):
            asked.append(command)
            return "yes"

        monkeypatch.setattr(adb, "shell", fake_shell)

        found = await adb.resolve_locked("unit:5555", "/storage/Tfcard/DCIM/Video")

        assert found == "/storage/Tfcard/DCIM/LockVideo"
        assert "/storage/Tfcard/DCIM/LockVideo" in asked[0]

    async def test_a_card_with_no_locked_clips_is_not_an_error(self, monkeypatch):
        """The directory only exists once something has been protected."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            return ""

        monkeypatch.setattr(adb, "shell", fake_shell)

        assert await adb.resolve_locked("unit:5555", "/storage/Tfcard/DCIM/Video") == ""

    async def test_a_failing_control_channel_does_not_fail_the_window(self, monkeypatch):
        """A card with no protected clips is the ordinary case; it must not be able to
        stop a window that would otherwise have copied footage."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            raise adb.AdbError("link went away")

        monkeypatch.setattr(adb, "shell", fake_shell)

        assert await adb.resolve_locked("unit:5555", "/storage/Tfcard/DCIM/Video") == ""

    async def test_both_directories_are_listed_and_tagged(self, monkeypatch):
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            if "LockVideo" in command:
                return "50|20260811154630_camera_0.ts|1786000001"
            return "100|20260812120000_camera_0.ts|1786000000"

        monkeypatch.setattr(adb, "shell", fake_shell)

        files = await adb.inventory_all(
            "unit:5555", ["/storage/Tfcard/DCIM/Video", "/storage/Tfcard/DCIM/LockVideo"]
        )

        assert [(f.name, f.directory.split("/")[-1]) for f in files] == [
            ("20260812120000_camera_0.ts", "Video"),
            ("20260811154630_camera_0.ts", "LockVideo"),
        ]

    async def test_a_name_in_both_places_is_refused_rather_than_trusted(self, monkeypatch):
        """Everything downstream keys on the bare filename — the delta, the size check at
        commit, the rm sent back to the unit. Two files sharing one name would silently
        become one, and the second would be committed under the first's expected size."""
        from app.ingest import adb

        async def fake_shell(address, command, **kwargs):
            return "100|20260812120000_camera_0.ts|1786000000"

        monkeypatch.setattr(adb, "shell", fake_shell)

        files = await adb.inventory_all(
            "unit:5555", ["/storage/Tfcard/DCIM/Video", "/storage/Tfcard/DCIM/LockVideo"]
        )

        assert len(files) == 1
        assert files[0].directory.endswith("Video"), "the first listing wins"
        assert files[0].also_locked, "a name collision must preserve the archival veto"

    def test_the_transfer_is_batched_per_directory(self):
        """`tar` is rooted where it runs. The alternative — rooting it at the parent so
        members arrive as `LockVideo/x.ts` — is refused by the receiver, because a member
        carrying a path is how a tar stream escapes its staging directory."""
        from app.ingest.models import RemoteFile
        from app.ingest.puller import _by_directory

        video, locked = "/storage/Tfcard/DCIM/Video", "/storage/Tfcard/DCIM/LockVideo"
        plan = [
            RemoteFile("a.ts", 1, 0, video),
            RemoteFile("locked.ts", 1, 0, locked),
            RemoteFile("b.ts", 1, 0, video),
        ]

        batches = _by_directory(plan, video)

        assert [(d, [f.name for f in b]) for d, b in batches] == [
            (video, ["a.ts", "b.ts"]),
            (locked, ["locked.ts"]),
        ]

    def test_the_chosen_copy_order_survives_batching(self):
        """`ingest.transfer_order` picked it, and a window that only gets through half the
        plan must get through the half that setting asked for."""
        from app.ingest.models import RemoteFile
        from app.ingest.puller import _by_directory

        video, locked = "/v", "/l"
        newest_first = [RemoteFile("z.ts", 1, 0, locked), RemoteFile("a.ts", 1, 0, video)]

        assert _by_directory(newest_first, video)[0][0] == locked

    def test_deletes_are_sent_to_the_directory_the_file_came_from(self):
        """`rm` runs from the directory. A locked clip deleted against the ordinary Video
        path would either miss, or match a different file that shared its name."""
        from app.ingest.puller import _group_names

        where = {"a.ts": "/v", "locked.ts": "/l"}

        assert _group_names(["a.ts", "locked.ts"], where) == {"/v": ["a.ts"], "/l": ["locked.ts"]}

    def test_a_file_the_run_cannot_account_for_is_never_deleted(self):
        from app.ingest.puller import _group_names

        assert _group_names(["mystery.ts"], {"a.ts": "/v"}) == {}

    def test_a_run_is_complete_only_if_every_batch_was(self):
        from app.ingest.puller import _absorb
        from app.ingest.transport import TransferResult

        total = TransferResult(complete=True)
        _absorb(
            total, TransferResult(files=["a.ts"], bytes_received=10, seconds=1.0, complete=True)
        )
        _absorb(total, TransferResult(files=[], complete=False, error="the car left"))

        assert total.complete is False
        assert total.files == ["a.ts"]
        assert total.bytes_received == 10
        assert total.error == "the car left"


class TestReclaimingSpaceAlreadyBackedUp:
    """Deletion requires identity evidence from the current transfer."""

    def test_same_size_local_name_is_skipped_but_never_reclaimed(self, tmp_path):
        from app.ingest.models import RemoteFile
        from app.ingest.puller import delta

        (tmp_path / "20260812120000_camera_0.ts").write_bytes(b"x" * 100)
        remote = [
            RemoteFile("20260812120000_camera_0.ts", 100, 0),  # already local, same size
            RemoteFile("20260812120100_camera_0.ts", 100, 0),  # genuinely new
        ]

        plan = delta(remote, tmp_path, skip_active_s=15, camera="both")

        assert [i.name for i in plan.files] == ["20260812120100_camera_0.ts"]
        assert plan.already_local == []
        assert [i.name for i in plan.duplicate_candidates] == ["20260812120000_camera_0.ts"]

    def test_a_short_local_copy_is_refetched_not_reclaimed(self, tmp_path):
        """The size check is the whole guarantee. A truncated local copy is not a copy."""
        from app.ingest.models import RemoteFile
        from app.ingest.puller import delta

        (tmp_path / "20260812120000_camera_0.ts").write_bytes(b"x" * 40)

        plan = delta(
            [RemoteFile("20260812120000_camera_0.ts", 100, 0)],
            tmp_path,
            skip_active_s=15,
            camera="both",
        )

        assert [i.name for i in plan.files] == ["20260812120000_camera_0.ts"]
        assert plan.already_local == []
        assert plan.duplicate_candidates == []

    def test_an_unmounted_share_reclaims_nothing(self, tmp_path):
        """An absent mount looks like an empty directory, so nothing matches — the card
        must not be emptied against a share that is not there."""
        from app.ingest.models import RemoteFile
        from app.ingest.puller import delta

        plan = delta(
            [RemoteFile("20260812120000_camera_0.ts", 100, 0)],
            tmp_path / "not-mounted",
            skip_active_s=15,
            camera="both",
        )

        assert plan.already_local == []
        assert plan.duplicate_candidates == []

    def test_a_reused_name_with_different_same_size_content_is_not_reclaimed(self, tmp_path):
        name = "20260812120000_camera_0.ts"
        local_body = b"old-local-content"
        (tmp_path / name).write_bytes(local_body)
        plan = delta(
            # The protocol does not expose these remote bytes; equal length is all delta
            # can observe even though this represents different content under a reused name.
            [RemoteFile(name, len(local_body), 123)],
            tmp_path,
            skip_active_s=15,
            camera="both",
        )

        assert plan.already_local == []
        assert [item.name for item in plan.duplicate_candidates] == [name]
        assert plan.files == [], "same size should not force a needless re-download"

    def test_the_camera_filter_never_reclaims_an_unproven_other_lens(self, tmp_path):
        from app.ingest.models import RemoteFile
        from app.ingest.puller import delta

        (tmp_path / "20260812120000_camera_1.ts").write_bytes(b"x" * 100)

        plan = delta(
            [RemoteFile("20260812120000_camera_1.ts", 100, 0)],
            tmp_path,
            skip_active_s=15,
            camera="camera_0",
        )

        assert plan.already_local == []
        assert plan.duplicate_candidates == []

    def test_active_or_deliberately_removed_files_are_not_duplicate_candidates(self, tmp_path):
        active = "20260812120000_camera_0.ts"
        removed = "20260812115900_camera_0.ts"
        for name in (active, removed):
            (tmp_path / name).write_bytes(b"payload")
        plan = delta(
            [RemoteFile(active, 7, 95), RemoteFile(removed, 7, 20)],
            tmp_path,
            skip_active_s=15,
            camera="both",
            already_seen={removed},
            now=100,
        )
        assert plan.active_skipped == 1
        assert plan.files == []
        assert plan.duplicate_candidates == []

    async def test_reclaim_groups_by_directory_and_retains_incidents(self, monkeypatch):
        from app.ingest import adb, puller
        from app.ingest.models import RemoteFile, UnitInfo

        calls: list[tuple[str, list[str]]] = []

        async def fake_delete(address, source, items):
            calls.append((source, [item.name for item in items]))
            return len(items)

        monkeypatch.setattr(adb, "delete_if_unchanged", fake_delete)
        info = UnitInfo(address="u:5555", source="/card/Video")

        removed = await puller._reclaim(
            info,
            [
                RemoteFile("a.ts", 10, 0, "/card/Video"),
                RemoteFile("locked.ts", 5, 0, "/card/LockVideo"),
                RemoteFile("collision.ts", 5, 0, "/card/Video", also_locked=True),
                RemoteFile("b.ts", 5, 0, "/other/Video"),
            ],
        )

        assert removed == 2
        assert sorted(calls) == [("/card/Video", ["a.ts"]), ("/other/Video", ["b.ts"])]

    async def test_a_failed_reclaim_is_reported_rather_than_swallowed(self, monkeypatch):
        """It was a bare `suppress(AdbError)`, which is why "is it deleting?" could not be
        answered from the Logs page at all."""
        from app.ingest import adb, puller
        from app.ingest.models import RemoteFile, UnitInfo

        async def fake_delete(address, source, items):
            raise adb.AdbError("read-only file system")

        monkeypatch.setattr(adb, "delete_if_unchanged", fake_delete)

        removed = await puller._reclaim(
            UnitInfo(address="u:5555", source="/card/Video"),
            [RemoteFile("a.ts", 10, 0, "/card/Video")],
        )

        assert removed == 0, "a failed reclaim must not be reported as space freed"


class TestOneAnnouncementPerVisit:
    """A visit is drained by however many runs it takes, and it is the *visit* that is news.

    Observed on the live deployment: one park produced twelve pairs of webhooks. The camera
    keeps recording after the ignition goes off and closes a segment roughly every minute,
    so the re-drain finds fresh footage over and over — each time a complete, successful
    run, each time announcing itself. 145 webhook posts in a day.
    """

    async def test_a_re_drain_does_not_re_announce(self, db_session, monkeypatch):
        from app.ingest import puller

        fired: list[str] = []

        async def record(event, **kwargs):
            fired.append(event)

        monkeypatch.setattr(puller, "report_event", record)

        # The arrival run announces itself; the re-drains that follow do not.
        assert puller.run_pull.__kwdefaults__["continuation"] is False, "default is arrival"

    async def test_a_re_drain_is_still_persisted_in_history(self, monkeypatch):
        """Notification coalescing must not make completed transfer diagnostics vanish."""
        from app.ingest import puller
        from app.ingest.models import RunResult, RunState

        persisted: list[RunResult] = []
        announced: list[str] = []

        async def persist(result, trigger):
            persisted.append(result)

        async def announce(event, **kwargs):
            announced.append(event)

        monkeypatch.setattr(puller, "_persist", persist)
        monkeypatch.setattr(puller, "report_event", announce)
        result = RunResult(state=RunState.OK, files=72, bytes=3_990_000_000)

        await puller._record_run_completion(result, "auto", continuation=True)

        assert persisted == [result]
        assert announced == []

    async def test_a_history_write_failure_is_visible_but_does_not_fail_the_run(self, monkeypatch):
        from app.ingest import puller
        from app.ingest.models import RunResult, RunState

        errors: list[dict] = []

        async def failed_persist(result, trigger):
            raise RuntimeError("database unavailable")

        class CapturingLog:
            def error(self, message, **fields):
                errors.append({"message": message, **fields})

        monkeypatch.setattr(puller, "_persist", failed_persist)
        monkeypatch.setattr(puller, "log", CapturingLog())

        await puller._record_run_completion(
            RunResult(state=RunState.OK, files=72), "auto", continuation=True
        )

        assert errors == [
            {
                "message": "could not persist completed ingest run history",
                "trigger": "auto",
                "state": "ok",
                "error": "RuntimeError: database unavailable",
            }
        ]

    def test_start_run_carries_the_flag_through(self):
        """The poller is what knows a run is a continuation, so it has to reach run_pull."""
        import inspect

        from app.ingest import puller

        assert "continuation" in inspect.signature(puller.start_run).parameters
        assert "continuation" in inspect.signature(puller.run_pull).parameters

    def test_the_poller_marks_its_re_drain_as_a_continuation(self):
        """The arrival call must stay unmarked, or a visit would never announce at all."""
        import inspect

        from app.ingest import poller

        src = inspect.getsource(poller.IngestPoller._loop)
        assert "_start_auto_pull(info, continuation=True)" in src
        assert "_start_auto_pull(info)" in src, "arrival must still announce"


class TestTheSleepWindowIsManagedNotLeftWide:
    """The countdown persists on the unit, so leaving it long is a decision about a car
    parked somewhere the app will never reach — where the window buys nothing and the
    battery pays for it anyway."""

    def test_server_and_android_share_the_same_sleep_durations(self):
        import re
        from pathlib import Path

        from app.core.settings_schema import (
            INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
            INGEST_SLEEP_WINDOW_IDLE_SECONDS,
        )

        source = (
            Path(__file__).resolve().parents[1]
            / "android/obd-logger/app/src/main/java/com/dashcamstats/obdlogger/SleepWindowController.kt"
        ).read_text(encoding="utf-8")
        for name, expected in [
            ("ACTIVE_SLEEP_WINDOW_SECONDS", INGEST_SLEEP_WINDOW_ACTIVE_SECONDS),
            ("IDLE_SLEEP_WINDOW_SECONDS", INGEST_SLEEP_WINDOW_IDLE_SECONDS),
        ]:
            match = re.search(rf"const val {name} = (\d+)", source)
            assert match is not None
            assert int(match.group(1)) == expected

    def test_the_policy_defaults_are_twenty_minutes_active_and_five_minutes_idle(self):
        from app.core.settings_schema import (
            INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
            INGEST_SLEEP_WINDOW_IDLE_SECONDS,
            SETTINGS_BY_KEY,
        )

        active = SETTINGS_BY_KEY["ingest.sleep_window_s"]
        idle = SETTINGS_BY_KEY["ingest.sleep_window_idle_s"]
        managed = SETTINGS_BY_KEY["ingest.manage_sleep_window"]
        assert managed.default is True
        assert managed.read_only is True
        assert (active.default, active.minimum, active.maximum) == (
            INGEST_SLEEP_WINDOW_ACTIVE_SECONDS,
        ) * 3
        assert (idle.default, idle.minimum, idle.maximum) == (INGEST_SLEEP_WINDOW_IDLE_SECONDS,) * 3
        assert active.read_only is True
        assert idle.read_only is True

    async def test_non_default_internal_input_is_coerced_in_the_current_cache(self, db_session):
        from app.core.settings_service import get_settings_service

        settings = get_settings_service()
        stored = await settings.set_many(
            {
                "ingest.manage_sleep_window": False,
                "ingest.sleep_window_s": 42,
                "ingest.sleep_window_idle_s": 599,
            },
            internal=True,
        )

        assert stored == {
            "ingest.manage_sleep_window": True,
            "ingest.sleep_window_s": 1200,
            "ingest.sleep_window_idle_s": 300,
        }
        assert settings.get_nowait("ingest.manage_sleep_window") is True
        assert settings.get_nowait("ingest.sleep_window_s") == 1200
        assert settings.get_nowait("ingest.sleep_window_idle_s") == 300

    async def test_existing_non_default_rows_are_coerced_when_the_cache_reloads(self, db_session):
        from app.core.settings_service import get_settings_service
        from app.db.models import AppSetting

        for key, value in {
            "ingest.manage_sleep_window": False,
            "ingest.sleep_window_s": 1_800,
            "ingest.sleep_window_idle_s": 60,
        }.items():
            row = await db_session.get(AppSetting, key)
            if row is None:
                db_session.add(AppSetting(key=key, value=value))
            else:
                row.value = value
        await db_session.commit()

        settings = get_settings_service()
        await settings.reload()

        assert settings.get_nowait("ingest.manage_sleep_window") is True
        assert settings.get_nowait("ingest.sleep_window_s") == 1200
        assert settings.get_nowait("ingest.sleep_window_idle_s") == 300

    async def test_webui_reports_the_policy_as_fixed_and_rejects_edits(self, client):
        categories = (await client.get("/api/settings")).json()
        settings = {
            setting["key"]: setting for category in categories for setting in category["settings"]
        }

        assert settings["ingest.manage_sleep_window"]["value"] is True
        assert settings["ingest.manage_sleep_window"]["read_only"] is True
        assert settings["ingest.sleep_window_s"]["value"] == 1200
        assert settings["ingest.sleep_window_s"]["read_only"] is True
        assert settings["ingest.sleep_window_idle_s"]["value"] == 300
        assert settings["ingest.sleep_window_idle_s"]["read_only"] is True
        response = await client.put(
            "/api/settings",
            json={"values": {"ingest.sleep_window_s": 1_800}},
        )
        assert response.status_code == 400
        assert "read-only" in response.text
        response = await client.put(
            "/api/settings",
            json={"values": {"ingest.manage_sleep_window": False}},
        )
        assert response.status_code == 400
        assert "read-only" in response.text

    async def test_the_active_window_is_always_managed(self, db_session, monkeypatch):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []

        async def current(address):
            return 300

        async def setter(address, seconds):
            set_to.append(seconds)
            return True

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)

        await get_settings_service().set_many({"ingest.enabled": True})
        assert await puller.widen_sleep_window("u:5555")
        assert set_to == [1200]

    async def test_puller_ignores_drifted_values_in_the_live_settings_cache(self, monkeypatch):
        from app.ingest import adb, puller

        current_window = 300
        set_to: list[int] = []

        def drifted_setting(key, default=None):
            return {
                "manage_sleep_window": False,
                "sleep_window_s": 1_800,
                "sleep_window_idle_s": 60,
            }.get(key, default)

        async def current(_address):
            return current_window

        async def setter(_address, seconds):
            nonlocal current_window
            set_to.append(seconds)
            current_window = seconds
            return True

        async def parked(_address):
            return True

        monkeypatch.setattr(puller, "_get", drifted_setting)
        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        monkeypatch.setattr(adb, "is_parked", parked)
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v1"]})

        assert await puller.widen_sleep_window("u:5555")
        await puller.close_sleep_window("u:5555", drained=True)

        assert set_to == [1200, 300]

    async def test_pending_recovery_waits_for_a_verified_active_window(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        events: list[str] = []

        async def current(address):
            events.append(f"read:{address}")
            return 300

        async def setter(address, seconds):
            events.append(f"set:{address}:{seconds}")
            return True

        async def reconcile(*, address):
            events.append(f"reconcile:{address}")
            return True

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", reconcile)
        await get_settings_service().set_many({"ingest.enabled": True})

        assert await puller.reconcile_pending_in_awake_window("u:5555")
        assert events == [
            "read:u:5555",
            "set:u:5555:1200",
            "reconcile:u:5555",
        ]

    async def test_pending_recovery_fails_closed_when_widening_is_not_verified(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        events: list[str] = []
        warnings: list[tuple[str, dict[str, object]]] = []

        async def current(address):
            events.append(f"read:{address}")
            return 300

        async def refused_set(address, seconds):
            events.append(f"set:{address}:{seconds}")
            return False

        async def forbidden_reconcile(*, address):
            raise AssertionError("radio recovery must not race an unverified sleep window")

        class CapturingLog:
            def warning(self, event, **fields):
                warnings.append((event, fields))

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", refused_set)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", forbidden_reconcile)
        monkeypatch.setattr(puller, "log", CapturingLog())
        await get_settings_service().set_many({"ingest.enabled": True})

        assert not await puller.reconcile_pending_in_awake_window("u:5555")
        assert events == ["read:u:5555", "set:u:5555:1200"]
        assert warnings == [
            (
                "radio recovery deferred because the managed awake window could not be verified",
                {"address": "u:5555", "seconds": 1200},
            )
        ]

    async def test_startup_routes_a_durable_recovery_address_through_the_awake_guard(
        self, monkeypatch
    ):
        from app.ingest import puller

        events: list[str] = []

        async def pending_address():
            events.append("pending-address")
            return "u:5555"

        async def guarded_recovery(address):
            events.append(f"guarded:{address}")
            return True

        async def forbidden_unguarded_startup():
            raise AssertionError("a durable endpoint must use verified awake-window recovery")

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            pending_address,
        )
        monkeypatch.setattr(puller, "reconcile_pending_in_awake_window", guarded_recovery)
        monkeypatch.setattr(
            puller.radio_coordinator,
            "reconcile_startup",
            forbidden_unguarded_startup,
        )

        assert await puller.reconcile_startup_in_awake_window()
        assert events == ["pending-address", "guarded:u:5555"]

    async def test_startup_without_a_durable_address_uses_no_device_endpoint(self, monkeypatch):
        from app.ingest import puller

        events: list[str] = []

        async def no_pending_address():
            events.append("pending-address")
            return None

        async def coordinator_startup():
            events.append("coordinator-startup")
            return True

        async def forbidden_guard(address):
            raise AssertionError("no recovery row means there is no endpoint to widen")

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            no_pending_address,
        )
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_startup", coordinator_startup)
        monkeypatch.setattr(puller, "reconcile_pending_in_awake_window", forbidden_guard)

        assert await puller.reconcile_startup_in_awake_window()
        assert events == ["pending-address", "coordinator-startup"]

    async def test_the_visits_first_run_widens_the_window_before_recovering(self, monkeypatch):
        from app.ingest import puller

        events: list[str] = []

        async def no_pending():
            return None

        async def widened_recovery(address):
            events.append(f"widened:{address}")
            return True

        async def forbidden_bare(*, address):
            raise AssertionError("the bulk upload earns the long window; do not skip it")

        monkeypatch.setattr(puller.radio_coordinator, "pending_recovery_address", no_pending)
        monkeypatch.setattr(puller, "reconcile_pending_in_awake_window", widened_recovery)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", forbidden_bare)

        assert await puller._recover_before_run("u:5555", first_of_visit=True)
        assert events == ["widened:u:5555"]

    async def test_a_top_up_reconciles_without_touching_the_window(self, monkeypatch):
        """Every write restarts the unit's countdown, and a top-up wrote twice.

        Widen on the way in, narrow on the way out, and the recorder closing a segment a
        minute meant another top-up ninety seconds later -- so the unit sat awake at home
        for a day with both radios cut and restored on every pass. The reconcile still
        runs; the widen is the bulk upload's alone.
        """
        from app.ingest import puller

        events: list[str] = []

        async def no_pending():
            events.append("pending-address")
            return None

        async def forbidden_widen(address):
            raise AssertionError("a top-up must not rewrite the sleep window")

        async def bare_recovery(*, address):
            events.append(f"reconciled:{address}")
            return True

        monkeypatch.setattr(puller.radio_coordinator, "pending_recovery_address", no_pending)
        monkeypatch.setattr(puller, "reconcile_pending_in_awake_window", forbidden_widen)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", bare_recovery)

        assert await puller._recover_before_run("u:5555", first_of_visit=False)
        assert events == ["pending-address", "reconciled:u:5555"]

    async def test_a_top_up_still_widens_when_a_recovery_is_owed(self, monkeypatch):
        """Restoring an exact radio baseline is the one thing that must not race sleep."""
        from app.ingest import puller

        events: list[str] = []

        async def pending():
            return "u:5555"

        async def widened_recovery(address):
            events.append(f"widened:{address}")
            return True

        async def forbidden_bare(*, address):
            raise AssertionError("a durable recovery gets the full window whichever run it is")

        monkeypatch.setattr(puller.radio_coordinator, "pending_recovery_address", pending)
        monkeypatch.setattr(puller, "reconcile_pending_in_awake_window", widened_recovery)
        monkeypatch.setattr(puller.radio_coordinator, "reconcile_pending", forbidden_bare)

        assert await puller._recover_before_run("u:5555", first_of_visit=False)
        assert events == ["widened:u:5555"]

    def test_application_lifespan_uses_guarded_startup_recovery(self):
        import inspect

        from app import main

        source = inspect.getsource(main.lifespan)
        assert "await reconcile_startup_in_awake_window()" in source

    async def test_draining_restores_idle_countdown_without_forced_suspend(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []
        current_window = 1200

        async def current(address):
            return current_window

        async def setter(address, seconds):
            nonlocal current_window
            set_to.append(seconds)
            current_window = seconds
            return True

        async def parked(address):
            return True

        async def v1_logger_status(address, path):
            return {"capabilities": ["adaptive_sleep_window_v1"]}

        async def forbidden_sleep(address):
            raise AssertionError("the server must let Android's countdown suspend the unit")

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        monkeypatch.setattr(adb, "is_parked", parked)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        monkeypatch.setattr(puller, "read_logger_status", v1_logger_status)
        await get_settings_service().set_many(
            {
                "ingest.enabled": True,
            }
        )
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v1"]})
        await puller.close_sleep_window("u:5555", drained=True)
        assert set_to == [300], "the verified five-minute idle countdown is restored"

        # A second safe close reads back the desired value and makes no redundant write.
        await puller.close_sleep_window("u:5555", drained=True)
        assert set_to == [300]

    async def test_failed_idle_readback_is_warned_without_forced_suspend(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []
        warnings: list[tuple[str, dict[str, object]]] = []

        async def current(address):
            return 1200

        async def refused_set(address, seconds):
            set_to.append(seconds)
            return False

        async def parked(address):
            return True

        async def v1_logger_status(address, path):
            return {"capabilities": ["adaptive_sleep_window_v1"]}

        async def forbidden_sleep(address):
            raise AssertionError("a failed idle readback must never trigger forced suspend")

        class CapturingLog:
            def warning(self, event, **fields):
                warnings.append((event, fields))

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", refused_set)
        monkeypatch.setattr(adb, "is_parked", parked)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        monkeypatch.setattr(puller, "log", CapturingLog())
        monkeypatch.setattr(puller, "read_logger_status", v1_logger_status)
        await get_settings_service().set_many(
            {
                "ingest.enabled": True,
            }
        )
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v1"]})

        await puller.close_sleep_window("u:5555", drained=True)
        assert set_to == [300]
        assert warnings == [
            (
                "could not verify the head unit's idle sleep window",
                {"address": "u:5555", "seconds": 300},
            )
        ]

    async def test_v2_logger_owns_the_final_idle_window(self, db_session, monkeypatch):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        async def v2_logger_status(address, path):
            return {
                "schema_version": 6,
                "capabilities": ["adaptive_sleep_window_v1", "adaptive_sleep_window_v2"],
                "acc_state_known": True,
                "acc_on": False,
                "sleep_window_target_s": 300,
                "sleep_window_observed_s": 300,
                "sleep_window_verified": True,
                "updated_at_utc": datetime.now(UTC).isoformat(),
            }

        async def forbidden_parked(address):
            raise AssertionError("verified v2 evidence must skip the legacy parked probe")

        reads: list[str] = []

        async def current(address):
            reads.append(address)
            return 300

        async def forbidden_set(address, seconds):
            raise AssertionError("v2 app ownership must skip the server countdown write")

        monkeypatch.setattr(adb, "is_parked", forbidden_parked)
        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", forbidden_set)
        monkeypatch.setattr(puller, "read_logger_status", v2_logger_status)
        await get_settings_service().set_many({"ingest.enabled": True})
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v2"]})

        await puller.close_sleep_window("u:5555", drained=True)
        assert reads == ["u:5555"]

    async def test_v2_stale_idle_evidence_falls_through_to_verified_server_write(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        async def stale_v2_logger_status(address, path):
            return {
                "schema_version": 6,
                "capabilities": ["adaptive_sleep_window_v2"],
                "acc_state_known": True,
                "acc_on": False,
                "sleep_window_target_s": 300,
                "sleep_window_observed_s": 300,
                "sleep_window_verified": True,
                "updated_at_utc": datetime.now(UTC).isoformat(),
            }

        reads: list[str] = []
        set_to: list[int] = []

        async def current(address):
            reads.append(address)
            return 1200

        async def parked(address):
            return True

        async def setter(address, seconds):
            set_to.append(seconds)
            return True

        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "is_parked", parked)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        monkeypatch.setattr(puller, "read_logger_status", stale_v2_logger_status)
        await get_settings_service().set_many({"ingest.enabled": True})
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v2"]})

        await puller.close_sleep_window("u:5555", drained=True)

        assert reads == ["u:5555", "u:5555"]
        assert set_to == [300]

    async def test_v2_logger_keeps_the_active_window_when_acc_is_on(self, db_session, monkeypatch):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        async def v2_logger_status(address, path):
            return {
                "schema_version": 6,
                "capabilities": ["adaptive_sleep_window_v2"],
                "acc_state_known": True,
                "acc_on": True,
                "sleep_window_target_s": 1200,
                "sleep_window_observed_s": 1200,
                "sleep_window_verified": True,
                "updated_at_utc": datetime.now(UTC).isoformat(),
            }

        async def forbidden_parked(address):
            raise AssertionError("known ACC-on state must keep the app's active window")

        async def forbidden_read(address):
            raise AssertionError("known ACC-on state must skip the server countdown read")

        async def forbidden_set(address, seconds):
            raise AssertionError("known ACC-on state must skip the server countdown write")

        monkeypatch.setattr(adb, "is_parked", forbidden_parked)
        monkeypatch.setattr(adb, "sleep_countdown", forbidden_read)
        monkeypatch.setattr(adb, "set_sleep_countdown", forbidden_set)
        monkeypatch.setattr(puller, "read_logger_status", v2_logger_status)
        await get_settings_service().set_many({"ingest.enabled": True})
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v2"]})

        await puller.close_sleep_window("u:5555", drained=True)

    async def test_unknown_logger_status_uses_verified_fallback_without_forced_suspend(
        self, db_session, monkeypatch
    ):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []

        async def parked(address):
            return True

        async def unknown_status(address, path):
            return {"state": "status_unavailable", "last_error": "canonical"}

        async def current(address):
            return 1200

        async def refused_set(address, seconds):
            set_to.append(seconds)
            return False

        async def forbidden_sleep(address):
            raise AssertionError("unknown app state must never trigger forced suspend")

        monkeypatch.setattr(adb, "is_parked", parked)
        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", refused_set)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        monkeypatch.setattr(puller, "read_logger_status", unknown_status)
        await get_settings_service().set_many({"ingest.enabled": True})
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v2"]})

        await puller.close_sleep_window("u:5555", drained=True)

        assert set_to == [300]

    async def test_it_never_narrows_a_car_being_driven(self, db_session, monkeypatch):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []

        async def driving(address):
            return False

        async def forbidden_sleep(address):
            raise AssertionError("the server must not force-suspend the unit")

        async def current(address):
            return 1200

        async def setter(address, seconds):
            set_to.append(seconds)
            return True

        monkeypatch.setattr(adb, "is_parked", driving)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        monkeypatch.setattr(adb, "sleep_countdown", current)
        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        await get_settings_service().set_many({"ingest.enabled": True})
        puller.get_obd_transfer_status().set_logger({"capabilities": ["adaptive_sleep_window_v1"]})
        await puller.close_sleep_window("u:5555", drained=True)
        assert set_to == []

    async def test_footage_still_on_the_card_keeps_the_window_open(self, db_session, monkeypatch):
        from app.core.settings_service import get_settings_service
        from app.ingest import adb, puller

        set_to: list[int] = []

        async def setter(address, seconds):
            set_to.append(seconds)
            return True

        async def forbidden_sleep(address):
            raise AssertionError("the server must not force-suspend the unit")

        monkeypatch.setattr(adb, "set_sleep_countdown", setter)
        monkeypatch.setattr(adb, "sleep_unit", forbidden_sleep)
        await get_settings_service().set_many({"ingest.enabled": True})

        await puller.close_sleep_window("u:5555", drained=False)
        assert set_to == []

    async def test_unknown_backlog_cannot_close_the_window(self, monkeypatch):
        from app.ingest import puller
        from app.ingest.models import RunResult, RunState
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        assert get_status().try_begin()
        get_status().finish(RunResult(state=RunState.IDLE))

        async def forbidden_recovery_lookup():
            raise AssertionError("unknown inventory must fail before the radio lookup")

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            forbidden_recovery_lookup,
        )
        assert not await puller._sleep_window_may_close(RunResult(state=RunState.IDLE))

    @pytest.mark.parametrize("lookup", ["pending", "unknown"])
    async def test_pending_or_unknown_radio_recovery_cannot_close_the_window(
        self, monkeypatch, lookup
    ):
        from app.ingest import puller
        from app.ingest.models import DeltaPlan, RunResult, RunState
        from app.ingest.obd_transfer import get_obd_transfer_status
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        get_obd_transfer_status().set_inventory(0)
        get_obd_transfer_status().set_logger(None)
        assert get_status().try_begin()
        get_status().plan(DeltaPlan(files=[], backlog_files=0, backlog_bytes=0))
        result = RunResult(state=RunState.IDLE)
        get_status().finish(result)

        async def recovery_lookup():
            if lookup == "unknown":
                raise RuntimeError("database unavailable")
            return "u:5555"

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            recovery_lookup,
        )
        assert not await puller._sleep_window_may_close(result)

    async def test_obd_work_waiting_on_the_unit_cannot_close_the_window(self, monkeypatch):
        from app.ingest import puller
        from app.ingest.models import DeltaPlan, RunResult, RunState
        from app.ingest.obd_transfer import get_obd_transfer_status
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        get_obd_transfer_status().set_inventory(1)
        get_obd_transfer_status().set_logger(None)
        assert get_status().try_begin()
        get_status().plan(DeltaPlan(files=[], backlog_files=0, backlog_bytes=0))
        result = RunResult(state=RunState.IDLE)
        get_status().finish(result)

        async def forbidden_recovery_lookup():
            raise AssertionError("OBD waiting must fail before the radio lookup")

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            forbidden_recovery_lookup,
        )
        try:
            assert not await puller._sleep_window_may_close(result)
        finally:
            get_obd_transfer_status().set_inventory(0)

    async def test_verified_recovery_and_known_empty_queues_allow_the_window_to_close(
        self, monkeypatch
    ):
        from app.ingest import puller
        from app.ingest.models import DeltaPlan, RunResult, RunState
        from app.ingest.obd_transfer import get_obd_transfer_status
        from app.ingest.status import get_status, reset_status_for_tests

        reset_status_for_tests()
        get_obd_transfer_status().set_inventory(0)
        get_obd_transfer_status().set_logger(None)
        assert get_status().try_begin()
        get_status().plan(DeltaPlan(files=[], backlog_files=0, backlog_bytes=0))
        result = RunResult(state=RunState.IDLE)
        get_status().finish(result)

        async def no_pending_recovery():
            return None

        monkeypatch.setattr(
            puller.radio_coordinator,
            "pending_recovery_address",
            no_pending_recovery,
        )
        assert await puller._sleep_window_may_close(result)
