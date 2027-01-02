import asyncio
import hashlib
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_carplay_peer_enrollment import CLASSIC, LOG, METRICS, NETWORK, NOW, OTHER, WIFI, iap, line
from test_obd_ignition_coverage import DRIVE, event, store_samples
from test_obd_server_import import BASE, _sample

from app.db.models import OBDCarPlayObservation, UnitLogEntry
from app.db.session import session_scope
from app.ingest import carplay_outcome as collector

URL = f"/api/obd/drives/{DRIVE}/carplay-outcome"


def unitline(at, tag, message):
    return UnitLogEntry(
        occurred_at=BASE + timedelta(seconds=at),
        pid=10,
        tid=10,
        level="E",
        tag=tag,
        message=message,
        line_hash=hashlib.sha256(f"{at}{tag}{message}".encode()).hexdigest(),
    )


def observation(at, kind, duration=None, source="camera"):
    return OBDCarPlayObservation(
        source_id_hash=source,
        occurred_at=BASE + timedelta(seconds=at),
        kind=kind,
        duration_ms=duration,
    )


async def test_real_wake_shape_uses_pre_obd_evidence_and_does_not_claim_first_display(
    db_session, client, tmp_path
):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(18)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -24, "acc_on"),
                event(2, -21, "acc_on"),
                event(3, 0, "engine_detected", anchor=True),
                event(4, 75, "acc_off"),
                event(5, 80, "acc_on"),
                observation(-100, "early_retry"),
                observation(-19, "hotspot"),
                observation(-13.113, "lease"),
                observation(21.079, "iap"),
                observation(24.568, "phone_handoff"),
                observation(25.418, "video_output", 35_000),
                observation(77, "waiting_cycle"),
                observation(-15, "early_retry", source="other"),
            ]
        )
    result = (await client.get(URL)).json()
    assert result["status"] == "carplay_video"
    assert result["saved_phone_lease"]["after_ignition_s"] == 10.887
    assert result["phone_handshake"]["after_ignition_s"] == 45.079
    assert result["video_session"]["after_ignition_s"] == 49.418
    assert result["video_session"]["output_confirmed"] is True
    assert result["helper"] is None and result["hotspot"]["after_ignition_s"] == 5
    assert not any("frame" in key for key in result)


async def test_historical_partial_evidence_and_source_collision(db_session, client, tmp_path):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(10)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -10, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                unitline(-6, "zj", "updateStates:CP"),
                unitline(12, "zj", "获取到图片数据"),
                unitline(-2, "WifiStartupGuard", "zlink_phone_waiting_connect_requested"),
                unitline(
                    20,
                    "zj",
                    "[zjBtService]device:02:00:00:00:01:02   uuid:00000000-deca-fade-deca-deafdecacafe",
                ),
            ]
        )
    reply = await client.get(URL)
    result = reply.json()
    assert result["status"] == "unknown" and result["video_session"] is None
    assert result["helper"] is None
    assert "02:00" not in reply.text and "uuid" not in reply.text
    async with session_scope() as s:
        s.add(event(1, 12, "acc_on", source="other-camera"))
        s.add(observation(-3, "iap"))
        s.add(observation(-2, "waiting_connect"))
    result = (await client.get(URL)).json()
    assert result["status"] == "phone_handshake" and result["helper"]["action"] == "waiting_connect"
    assert result["ignition_at"] is not None
    assert (await client.get("/api/obd/drives/no_such_drive/carplay-outcome")).status_code == 404


async def test_sequence_gap_and_multiple_recording_anchors(db_session, client, tmp_path):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(10)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -10, "acc_on"),
                event(4, 0, "engine_detected", anchor=True),
                observation(-3, "lease"),
            ]
        )
    result = (await client.get(URL)).json()
    assert result["ignition_at"] is None and result["saved_phone_lease"] is None
    async with session_scope() as s:
        s.add(event(5, 0, "engine_detected", source="alternate", anchor=True))
    assert (await client.get(URL)).json()["ignition_at"] is None


def test_actual_parked_shell_with_two_phones_redacts_before_transport(tmp_path):
    shell = shutil.which("sh") or (
        str(Path(os.environ["PROGRAMFILES"]) / "Git/bin/sh.exe") if os.name == "nt" else None
    )
    if not shell or not Path(shell).is_file():
        pytest.skip("POSIX shell unavailable")
    fixtures = {
        "network": NETWORK,
        "metrics": METRICS.replace(
            "lifetimeMs=", "latency.n=2400, android.media.mediacodec.lifetimeMs="
        )
        + METRICS.replace("com.zjinnova.zlink,", "other.app,"),
        "logs": LOG,
    }
    for name, data in fixtures.items():
        (tmp_path / name).write_text(data, encoding="utf-8")
    binding = tmp_path / "carplay_peer"
    binding.write_text(f"{WIFI} {CLASSIC}\n", newline="\n")
    # Functions are inherited by the shell interpreting the real collector asset.
    setup = f"""
settings() {{ echo 0; }}
getprop() {{ case "$1" in persist.sys.timezone) echo Australia/Adelaide;; *) echo {WIFI};; esac; }}
date() {{ echo {int(NOW.timestamp())}; }}
dumpsys() {{ case "$3" in network_stack) cat network;; media.metrics) cat metrics;; esac; }}
pidof() {{ echo 2537; }}
timeout() {{ shift; "$@"; }}
logcat() {{ cat logs; }}
"""

    def run(commands):
        return subprocess.run(
            [shell, "-s"],
            cwd=tmp_path,
            input=commands
            + collector._SCRIPT.replace(
                "root=/data/local/tmp/dashcam_wifi_startup", "root=."
            ).replace("app=/sdcard/Android/data/com.dashcamstats.obdlogger/files/obd", "app=."),
            text=True,
            capture_output=True,
            check=True,
        ).stdout

    raw = run(setup)
    assert WIFI not in raw and "iPhone" not in raw and "uuid:" not in raw and "192.0" not in raw
    parsed = collector.parse_snapshot(raw, NOW)
    assert {row["kind"] for row in parsed} == {"lease", "video_output", "iap", "phone_handoff"}
    assert len(parsed) == 4
    # Real timing from two errors and one closure. Later errors in a burst,
    # another phone, and a power cycle must not be attributed to this attempt.
    error = "java.io.IOException: read failed, socket might closed or timeout, read ret: -1"
    eof = "bt socket closed, read return: -1"
    (tmp_path / "logs").write_text(
        line(0, iap(CLASSIC))
        + line(60.398, error)
        + line(60.511, error)
        + line(100, iap(CLASSIC))
        + line(160.233, error)
        + line(200, iap(CLASSIC))
        + line(259.719, eof)
        + line(300, iap(CLASSIC))
        + line(353, iap(OTHER))
        + line(360, error)
        + line(400, iap(CLASSIC))
        + line(450, "SystemEventsBroadcastReceiver ACTION_POWER_OFF")
        + line(460, eof)
        + line(500, iap(CLASSIC))
        + line(501, eof)
        + line(560, error)
    )
    snapshot = collector.parse_snapshot(run(setup), NOW)
    assert [
        (row["kind"], row["duration_ms"]) for row in snapshot if row["kind"].startswith("minute_")
    ] == [("minute_error", 60398), ("minute_error", 60233), ("minute_eof", 59719)]
    (tmp_path / "logs").write_text(LOG)
    decoder = next(row for row in parsed if row["kind"] == "video_output")
    assert decoder["occurred_at"] == datetime.fromisoformat("2026-11-27T10:53:12.829+10:30")
    assert decoder["duration_ms"] == 505029
    (tmp_path / "metrics").write_text(METRICS)
    assert any(r["kind"] == "decoder" for r in collector.parse_snapshot(run(setup), NOW))
    binding.write_text(f"{OTHER} {CLASSIC}\n", newline="\n")
    assert {r["kind"] for r in collector.parse_snapshot(run(setup), NOW)} == {"decoder"}
    binding.write_text(f"{WIFI} {CLASSIC}\n", newline="\n")
    (tmp_path / "logs").write_text(line(-4.339, iap(OTHER)))
    assert {r["kind"] for r in collector.parse_snapshot(run(setup), NOW)} == {
        "decoder",
        "lease",
        "other_iap",
    }
    assert not run(setup + "settings() { echo 1; }\n")
    now = int(NOW.timestamp())
    (tmp_path / "events.previous.log").write_text(
        f"{now - 50}708 zlink_check_early_handshake\n"
        f"{now - 20}100 zlink_check_plan_ready\n"
        f"{now - 20}101 zlink_late_due {now - 2}\n",
        newline="\n",
    )
    (tmp_path / "events.log").write_text(
        f"{now - 2}900 zlink_check_late_peer_busy\n"
        f"{now - 2}901 zlink_phone_waiting_connect_requested\n"
        f"{now - 2}902 zlink_check_plan_secret\n"
        f"{now - 2}903 zlink_late_due secret\n"
        f"{now - 2}904 zlink_check_late_handshake secret\n",
        newline="\n",
    )
    raw = run(setup)
    assert "secret" not in raw
    by_kind = {row["kind"]: row for row in collector.parse_snapshot(raw, NOW)}
    assert {
        "check_early_handshake",
        "check_plan_ready",
        "check_late_peer_busy",
        "waiting_connect",
    } <= by_kind.keys()
    assert by_kind["late_due"]["duration_ms"] == 17_899
    assert by_kind["late_due"]["occurred_at"].microsecond == 101_000

    wake = (now - 150) * 1_000
    (tmp_path / "zlink.previous.log").write_text(
        f"{wake} wake_ms={wake} age_ms=0 stage=watch reason=on evidence=-\n", newline="\n"
    )
    prefix = f"{wake + 84001} wake_ms={wake} age_ms=84001 stage=silent reason=lease evidence="
    (tmp_path / "zlink.log").write_text(
        prefix
        + "saved_missing,minute_wait,iap_s=7,closed_s=67,discovery,link_changing\n"
        + prefix
        + f"saved_missing,{WIFI}\n"
        + prefix
        + "secret\n"
        + prefix
        + "iap_s=99999\n",
        newline="\n",
    )
    (tmp_path / "carplay-projection.previous.log").write_text(
        f"wall_ms={wake} elapsed_ms=15000 boot=4 event=ACC acc=1 projection_flag=0 "
        "age_ms=0 checkpoint_s=- missed_s=-\n",
        newline="\n",
    )
    sample = (
        f"wall_ms={wake + 75000} elapsed_ms=90000 boot=4 event=CHECKPOINT acc=1 "
        "projection_flag=1 age_ms=75000 checkpoint_s=75 missed_s=35\n"
    )
    (tmp_path / "carplay-projection.log").write_text(
        sample + sample.replace("boot=4", "boot=secret"), newline="\n"
    )
    binding.unlink()
    raw = run(setup)
    assert all(s not in raw for s in (WIFI, CLASSIC, "secret", "99999", "network_complete"))
    assert "identity_unavailable" in raw
    by_kind = {row["kind"]: row for row in collector.parse_snapshot(raw, NOW)}
    assert {
        "watch_on",
        "probe_silent_lease",
        "signal_minute_wait",
        "signal_iap_s=7",
        "signal_closed_s=67",
        "signal_saved_missing",
        "signal_discovery",
        "signal_link_changing",
        "projection_0",
        "projection_1_75",
        "missed_35",
    } <= by_kind.keys()
    assert by_kind["projection_1_75"]["duration_ms"] == 75_000
    assert not run(setup + "settings() { echo 1; }\n")
    assert (
        collector.parse_snapshot(
            run(
                setup + "logcat() { cat logs; }\n"
                "settings() { if [ -f parked ]; then echo 1; else touch parked; echo 0; fi; }\n"
            ),
            NOW,
        )
        is None
    )


def test_projection_requires_same_boot_wake_elapsed_and_clock():
    now = int(NOW.timestamp())
    wake = (now - 150) * 1_000
    header = f"clock {now} UTC\n"
    anchor = f"projection {wake} 15000 4 ACC 1 unknown 0 - -\n"
    sample = f"projection {wake + 35000} 50000 4 CHECKPOINT 1 1 35000 35 -\n"

    def kinds(data):
        return [row["kind"] for row in collector.parse_snapshot(header + data + "done", NOW)]

    assert kinds(sample) == []
    assert kinds(anchor + sample + sample) == ["projection_unknown", "projection_1_35"]
    for bad in (
        sample.replace(" 4 ", " 5 "),
        sample.replace(" 50000 ", " 50002 "),
        sample.replace(str(wake + 35000), str(wake + 39000)),
        sample.replace(" 35 -", " 75 -"),
        f"projection {wake + 10000} 25000 4 ACC 0 1 10000 - -\n" + sample,
        f"projection {wake + 10000} 25000 4 SERVICE_START unknown 1 - - -\n" + sample,
    ):
        assert kinds(anchor + bad) == ["projection_unknown"]
    assert kinds(anchor.replace(" 4 ", " -1 ") + sample) == []
    assert (
        kinds(
            f"watch {wake + 1000} {wake} 84000 silent lease no_lease\n"
            f"watch {wake + 84000} {wake} 84000 silent lease no_lease,secret\n"
        )
        == []
    )


async def test_journals_merge_duplicates_and_reject_another_wake(db_session, client, tmp_path):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(40)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -10, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                event(3, 175, "acc_off"),
                observation(-12, "watch_on", 0),
                observation(74, "check_stalled_lease"),
                observation(74.003, "probe_silent_lease", 84003),
                observation(74.003, "signal_minute_wait", 84003),
                observation(74.003, "signal_saved_missing", 84003),
                observation(25, "projection_0_35", 35000),
                observation(65, "projection_1_75", 75000),
                observation(85, "projection_1", 22000),
                observation(85, "probe_early_requested", 35000),
                observation(100, "projection_0_110", 110000, source="other"),
                observation(150, "missed_110", 160000),
            ]
        )
    result = (await client.get(URL)).json()
    assert result["status"] == "unknown"
    assert result["video_session"] is result["phone_handoff"] is result["helper"] is None
    assert result["watcher_observed"] is True
    (check,) = result["recovery_checks"]
    assert check["stage"] == "silent" and check["reason"] == "lease"
    assert check["signals"] == ["minute_wait", "saved_missing"]
    assert [
        (sample["checkpoint_s"], sample["active"]) for sample in result["projection_samples"]
    ] == [(35, False), (75, True)]
    assert result["missed_checkpoints_s"] == [110]


async def test_other_phone_and_decoder_spanning_next_ignition(db_session, client, tmp_path):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(12)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -22, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                event(3, 40, "acc_off"),
                event(4, 45, "acc_on"),
                observation(-10, "lease"),
                observation(-4, "iap"),
                observation(-3, "phone_handoff"),
                observation(-2, "other_iap"),
                observation(-1, "video_output", 30_000),
            ]
        )
    assert (await client.get(URL)).json()["status"] == "zlink_video"
    async with session_scope() as s:
        record = await s.scalar(
            select(OBDCarPlayObservation).where(OBDCarPlayObservation.kind == "video_output")
        )
        record.duration_ms = 50_000
    result = (await client.get(URL)).json()
    assert result["video_session"]["output_confirmed"] is False
    assert result["video_session"]["release_scope"] == "cross_ignition"
    assert result["status"] == "decoder_observed"


@pytest.mark.parametrize(
    ("lag_ms", "wake", "scope"),
    [
        (31_462, None, "shutdown"),
        (37_592, None, "shutdown"),
        (45_001, None, "outside_window"),
        (243_100, 133, "cross_ignition"),
        (37_592, 30, "cross_ignition"),
    ],
)
async def test_january_shutdown_lifetimes(db_session, client, tmp_path, lag_ms, wake, scope):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(12)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -20, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                event(3, 40, "acc_off"),
                observation(-14.332, "iap"),
                observation(-9.729, "lease"),
                observation(-2.365, "phone_handoff"),
                observation(-2.777, "video_output", 42_777 + lag_ms),
            ]
        )
        if wake:
            s.add(event(4, 40 + wake, "acc_on"))
    result = (await client.get(URL)).json()
    assert result["phone_handoff"]["after_ignition_s"] == 17.635
    video = result["video_session"]
    assert video["release_scope"] == scope
    assert video["release_after_stop_s"] == lag_ms / 1000
    assert video["after_ignition_s"] == 17.223
    assert video["output_confirmed"] == (scope == "shutdown")
    assert result["status"] == ("carplay_video" if scope == "shutdown" else "carplay_session")


async def test_noon_waiting_plan_is_distinct_from_request_or_handoff(db_session, client, tmp_path):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(20)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -24, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                event(3, 78.221, "acc_off"),
                observation(-12.457, "lease"),
                observation(10.574, "check_early_handshake"),
                observation(45.846, "check_plan_ready"),
                observation(68.200, "check_stalled_stalled"),
                observation(79, "waiting_connect"),
            ]
        )
    result = (await client.get(URL)).json()
    assert result["status"] == "saved_phone_joined"
    assert [c["reason"] for c in result["recovery_checks"]] == ["handshake", "ready", "stalled"]
    assert result["retry_due"] is None  # 0.3.38 did not emit the deadline
    assert result["helper"] is result["phone_handoff"] is None
    async with session_scope() as s:
        # A synthetic 0.3.39 schedule for the same ignition.
        s.add(observation(45.846, "late_due", 5_154))
    result = (await client.get(URL)).json()
    assert result["retry_due"]["after_ignition_s"] == 75
    assert result["retry_due"]["outside_window"] is False
    assert result["helper"] is result["phone_handoff"] is None


def test_parser_rejects_truncation_clock_fold_unknown_zone_and_stale_rows():
    during_fold = datetime.fromisoformat("2026-04-05T11:00:00+09:30")
    header = f"clock {int(during_fold.timestamp())} Australia/Adelaide\n"
    assert (
        collector.parse_snapshot(header + "lease 2026-04-05T02:30:00.123\ndone", during_fold) == []
    )
    assert collector.parse_snapshot(header + "lease 2026-04-05T08:33:00.123", during_fold) is None
    assert collector.parse_snapshot(header + "done", NOW) is None
    assert (
        collector.parse_snapshot(header + "lease 2026-03-01T08:33:00.123\ndone", during_fold) == []
    )
    assert (
        collector.parse_snapshot(
            header.replace("Australia/Adelaide", "Invalid/Timezone")
            + "lease 2026-04-05T08:30:00.123\ndone",
            during_fold,
        )
        == []
    )


async def test_parked_read_once_and_idempotent_across_restart(db_session, monkeypatch):
    await collector.shutdown()
    now = datetime.now(UTC).replace(microsecond=0)

    async def read(address, command, timeout):
        nonlocal calls
        calls += 1
        return (
            f"clock {int(now.timestamp())} UTC\nhotspot {int(now.timestamp())}.000\n"
            f"watch {int(now.timestamp())}000 {int(now.timestamp())}000 0 watch on -\n"
            "network_complete\nmetrics_complete\nlog_complete\ndone"
        )

    calls = 0
    monkeypatch.setattr(collector.adb, "shell", read)
    monkeypatch.setattr(
        collector, "get_settings_service", lambda: SimpleNamespace(get_nowait=lambda _: True)
    )
    snap = SimpleNamespace(source_id_hash="saved", events=[event(1, -20, "acc_on")])
    collector.on_event_snapshot("unit", snap)
    assert collector._task is None
    snap.events.append(event(2, 0, "acc_off"))
    for _ in range(2):
        collector.on_event_snapshot("unit", snap)
        await collector._task
    assert calls == 1
    await collector.shutdown()
    collector.on_event_snapshot("unit", snap)
    await collector._task
    async with session_scope() as s:
        assert await s.scalar(select(func.count()).select_from(OBDCarPlayObservation)) == 2
    assert calls == 2
    await collector.shutdown()


async def test_early_complete_snapshot_gets_one_delayed_read(db_session, monkeypatch):
    await collector.shutdown()
    now = datetime.now(UTC).replace(microsecond=0)
    off = event(2, 0, "acc_off")
    off.occurred_at = now
    snap = SimpleNamespace(source_id_hash="saved", events=[off])
    calls = []

    async def read(address, command, timeout):
        calls.append(now)
        extra = ""
        if len(calls) == 2:
            extra = f"video_output {now:%m-%dT%H:%M:%S}.000 120000\n"
        return f"clock {int(now.timestamp())} UTC\n{extra}network_complete\nmetrics_complete\nlog_complete\ndone"

    async def delay(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(collector, "utcnow", lambda: now)
    monkeypatch.setattr(
        collector,
        "asyncio",
        SimpleNamespace(
            create_task=asyncio.create_task,
            sleep=delay,
            gather=asyncio.gather,
            current_task=asyncio.current_task,
        ),
    )
    monkeypatch.setattr(collector.adb, "shell", read)
    monkeypatch.setattr(
        collector, "get_settings_service", lambda: SimpleNamespace(get_nowait=lambda _: True)
    )
    for _ in range(3):
        collector.on_event_snapshot("unit", snap)
        await collector._task
    assert calls == [off.occurred_at, off.occurred_at + timedelta(seconds=45)]
    async with session_scope() as s:
        assert (await s.scalar(select(OBDCarPlayObservation))).kind == "video_output"
    await collector.shutdown()


async def test_new_ignition_cancels_parked_follow_up(monkeypatch):
    await collector.shutdown()
    off = event(2, 0, "acc_off")
    off.occurred_at = datetime.now(UTC)
    snap = SimpleNamespace(source_id_hash="saved", events=[off])
    calls = []

    async def collect(address, key):
        calls.append(key)
        return True

    monkeypatch.setattr(collector, "_collect", collect)
    monkeypatch.setattr(
        collector, "get_settings_service", lambda: SimpleNamespace(get_nowait=lambda _: True)
    )
    collector.on_event_snapshot("unit", snap)
    await asyncio.sleep(0)
    assert collector._waiting
    snap.events.append(event(3, 5, "acc_on"))
    collector.on_event_snapshot("unit", snap)
    with pytest.raises(asyncio.CancelledError):
        await collector._task
    assert calls == [("saved", 2)]
    await collector.shutdown()


@pytest.mark.parametrize("request_at", [71, 95])
async def test_late_request_with_original_lease_needs_subsequent_saved_phone_handoff(
    db_session, client, tmp_path, request_at
):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(40)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -5, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                observation(5, "lease"),
                observation(101, "iap"),
                observation(104, "phone_handoff"),
                observation(105, "video_output", 20_000),
            ]
        )
    assert (await client.get(URL)).json()["status"] == "zlink_video"
    async with session_scope() as s:
        s.add(observation(request_at, "waiting_connect"))
    result = (await client.get(URL)).json()
    assert result["status"] == "carplay_video"
    assert result["helper"] == {
        "action": "waiting_connect",
        "at": result["helper"]["at"],
        "after_ignition_s": request_at + 5,
    }
    async with session_scope() as s:
        s.add(observation(60, "other_iap"))
    result = (await client.get(URL)).json()
    assert result["status"] == "zlink_video" and result["helper"]["action"] == "waiting_connect"


@pytest.mark.sqlite_only
def test_carplay_schema_replays_without_data_loss_and_rejects_a_collision(app_config):
    import sqlite3
    from contextlib import closing

    from alembic import command

    from app.db.session import alembic_config

    cfg = alembic_config()
    command.upgrade(cfg, "0035")
    with closing(sqlite3.connect(app_config.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO obd_carplay_observations VALUES ('camera','2026-11-27','iap',null)"
        )
    command.stamp(cfg, "0034")
    command.upgrade(cfg, "0035")
    with closing(sqlite3.connect(app_config.db_path)) as conn:
        assert conn.execute("SELECT kind FROM obd_carplay_observations").fetchall() == [("iap",)]
    command.downgrade(cfg, "0034")
    command.stamp(cfg, "0035")
    command.downgrade(cfg, "0034")
    with closing(sqlite3.connect(app_config.db_path)) as conn, conn:
        conn.execute("CREATE TABLE obd_carplay_observations (unrelated INTEGER)")
    with pytest.raises(RuntimeError, match="incompatible schema"):
        command.upgrade(cfg, "0035")


async def test_one_minute_requires_its_own_attempt_and_cannot_imply_outcome(
    db_session, client, tmp_path
):
    await store_samples(tmp_path, [_sample(DRIVE, i) for i in range(18)])
    async with session_scope() as s:
        s.add_all(
            [
                event(1, -10, "acc_on"),
                event(2, 0, "engine_detected", anchor=True),
                event(3, 190, "acc_off"),
                observation(-12, "iap"),
                observation(48, "minute_error", 60000),
                observation(0, "iap"),
                observation(59.719, "minute_eof", 59719),
                observation(75, "iap"),
                observation(85, "other_iap"),
                observation(135.233, "minute_error", 60233),
            ]
        )
    result = (await client.get(URL)).json()
    assert [(row["event"], row["duration_s"]) for row in result["socket_waits"]] == [
        ("eof", 59.719)
    ]
    assert result["helper"] is result["phone_handoff"] is result["video_session"] is None
