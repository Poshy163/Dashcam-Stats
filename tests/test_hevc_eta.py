"""Archive estimates follow whole scheduling intervals, including mixed history."""

import pytest

from app.media.hevc_eta import CPU_SLOTS, cpu_eta, cpu_flow, eta


@pytest.mark.parametrize(
    "arrivals,decisions,running,growth,drain",
    [
        (38, 13, True, 12.5, None),
        (13, 13, True, 0, None),
        (0, 2, True, -1, None),
        (2, 6, False, -2, None),
        (2, 6, True, -2, 18000),
    ],
)
def test_net_retry_eta_needs_a_measurable_drain(arrivals, decisions, running, growth, drain):
    assert cpu_flow(arrivals, decisions, 10, running=running) == {
        "window_hours": 2,
        "arrivals": arrivals,
        "decisions": decisions,
        "net_per_hour": growth,
        "drain_eta_seconds": drain,
    }


def _pair(key, end=19, start=0):
    return [
        {
            "encoder": "hevc_vaapi",
            "batch_id": key,
            "batch_size": 2,
            "started_unix_s": start,
            "elapsed_s": elapsed,
        }
        for elapsed in (8, end)
    ]


def _history():
    return _pair("c", 21) + _pair("b", 19) + _pair("a", 17)


def test_counts_slowest_sibling_and_one_delay_per_pair_including_software_retry():
    history = _history()
    history[1]["encoder"] = "libx265"
    # Even with interleaved rows, the mean batch lasts (21 + 19 + 17) / 3 = 19s.
    assert eta(history[::2] + history[1::2], [], 5, 100) == {
        "eta_seconds": 60,
        "eta_samples": 6,
        "eta_encoder": "hevc_vaapi",
        "eta_batches": 3,
        "eta_parallel": True,
        "clips_per_hour": 360,
    }


@pytest.mark.parametrize("finished", [0, 1])
def test_active_pair_shares_one_countdown_even_after_one_clip_is_done(finished):
    pair = _pair("current", start=90)
    running = pair[finished:]
    history = pair[:finished] + _history()
    assert eta(history, running, 4, 100)["eta_seconds"] == 2 * 20 + 9
    assert eta(history, running, 0, 110)["eta_seconds"] == 1
    assert eta(history, running, 0, 89)["eta_seconds"] == 19
    # A completion crossing the status queries cannot enter both samples and pending work.
    assert eta(pair + _history(), running, 0, 100)["eta_samples"] == 6


@pytest.mark.parametrize("bad", [None, -1, 0, True, "19", float("nan"), 7201])
def test_partial_corrupt_and_interrupted_batches_do_not_fill_the_sample_window(bad):
    interrupted = _pair("interrupted")
    interrupted[1]["elapsed_s"] = bad
    inconsistent = _pair("inconsistent")
    inconsistent[0]["started_unix_s"] = 50
    history = (
        _history()[:5]
        + interrupted
        + inconsistent
        + _pair("duplicated")
        + _pair("duplicated")
        + _pair("")
        + [{"encoder": "libx265", "elapsed_s": 80}] * 5
    )
    assert eta(history, _pair("current")[0], 2, 100) == {
        "eta_seconds": None,
        "eta_samples": 4,
        "eta_encoder": "hevc_vaapi",
        "eta_batches": 2,
        "eta_parallel": True,
        "clips_per_hour": None,
    }


def test_mode_switches_never_mix_serial_gpu_cpu_and_parallel_measurements():
    gpu = {"encoder": "hevc_vaapi", "elapsed_s": 9}
    cpu = {"encoder": "libx265", "elapsed_s": 99}
    history = [gpu, cpu] * 3 + _history()
    assert eta(history, [], 2, 100)["clips_per_hour"] == 360
    assert eta(history, [cpu], 2, 100) == {
        "eta_seconds": 299,
        "eta_samples": 3,
        "eta_encoder": "libx265",
        "eta_batches": 0,
        "eta_parallel": False,
        "clips_per_hour": 36,
    }
    assert eta(history, _pair("current"), 2, 100)["eta_seconds"] == 21
    assert eta(history[:6], _pair("current"), 2, 100)["eta_seconds"] is None
    assert eta(history[:2], gpu, 2, 100) == {
        "eta_seconds": None,
        "eta_samples": 1,
        "eta_encoder": "hevc_vaapi",
    }


def test_window_cuts_off_incomplete_oldest_pair_and_handles_empty_queue():
    history = [{}] * 59 + _history()
    assert eta(history, [], 1, 100)["eta_batches"] == 2
    assert eta(history, [], 1, 100)["eta_seconds"] is None
    assert eta(history, [], 0, 100)["eta_seconds"] == 0
    assert eta([], None, 1, 100)["clips_per_hour"] is None
    assert eta([], None, 0, 100)["eta_seconds"] == 0


def _retries():
    return [{"encoder": "libx265", "elapsed_s": elapsed} for elapsed in (89, 99, 109)]


@pytest.mark.parametrize(
    ("starts", "queued", "seconds"),
    [
        ([], 0, 0),
        ([], 1, 100),
        ([], 4, 400),
        ([], 5, 500),
        ([90], 0, 89),
        ([90], 1, 189),
        ([90], 2, 289),
        ([0], 0, 1),
        ([101], 0, 99),
        ([-1], 0, 99),
        ([None], 0, 99),
        ([True], 0, 99),
        ([float("-inf")], 0, 99),
    ],
)
def test_cpu_eta_serializes_current_backlog_behind_the_single_worker(starts, queued, seconds):
    assert CPU_SLOTS == 1
    active = [{"encoder": "libx265", "started_unix_s": start} for start in starts]
    assert cpu_eta(_retries(), active, queued, 100) == {
        "eta_seconds": seconds,
        "eta_samples": 3,
        "clips_per_hour": 36,
    }


def test_cpu_eta_waits_for_recovery_of_two_old_slots():
    interrupted = [{"encoder": "libx265", "cpu_slot": slot} for slot in (0, 1)]
    assert cpu_eta(_retries(), interrupted, 2, 100) == {
        "eta_seconds": None,
        "eta_samples": 3,
        "clips_per_hour": None,
    }


def test_cpu_eta_requires_three_valid_recent_retries_unless_drained():
    pair = _pair("retry")
    pair[0]["encoder"] = "libx265"
    recent = (
        _retries()[:2]
        + pair
        + [{"encoder": "hevc_vaapi", "elapsed_s": 27}]
        + [{"encoder": "libx265", "elapsed_s": t} for t in (0, True, -1, 7201, None)]
        + [{}] * 54
        + _retries()
    )
    pending = {"eta_seconds": None, "eta_samples": 2, "clips_per_hour": None}
    assert cpu_eta(recent, [], 1, 100) == pending
    assert cpu_eta(recent, [{"encoder": "libx265"}], 0, 100) == pending
    assert cpu_eta(recent, [], 0, 100) == {**pending, "eta_seconds": 0}


def test_cpu_eta_rounds_once_after_scheduling_all_retries():
    recent = [{"encoder": "libx265", "elapsed_s": 10.25}] * 3
    assert cpu_eta(recent, [], 7, 100)["eta_seconds"] == 79


def _retry(start, elapsed=90, slot=0):
    return {"encoder": "libx265", "started_unix_s": start, "elapsed_s": elapsed, "cpu_slot": slot}


def test_cpu_eta_includes_between_clip_cooling_once_and_only_for_queued_work():
    # Average service is 90s, including any mid-clip holds. Measured waits
    # are 10s and 50s, including the normal scheduler delay.
    recent = [_retry(240), _retry(90, 100), _retry(0, 80)]
    assert cpu_eta(recent, [_retry(340)], 2, 350) == {
        "eta_seconds": 2 * 120 + 80,
        "eta_samples": 3,
        "clips_per_hour": 30,
    }


@pytest.mark.parametrize(
    "bad",
    [None, "100", True, -1, float("nan"), float("inf"), 10**500, 600],
)
def test_cpu_eta_does_not_measure_across_missing_or_impossible_times(bad):
    recent = [_retry(450), _retry(bad), _retry(120), _retry(0)]
    # One reliable gap is insufficient. Keep the durations and normal delay.
    assert cpu_eta(recent, [], 1, 600)["eta_seconds"] == 91


def test_cpu_eta_excludes_parallel_overlapping_and_outage_gaps():
    recent = [
        _retry(11000),
        _retry(10880),
        _retry(10760),
        _retry(500),  # multi-hour outage
        _retry(450),  # overlapping jobs
        _retry(300, slot=1),
        _retry(0),
    ]
    assert cpu_eta(recent, [], 2, 12000) == {
        "eta_seconds": 240,
        "eta_samples": 7,
        "clips_per_hour": 30,
    }
