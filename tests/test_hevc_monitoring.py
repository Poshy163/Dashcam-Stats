"""Archive monitoring stays cheap for the header, private and honest about observation gaps."""

import json
import sys
import time
from datetime import timedelta

import pytest
from sqlalchemy import event
from test_hevc_archive import BEFORE, get_status, tick
from test_hevc_archive import source as source
from test_hevc_codec import _clip

from app.core.settings_service import get_settings_service
from app.db.models import HevcArchive, Recording, utcnow
from app.db.session import get_engine, session_scope
from app.media import hevc_archive as archive
from app.media import hevc_codec as codec
from app.media.hevc_thermal import CoolingHistory


def test_cooling_history_excludes_sensor_loss_stalls_and_unobserved_time():
    history = CoolingHistory()
    for second in range(81):
        history.observe(second, "cooling")
    history.observe(81, "ready")
    history.observe(82, "ready")
    history.observe(83, "sensor_unavailable")
    history.observe(84, "cooling")
    history.observe(100, "ready")
    history.observe(102, "ready")
    assert history.windows(100 + 3600 - 50) == {
        "1": {"cooling_seconds": 31, "monitored_seconds": 34},
        "6": {"cooling_seconds": 81, "monitored_seconds": 84},
    }
    assert history.windows(6 * 3600 + 150)["6"]["monitored_seconds"] == 0
    assert len(history.spans) == 3


async def test_activity_checks_in_flight_rows_only(source, monkeypatch):
    await get_settings_service().set("storage.hevc_cpu_retry", True)
    heartbeat = {
        "hevc_waiting": True,
        "hevc_thermal": {"temperature_c": 90, "thermal_state": "cooling"},
    }
    monkeypatch.setattr(archive.roles, "runs_analysis", lambda: False)
    monkeypatch.setattr(archive.shared_state, "read", lambda *a, **k: heartbeat)
    monkeypatch.setattr(archive, "_transfers_active", lambda: True)
    engine = get_engine().sync_engine
    reads = []

    def observe(conn, cursor, statement, *args):
        reads.append(statement.lower())

    async with session_scope() as session:
        event.listen(engine, "before_cursor_execute", observe)
        try:
            summary = await archive.activity(session)
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        assert summary["main_waiting"] and summary["backup_active"]
        assert summary["cpu_retry"]["thermal_state"] == "cooling"
        assert "eligible" not in summary and "history" not in summary
        assert len(reads) == 2 and not any("count(" in query for query in reads)
        heartbeat.clear()
        stale = await archive.activity(session)
        assert stale["main_waiting"] is None
        assert stale["cpu_retry"]["thermal_state"] == "sensor_unavailable"


async def test_activity_idle_expires_and_worker_reports_new_scan(source, monkeypatch):
    monkeypatch.setattr(archive, "_last_scan", (time.monotonic() - 50, True))
    assert archive.main_waiting() is None
    assert await tick()
    assert archive.main_waiting() is True
    assert not await tick()
    assert archive.main_waiting() is False


async def test_windows_count_original_skip_during_retry_and_bound_legacy_errors(
    db_session, monkeypatch
):
    now = utcnow()
    monkeypatch.setattr(archive, "utcnow", lambda: now)
    heartbeat = {
        "hevc_windows": {
            "1": {"cooling_seconds": 15, "monitored_seconds": 30},
            "6": {"cooling_seconds": 25, "monitored_seconds": 60},
        }
    }
    monkeypatch.setattr(archive, "_worker_sample", lambda: heartbeat)

    async def add(state, hours, primary_age=None):
        at = now - timedelta(hours=hours)
        recording = Recording(
            filename="private.ts", rel_path=f"{state}-{hours}.ts", first_seen_at=at
        )
        db_session.add(recording)
        await db_session.flush()
        evidence = {"path": "private.ts"}
        if primary_age is not None:
            evidence.update(
                cpu_slot=0,
                primary_at=(now - timedelta(hours=primary_age)).isoformat(),
                primary={"path": "private.ts"},
            )
        db_session.add(
            HevcArchive(
                recording_id=recording.id,
                updated_at=at,
                state=state,
                source_fingerprint="fingerprint",
                source_bytes=2000,
                evidence=evidence,
                detail="quality_check_failed" if state == "error" else None,
            )
        )

    await add("completed", 0.5, primary_age=2)
    await add("encoding", 0.1, primary_age=0.9)
    await add("skipped", 3)
    await add("completed", 7)
    await add("error", 4)
    for i in range(9):
        await add("error", 7 + i)
    await db_session.commit()
    result = await get_status()
    assert result["cpu_retry"]["arrivals"] == 2  # One active retry and one rewound skip.
    assert result["cpu_retry"]["decisions"] == 1
    report = result["history"]
    assert report["last_success_at"] == (now - timedelta(minutes=30)).isoformat()
    assert report["windows"] == [
        {
            "hours": 1,
            "completed": 1,
            "skipped": 1,
            "errors": 0,
            "arrivals": 2,
            "cooling_seconds": 15,
            "monitored_seconds": 30,
        },
        {
            "hours": 6,
            "completed": 1,
            "skipped": 3,
            "errors": 1,
            "arrivals": 4,
            "cooling_seconds": 25,
            "monitored_seconds": 60,
        },
    ]
    failures = report["recent_failures"]
    assert len(failures) == 8 and "private" not in json.dumps(failures)
    assert failures[0]["stage"] == "comparison"
    assert failures[0]["source_decode"] == "unknown"
    assert failures[0]["exit_code"] is failures[0]["elapsed_s"] is None


@pytest.mark.parametrize(
    ("code", "message", "reason"),
    [
        (0, "private clip.ts", "diagnostics_emitted"),
        (9, "private clip.ts", "process_exit"),
        (1, "invalid data found private clip.ts", "corrupt_stream"),
    ],
)
def test_error_output_never_stored(code, message, reason, app_config):
    script = f"import sys;sys.stderr.write({message!r});sys.exit({code})"
    with pytest.raises(codec.VerificationFailed) as err:
        codec._run(
            [sys.executable, "-c", script], 5, None, verification_stage="quality_check_failed"
        )
    diagnostic = err.value.diagnostic
    assert "private" not in json.dumps(diagnostic)
    assert diagnostic["category"] == reason and diagnostic["stage"] == "comparison"
    assert diagnostic["exit_code"] == code and diagnostic["elapsed_s"] >= 0
    assert str(err.value) == "verification_failed"


async def test_comparison_failure_records_stage_without_changing_footage(source, monkeypatch):
    def reject(*args, **kwargs):
        exc = codec.VerificationFailed("quality_check_failed", "decode_error", 69, 1.234)
        exc.diagnostic.update(source_decode="ok", candidate_decode="failed")
        raise exc

    monkeypatch.setattr(archive, "transcode", reject)
    assert not await tick()
    assert not await tick()
    src, recording_id = source
    assert src.read_bytes() == BEFORE
    report = await get_status()
    assert report["error_reasons"] == [{"reason": "quality_check_failed", "count": 1}]
    [failure] = report["history"]["recent_failures"]
    assert failure == {
        "recording_id": recording_id,
        "at": failure["at"],
        "stage": "comparison",
        "category": "decode_error",
        "elapsed_s": 1.234,
        "exit_code": 69,
        "encoder": "libx265",
        "source_decode": "ok",
        "candidate_decode": "failed",
    }


def test_real_ffmpeg_diagnoses_a_failed_comparison_without_publishing(
    ffmpeg_path, tmp_path, monkeypatch
):
    source = tmp_path / "original.ts"
    target = tmp_path / "candidate.tmp"
    _clip(ffmpeg_path, source, front=True)
    original = source.read_bytes()
    control = codec.transcode(source, target)
    assert control.ssim >= 0.97 and codec._decode_check(target, None, audio=True) == "ok"
    target.unlink()

    # Only the comparison and read-only diagnostic subprocesses get a
    # damaged copy. Keep the original and the validated probe untouched.
    damaged = tmp_path / "broken.tmp"
    damaged.write_bytes(b"invalid" * 188)
    run = codec._run

    def substitute(argv, *args, **kwargs):
        if kwargs.get("verification_stage") in ("quality_check_failed", "verification_failed"):
            argv = [str(damaged) if arg == str(target) else arg for arg in argv]
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(codec, "_run", substitute)
    with pytest.raises(codec.VerificationFailed) as failure:
        codec.transcode(source, target)
    result = failure.value.diagnostic
    assert result["source_decode"] == "ok" and result["candidate_decode"] == "failed"
    assert result["stage"] == "comparison" and result["exit_code"] is not None
    assert not target.exists() and source.read_bytes() == original
