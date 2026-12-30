"""Backlog ordering must never change what qualifies for backup or cleanup."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest

from app.core.settings_schema import SETTINGS_BY_KEY
from app.ingest.models import RemoteFile
from app.ingest.puller import _by_directory, delta, fit_to_free_space
from app.ingest.transfer_order import incidents_recent

_VIDEO = "/DCIM/Video"
_LOCK = "/DCIM/LockVideo"


def _pair(minute: int, directory: str = _VIDEO) -> list[RemoteFile]:
    # The rear opens a little later. The pair has a fixed byte cost of twenty.
    return [
        RemoteFile(f"2026123012{minute:02d}00_camera_0.ts", 12, 1, directory),
        RemoteFile(f"2026123012{minute:02d}02_camera_1.ts", 8, 1, directory),
    ]


def _plan(files, root, **options):
    return delta(files, root, skip_active_s=15, camera="both", now=1000, **options)


def test_option_is_explicit_and_legacy_order_is_unchanged(tmp_path):
    setting = SETTINGS_BY_KEY["ingest.transfer_order"]
    assert setting.default == "oldest_first"
    assert setting.choices == (
        ("oldest_first", "Oldest first"),
        ("newest_first", "Newest first"),
        ("incidents_recent", "Incidents and recent clips"),
    )
    files = _pair(9) + _pair(0, _LOCK) + _pair(4)
    oldest = sorted(files, key=lambda f: f.name)
    assert _plan(files, tmp_path).files == oldest
    assert _plan(files, tmp_path, transfer_order="oldest_first").files == oldest
    assert _plan(files, tmp_path, newest_first=True).files == oldest[::-1]
    assert _plan(files, tmp_path, transfer_order="newest_first").files == oldest[::-1]


def test_fixed_budget_keeps_incident_recent_pairs_and_oldest_ordinary_pair(tmp_path):
    ordinary = [item for n in range(1, 12) for item in _pair(n)]
    incident = _pair(0, _LOCK)
    files = ordinary + incident
    plan = _plan(files[::-1], tmp_path, transfer_order="incidents_recent")
    assert Counter(plan.files) == Counter(files)
    assert _by_directory(plan.files, _VIDEO) == [(_LOCK, incident), (_VIDEO, plan.files[2:])]

    def fit(items):
        # Five pairs, including the incident when it is prioritised.
        return fit_to_free_space(items, free_bytes=110, reserve_bytes=10).fits

    assert fit(plan.files) == incident + _pair(11) + _pair(10) + _pair(9) + _pair(1)
    assert _pair(11)[0] not in fit(_plan(files, tmp_path).files)
    assert incident[0] not in fit(_plan(files, tmp_path, newest_first=True).files)

    # Even with three new pairs arriving each time, the oldest backlog advances.
    remaining = plan.files[10:]
    for number in (12, 15, 18):
        arrivals = _pair(number) + _pair(number + 1) + _pair(number + 2)
        old = min(remaining, key=lambda f: f.name)
        ordered = incidents_recent(remaining + arrivals)
        assert ordered[:6] == _pair(number + 2) + _pair(number + 1) + _pair(number)
        assert ordered[6] == old
        remaining = ordered[8:]


def test_filename_clock_pairs_across_midnight_and_ignores_mtime_order():
    # Even a newer unpaired side-camera clip between these filenames must not
    # separate the matching front/rear pair. The mtime ordering is reversed.
    front = RemoteFile("20261231235958_camera_0.ts", 12, 900, _VIDEO)
    rear = RemoteFile("20270101000003_camera_1.ts", 8, 1, _VIDEO)
    cabin = RemoteFile("20270101000001_camera_2.ts", 4, 950, _VIDEO)
    malformed = RemoteFile("20261232259999_camera_1.ts", 9, 970, _VIDEO)
    assert incidents_recent([malformed, cabin, front, rear]) == [front, rear, cabin, malformed]

    # Six seconds apart exceeds the five-second pairing window.
    earlier = replace(front, name="20261231235957_camera_0.ts")
    assert incidents_recent([earlier, rear, cabin]) == [rear, cabin, earlier]


def test_only_exact_lock_directory_is_prioritised_and_all_items_survive():
    unknown = RemoteFile("unparsed.ts", 9, 1, _LOCK + "/")
    ordinary = RemoteFile("unparsed.ts", 9, 1, _VIDEO)
    lookalike = RemoteFile("20261230120002_camera_1.ts", 8, 1, "/DCIM/NotLockVideo")
    missing_directory = RemoteFile("unknown.ts", 8, 1)
    inventory = [lookalike, ordinary, unknown, missing_directory, ordinary]
    ordered = incidents_recent(inventory)
    assert ordered[0] is unknown
    assert Counter(map(id, ordered)) == Counter(map(id, inventory))
    assert len(_by_directory(ordered, _VIDEO)) == 3
    assert incidents_recent([]) == []


@pytest.mark.parametrize("camera", ["both", "camera_0", "camera_1"])
def test_reordering_preserves_filters_active_guard_duplicates_and_backlog(tmp_path, camera):
    active, future = _pair(8, _LOCK)
    duplicate, removed = _pair(1)
    partial, other = _pair(2)
    (tmp_path / duplicate.name).write_bytes(b"x" * duplicate.size)
    (tmp_path / partial.name).write_bytes(b"x")
    files = [
        replace(active, mtime=991),
        replace(future, mtime=7000),
        duplicate,
        removed,
        partial,
        other,
        *_pair(3, _LOCK),
        *_pair(6),
    ]
    options = {"now": 1000, "skip_active_s": 15, "camera": camera, "already_seen": {removed.name}}
    original = delta(files, tmp_path, **options)
    ordered = delta(files, tmp_path, transfer_order="incidents_recent", **options)
    assert ordered.active_skipped == 2
    assert Counter(ordered.files) == Counter(original.files)
    assert replace(ordered, files=original.files) == original
