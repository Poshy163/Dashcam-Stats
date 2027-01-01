"""Replay startup ordering from the working and failed Q30 trips with synthetic peers."""

import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "android/obd-logger/app/src/main/assets/zlink_reconnect.sh"
)
EDGE = int(datetime(2026, 11, 21, 18, 22, 28, tzinfo=UTC).timestamp())
BT = "02:00:00:00:00:11"
WIFI = "02:00:00:00:00:22"
PACKAGE = "com.zjinnova.zlink"
MAIN = f"{PACKAGE}/com.zjinnova.android.zlink.features.main.MainActivity"
UUID = "00000000-deca-fade-deca-deafdecacafe"
TOKEN = "00000000-0000-0000-0000-000000000123"


def zlink(offset, text, *, pid=2537, tid=2537):
    return f"{EDGE + offset:.3f} {pid} {tid} E zj : {text}\n"


POWER_ON = "[ScreenManager]calculateViewPortSize() called  by function SystemEventsBroadcastReceiver ACTION_POWER_ON"
WAITING = zlink(-0.532, "updateStates:CP") + zlink(0.411, POWER_ON)


def radio_log(*, early_close=True):
    # The successful start also logged this IOException, after the phone had a lease.
    accept, close = (3.754, 4.403) if early_close else (10.808, 20.593)
    return (
        f"{EDGE + accept:.3f}  2537  2537 E zj      : [zjBtService]device:{BT}   uuid:{UUID}\n"
        f"{EDGE + close:.3f}  2537 15479 E zj      : java.io.IOException: bt socket closed, read return: -1\n"
        f"{EDGE + close:.3f}  2537 15479 E zj      : \tat android.bluetooth.BluetoothSocket.read(BluetoothSocket.java:677)\n"
        f"{EDGE + close:.3f}  2537 15479 E zj      : \tat com.zjinnova.android.zlink.features.wireless."
        "BluetoothService$Wwwwwwwwwwwwwwwwwwwwwwwwwwwwwwww.run(BluetoothService.kt:74)\n"
    )


def lease(offset=12, mac=WIFI, address="192.0.2.9"):
    stamp = datetime.fromtimestamp(EDGE + offset, UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return (
        f"{stamp}.501326 - [wlan2.DHCP.Repository] DHCPREQUEST assignedLease null, "
        f"reqAddr={address}, sidSet=false: created/renewed lease clientId: 01, hwAddr: {mac}, "
        f"netAddr: {address}/24, expTime: 208000692, hostname: iPhone\n"
    )


IDLE_RESOURCES = """ResourceManagerService: 0x1
  Processes:
    Pid: 1234
      Client:
        Name: c2.unisoc.avc.encoder
    Pid: 2537
    Pid: 6789
  Events logs (most recent at top):
"""
IDLE_METRICS = """Dump of the media.metrics process:
Metrics gathering: enabled
Since Boot: Submissions: 400 Accepted: 300
    0: {codec, (11-21 18:18:54.714), (com.zjinnova.zlink, 0, 10077), (android.media.mediacodec.codec=c2.unisoc.avc.decoder, android.media.mediacodec.encoder=0, android.media.mediacodec.latency.n=11022, android.media.mediacodec.mime=video/avc)}
TransactionLog: gc(3)
"""


@pytest.fixture
def check(tmp_path):
    shell = shutil.which("sh")
    if not shell and os.name == "nt":
        shell = str(Path(os.environ["PROGRAMFILES"]) / "Git/bin/sh.exe")
    if not shell or not Path(shell).is_file():
        pytest.skip("POSIX shell unavailable")

    def run(*, armed=True, backup=False, args=(), managed=False, **overrides):
        guard = tmp_path / "guard"
        guard.mkdir(exist_ok=True)
        if armed:
            (guard / "zlink_reconnect_enabled").touch()
        if backup:
            (tmp_path / "backup").touch()
        responses = {
            "acc": "1",
            "bluetooth": "1",
            "status": "0",
            "pid": "2537",
            "wifi_mac": WIFI,
            "identity": BT,
            "activity": f"    topResumedActivity=ActivityRecord{{42 u0 {MAIN} t435 d0}}\n",
            "log": radio_log(),
            "network": lease(),
            "metrics": IDLE_METRICS,
            "resources": IDLE_RESOURCES,
            "now": str(EDGE + 35),
            "helper": "reconnect_requested",
        }
        responses.update(overrides)
        for name, value in responses.items():
            (tmp_path / name).write_text(value + "\n", encoding="utf-8", newline="\n")

        # Run the asset as stdin just as the guard does. All device responses and
        # writable paths are private to this single case.
        script = (
            SCRIPT.read_text(encoding="utf-8")
            .replace("/data/local/tmp/dashcam_wifi_startup", "./guard")
            .replace("/data/local/tmp/.dashcam_analyser_radios", "./backup")
            .replace("/system/bin/sh -s -- lookup", "sh -s -- lookup")
        )
        mocks = r"""
date() { if [ "$1" = '+%s' ]; then cat now; else command date "$@"; fi; }
timeout() { shift; "$@"; }
settings() {
    case "$*" in
        'get global acc_status') cat acc;;
        'get global bluetooth_on') cat bluetooth;;
        'get system persist.sys.carplay.connect.status')
            if [ -f checked_status ] && [ -f later_status ]; then
                cat later_status
            else
                touch checked_status
                cat status
            fi;;
        *) return 1;;
    esac
}
pidof() { [ "$*" = 'com.zjinnova.zlink' ] && cat pid; }
getprop() { [ "$1" = 'persist.zlink.carplay.mac' ] && cat wifi_mac; }
logcat() { cat log && [ ! -f log_failed ]; }
dumpsys() {
    case "$*" in
        *'activity activities') cat activity;;
        *network_stack) cat network;;
        *media.metrics) cat metrics;;
        *media.resource_manager) cat resources;;
        *) return 1;;
    esac
}
app_process() { printf '%s\n' "$*" >> requests; cat helper; }
unzip() {
    [ "$*" = '-p synthetic.apk assets/zlink_peer.sh' ] || return 1
    printf '%s\n' 'test "$1" = lookup && test "$2" = "$(cat wifi_mac)" && cat identity'
}
"""
        result = subprocess.run(
            [shell, "-s", "--", str(EDGE), *args],
            input=mocks + script,
            cwd=tmp_path,
            env={
                **os.environ,
                "TZ": "UTC",
                "LC_ALL": "C",
                "CLASSPATH": "synthetic.apk",
                "DASHCAM_RECONNECT_WAKE": TOKEN if managed else "",
            },
            encoding="utf-8",
            capture_output=True,
            timeout=8,
            check=True,
        )
        calls = tmp_path / "requests"
        return result.stdout.strip(), calls.read_text().splitlines() if calls.exists() else []

    return run


def test_managed_early_retry_supplies_same_ignition_claim(check):
    assert check(managed=True) == (
        "reconnect_requested",
        [f"/system/bin com.dashcamstats.obdlogger.CarPlayPhoneBluetooth retry {BT} {TOKEN}"],
    )


def test_one_plan_uses_latest_matching_lease_rounded_up_to_whole_second(check):
    assert check(
        args=("waiting-plan",), now=str(EDGE + 70), log=WAITING, network=lease(6) + lease(25)
    ) == (f"late_due {EDGE + 116}", [])


@pytest.mark.parametrize("observed_phone", [False, True], ids=["stalled", "manually-reconnected"])
def test_november_27_morning_from_wake_to_lease_grace(check, observed_phone):
    # Offsets from the 10:52:23 vendor wake. Lease fractions are synthetic.
    log = (
        zlink(-0.532, "updateStates:CP")
        + zlink(-0.525, "updateStates:CP")
        + zlink(-0.494, "updateStates:CP")
        + zlink(0.411, POWER_ON)
    )
    if observed_phone:
        log += (
            zlink(45.490, f"[zjBtService]device:{BT}   uuid:{UUID}")
            + zlink(48.759, "java.io.IOException: bt socket closed, read return: -1")
            + zlink(49.665, "updateStates:CP")
        )
    evidence = {"log": log, "network": lease(11) + lease(14, "02:00:00:00:00:33", "192.0.2.10")}
    plan = check(args=("waiting-plan",), now=str(EDGE + 70), **evidence)
    if observed_phone:
        assert plan == ("skip_progress", [])
        assert check(args=("waiting", TOKEN), now=str(EDGE + 102), **evidence) == (
            "skip_progress",
            [],
        )
    else:
        assert plan == (f"late_due {EDGE + 102}", [])
        assert check(args=("waiting", TOKEN), now=str(EDGE + 101), **evidence) == ("skip_lease", [])
        assert check(
            args=("waiting", TOKEN),
            now=str(EDGE + 102),
            helper="waiting_connect_requested",
            **evidence,
        ) == (
            "waiting_connect_requested",
            [
                f"/system/bin com.dashcamstats.obdlogger.CarPlayPhoneBluetooth waiting {BT} {EDGE} 2537 {TOKEN}"
            ],
        )


@pytest.mark.parametrize("outcome", ["waiting_connect_requested", "waiting_cycle_requested"])
def test_waiting_accepts_distinct_wifi_client_and_preserves_startup_chatter(check, outcome):
    status, calls = check(
        args=("waiting", TOKEN),
        now=str(EDGE + 120),
        log=WAITING + zlink(3, "updateStates:CP"),
        # Nov 27: a second hotspot client received its own IP 3 s after the iPhone.
        network=lease(11) + lease(14, "02:00:00:00:00:33", "192.0.2.10"),
        helper=outcome,
    )
    assert status == outcome
    assert calls == [
        f"/system/bin com.dashcamstats.obdlogger.CarPlayPhoneBluetooth waiting {BT} {EDGE} 2537 {TOKEN}"
    ]


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"now": str(EDGE + 102)}, "lease"),  # just under 90 s from +12.501
        ({"now": str(EDGE + 201)}, "stale"),
        ({"network": lease(-3)}, "lease"),
        ({"network": lease(6) + lease(100)}, "lease"),
        ({"network": lease(10) + lease(20, "02:00:00:00:00:33")}, "lease"),
        ({"network": lease(10) + lease(20, WIFI, "192.0.2.10")}, "lease"),
        ({"network": lease() + "DUMP TIMEOUT (3s)\n"}, "lease"),
        (
            {
                "network": lease()
                + lease(20).split(" - ")[0]
                + " - [wlan2.DHCP] DHCP Packet Listener stopped\n"
            },
            "lease",
        ),
        ({"log": ""}, "progress"),
        ({"log": WAITING.replace("2537 2537", "2555 2537")}, "progress"),
        ({"log": zlink(-100, POWER_ON)}, "progress"),
        ({"log": WAITING + zlink(80, POWER_ON)}, "progress"),
        ({"log": WAITING + zlink(40, f"[zjBtService]device:{BT}   uuid:{UUID}")}, "progress"),
        ({"log": WAITING + zlink(71, "bt socket closed, read return: -1")}, "progress"),
        (
            {"log": WAITING + zlink(118, "-------------获取到图片数据18307-------------")},
            "progress",
        ),
        ({"log_failed": "1"}, "progress"),
        ({"identity": ""}, "identity"),
        ({"identity": BT + "\n02:00:00:00:00:44"}, "identity"),
        ({"metrics": IDLE_METRICS.replace("18:18:54", "18:22:53")}, "decoder_history"),
        (
            {
                "resources": IDLE_RESOURCES.replace(
                    "Pid: 2537", "Pid: 2537\n Name: c2.unisoc.avc.decoder"
                )
            },
            "decoder",
        ),
        ({"later_status": "1"}, "projection"),
        ({"backup": True}, "backup"),
    ],
)
def test_waiting_declines_ambiguous_or_changed_evidence(check, options, reason):
    inputs = {"log": WAITING, "now": str(EDGE + 120), **options}
    status, calls = check(args=("waiting", TOKEN), **inputs)
    assert status == f"skip_{reason}"
    assert calls == []


@pytest.mark.parametrize(
    ("address", "pid", "status"),
    [(BT, "2537", "waiting_ready"), (WIFI, "2537", "skip_identity"), (BT, "3133", "skip_process")],
)
def test_fresh_helper_verification_never_calls_helper_again(check, address, pid, status):
    assert check(
        args=("waiting-verify", address, pid, TOKEN), log=WAITING, now=str(EDGE + 120)
    ) == (status, [])


def test_final_verification_skips_native_handshake_started_during_profile_binding(check):
    log = WAITING + zlink(119.73, f"[zjBtService]device:{BT}   uuid:{UUID}")
    assert check(args=("waiting-verify", BT, "2537", TOKEN), log=log, now=str(EDGE + 120)) == (
        "skip_progress",
        [],
    )


def test_suppresses_unexpected_helper_diagnostics_and_peer_identity(check):
    status, calls = check(
        args=("waiting", TOKEN), log=WAITING, now=str(EDGE + 120), helper=f"unexpected {BT}"
    )
    assert status == "skip_phone"
    assert len(calls) == 1


def test_failed_return_requests_one_retry_for_the_classic_peer(check):
    status, calls = check()
    assert status == "reconnect_requested"
    assert calls == [f"/system/bin com.dashcamstats.obdlogger.CarPlayPhoneBluetooth retry {BT}"]


@pytest.mark.parametrize(
    ("other", "reason"),
    [
        pytest.param(
            {"log": radio_log(early_close=False)}, "lease", id="working-return-lease-before-eof"
        ),
        pytest.param(
            {"log": radio_log() + f"{EDGE + 5}.012 2537 2537 E zj : updateStates:CP\n"},
            "handshake",
            id="successful-handoff-after-eof",
        ),
        pytest.param({"network": lease(-15)}, "lease", id="lease-from-previous-wake"),
        pytest.param(
            {"network": lease() + "DUMP TIMEOUT (3s)\n"}, "lease", id="partial-dhcp-history"
        ),
        pytest.param(
            {"network": lease(2) + lease(12)}, "lease", id="later-renewal-of-earlier-lease"
        ),
        pytest.param({"network": lease(offset=20)}, "lease", id="iphone-still-within-grace-period"),
        pytest.param(
            {"network": lease(mac="02:00:00:00:00:33")}, "lease", id="unrelated-hotspot-client"
        ),
        pytest.param(
            {"log": radio_log().replace(UUID, "00001101-0000-1000-8000-00805f9b34fb")},
            "handshake",
            id="unrelated-service",
        ),
        pytest.param({"log": ""}, "handshake", id="missing-socket-evidence"),
        pytest.param({"log_failed": "1"}, "handshake", id="interrupted-logcat-after-positive-rows"),
        pytest.param(
            {
                "log": f"{EDGE + 2}.012 2537 2537 E zj : [zjBtService]device:02:00:00:00:00:44   uuid:{UUID}\n"
                + radio_log()
            },
            "handshake",
            id="two-classic-peers",
        ),
        pytest.param(
            {"metrics": IDLE_METRICS.replace("18:18:54", "18:22:53")},
            "decoder_history",
            id="decoder-finished-this-wake",
        ),
        pytest.param(
            {"metrics": IDLE_METRICS.split("TransactionLog:")[0]},
            "decoder_history",
            id="incomplete-codec-history",
        ),
        pytest.param(
            {
                "resources": IDLE_RESOURCES.replace(
                    "Pid: 2537", "Pid: 2537\n      Client:\n        Name: c2.unisoc.avc.decoder"
                )
            },
            "decoder",
            id="decoder-active",
        ),
        pytest.param(
            {"resources": IDLE_RESOURCES.replace("Pid: 2537", "Pid: 1111")},
            "decoder",
            id="unknown-codec-owner",
        ),
        pytest.param({"status": "1"}, "projection", id="projection-already-active"),
        pytest.param({"status": "null"}, "projection", id="unknown-projection"),
        pytest.param({"later_status": "1"}, "projection", id="projection-started-during-checks"),
        pytest.param({"acc": "0"}, "ignition", id="ignition-off"),
        pytest.param({"bluetooth": "0"}, "bluetooth", id="bluetooth-off"),
        pytest.param(
            {
                "activity": "topResumedActivity=ActivityRecord{42 u0 com.android.settings/.Settings t1}"
            },
            "foreground",
            id="another-screen",
        ),
        pytest.param({"now": str(EDGE + 56)}, "stale", id="stale-wake"),
        pytest.param({"armed": False}, "disabled", id="opted-out"),
        pytest.param({"backup": True}, "backup", id="backup-active"),
    ],
)
def test_skips_without_touching_phone(check, other, reason):
    status, calls = check(**other)
    assert status == f"skip_{reason}"
    assert calls == []


def test_phone_helper_refusal_is_not_reported_as_a_reconnect(check):
    status, calls = check(helper="skip_unbonded")
    assert status == "skip_phone"
    assert len(calls) == 1


IAP = f"[zjBtService]device:{BT}   uuid:{UUID}"
CONNECT_ERROR = "java.io.IOException: read failed, socket might closed or timeout, read ret: -1"
RETRY = "IPhone or auto connect rfcomm fail, retry count: "
STALLED = ("stalled", TOKEN)
VERIFY_STALLED = ("stalled-verify", BT, "2537", TOKEN)


def failed_worker(tid, offsets, *, final_line=517):
    # The terminal failure has a stack trace but no fifth numbered retry.
    for count, offset in enumerate(offsets, 1):
        line = 517 if count == 1 else final_line
        yield offset, zlink(offset, CONNECT_ERROR, tid=tid)
        yield (
            offset,
            zlink(
                offset,
                f"\tat android.bluetooth.BluetoothSocket.connect(BluetoothSocket.java:{line})",
                tid=tid,
            ),
        )
        if count < 5:
            yield offset, zlink(offset, f"{RETRY}{count}", tid=tid)


def january_start(drive, until):
    """Redacted 1 Jan 2027 traces, seconds from the whole-second ZLink power anchor.

    Keep the two overlapping workers, the third worker's different stack frame,
    the second client's leases and the manual AP restarts. Repeated identical
    display-state chatter is collapsed. Only evidence already observed is visible.
    """
    if drive == "outbound":
        power = 0.936
        attempts = [48.315, 72.714, 96.933, 173.240]
        phone = [11.238, 48.818, 143.447, 175.651]
        watch = [14.706, 58.827, 174.276]
        stops = [123.386]
        rows = [
            *failed_worker(301, [72.891, 73.955, 74.579, 75.366, 75.935]),
            *failed_worker(302, [73.095, 73.885, 74.591, 75.313, 75.968]),
            *failed_worker(303, [157.331, 157.636, 157.983, 158.341, 158.702], final_line=502),
            (83.019, zlink(83.019, "updateStates:CP")),
            (142.565, zlink(142.565, "updateStates:CP")),
            (178.237, zlink(178.237, "bt socket closed, read return: -1")),
            (178.981, zlink(178.981, "updateStates:CP")),
            (187.953, zlink(187.953, "获取到图片数据18307")),
            (188.623, zlink(188.623, "获取到图片数据")),
        ]
    else:
        assert drive == "return"
        power = 0.917
        attempts = [6.396, 66.500, 120.175]
        phone = [11.499, 43.892, 108.728, 120.228]
        watch = [13.149, 35.138, 110.375, 120.396]
        stops = [22.370, 96.095, 111.359]
        rows = [
            *failed_worker(301, [66.700, 67.301, 67.791, 68.392, 68.846]),
            *failed_worker(302, [66.713, 67.202, 67.800, 68.313, 68.938]),
            *failed_worker(303, [180.408, 181.115, 181.351, 181.644, 181.862], final_line=502),
        ]
    rows.extend([(0.01, zlink(0.01, "updateStates:CP")), (power, zlink(power, POWER_ON))])
    rows.extend((t, zlink(t, IAP)) for t in attempts)
    network = []
    for t in sorted(phone + watch + stops):
        if t > until:
            break
        stamp = datetime.fromtimestamp(EDGE + t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        if t in stops:
            network.append(f"{stamp} - [wlan2.DHCP] DHCP Packet Listener stopped\n")
        else:
            grant = lease() if t in phone else lease(12, "02:00:00:00:00:33", "192.0.2.10")
            network.append(stamp + " " + grant.split(" ", 1)[1])
    return {
        "log": "".join(line for t, line in sorted(rows, key=lambda item: item[0]) if t <= until),
        "network": "".join(network),
        "now": str(EDGE + until),
    }


@pytest.mark.parametrize("drive", ["outbound", "return"])
def test_january_original_checks_miss_both_failed_starts(check, drive):
    assert check(**january_start(drive, 35)) == ("skip_handshake", [])
    assert check(args=("waiting-plan",), **january_start(drive, 70)) == ("skip_progress", [])


@pytest.mark.parametrize(
    ("drive", "elapsed", "outcome"),
    [
        ("outbound", 92, "waiting_connect_requested"),
        ("return", 92, "waiting_cycle_requested"),
        ("outbound", 95, "waiting_connect_requested"),
        ("return", 95, "waiting_cycle_requested"),
        # If an earlier probe was vetoed, the last return burst is eligible past +200.
        ("return", 210, "waiting_cycle_requested"),
    ],
)
def test_january_stalled_check_targets_only_enrolled_phone(check, drive, elapsed, outcome):
    snapshot = january_start(drive, elapsed)
    assert check(args=VERIFY_STALLED, **snapshot) == ("waiting_ready", [])
    assert check(args=STALLED, helper=outcome, **snapshot) == (
        outcome,
        [
            f"/system/bin com.dashcamstats.obdlogger.CarPlayPhoneBluetooth stalled {BT} {EDGE} 2537 {TOKEN}"
        ],
    )


@pytest.mark.parametrize(
    ("drive", "elapsed"),
    [
        ("outbound", 97),  # ZLink retried while binding the profiles
        ("return", 97),  # manual hotspot restart during the same interval
        ("outbound", 150),  # fresh lease
        ("return", 150),  # latest attempt still awaiting its own result
        ("outbound", 210),  # ZLink has since completed the handoff and received images
        ("return", 196),  # final failure is still less than 15 seconds old
    ],
)
def test_january_rechecks_change_with_the_recorded_history(check, drive, elapsed):
    status, calls = check(args=VERIFY_STALLED, **january_start(drive, elapsed))
    assert status.startswith("skip_")
    assert not calls


def stalled_log():
    failures = failed_worker(301, [70.1, 70.5, 71.2, 71.8, 72.3])
    return WAITING + zlink(10, IAP) + "".join(line for _, line in failures)


def test_single_exhausted_worker_is_sufficient_with_an_uninterrupted_lease(check):
    assert check(args=VERIFY_STALLED, log=stalled_log(), now=str(EDGE + 95)) == (
        "waiting_ready",
        [],
    )


def test_new_service_announcement_cannot_hide_an_unfinished_retry(check):
    log = stalled_log().replace(
        zlink(10, IAP), zlink(10, IAP) + zlink(62, RETRY + "1", tid=302) + zlink(63, IAP)
    )
    assert check(args=STALLED, log=log, now=str(EDGE + 95), helper="waiting_cycle_requested") == (
        "skip_stalled",
        [],
    )


def test_new_lease_after_hotspot_stop_cannot_reuse_prior_exhaustion(check):
    stop = lease(74).split(" - ")[0] + " - [wlan2.DHCP] DHCP Packet Listener stopped\n"
    status, calls = check(
        args=STALLED,
        now=str(EDGE + 105),
        log=stalled_log(),
        network=lease(10) + stop + lease(76),
        helper="waiting_cycle_requested",
    )
    assert status.startswith("skip_")
    assert not calls


@pytest.mark.parametrize(
    "change",
    [
        {"log": stalled_log().replace(POWER_ON, "")},
        {"log": stalled_log().replace(BT, WIFI)},
        {"log": stalled_log().replace(UUID, "00001101-0000-1000-8000-00805f9b34fb")},
        {"log": stalled_log().replace(WAITING, WAITING + zlink(2, IAP.replace(BT, WIFI)))},
        {"log": stalled_log().replace(RETRY + "2", RETRY + "3")},
        {"log": stalled_log().replace("301 E zj : " + RETRY + "2", "302 E zj : " + RETRY + "2")},
        {"log": stalled_log().rsplit(CONNECT_ERROR, 1)[0]},
        {"log": stalled_log().rsplit("BluetoothSocket.connect", 1)[0]},
        {"log": stalled_log() + zlink(80, "bt socket closed, read return: -1")},
        {"log": stalled_log() + zlink(80, "获取到图片数据18307")},
        {"log_failed": "1"},
        {"identity": ""},
        {"network": lease(10) + lease(75)},
        {"backup": True},
        {"acc": "0"},
        {"later_status": "1"},
        {"metrics": IDLE_METRICS.replace("18:18:54", "18:22:53")},
        {"resources": IDLE_RESOURCES.replace("Pid: 2537", "Pid: 2537\n Name: c2.avc.decoder")},
        {"now": str(EDGE + 89)},
        {"now": str(EDGE + 236)},
    ],
)
def test_stalled_fails_closed_on_uncertain_or_unsafe_evidence(check, change):
    inputs = {"now": str(EDGE + 95), "log": stalled_log(), **change}
    status, calls = check(args=STALLED, helper="waiting_cycle_requested", **inputs)
    assert status.startswith("skip_")
    assert not calls
