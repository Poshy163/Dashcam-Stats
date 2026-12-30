"""Ordering only, after eligibility and duplicate checks on an inventory."""

from __future__ import annotations

from collections import deque
from datetime import datetime

from app.db.models import CameraRole
from app.ingest.adb import LOCKED_DIRNAME
from app.ingest.models import RemoteFile
from app.scanner.naming import DEFAULT_PAIR_WINDOW_S, parse_recording_name

# Three recent groups, then one from the oldest end of the same directory.
_OLDEST_EVERY = 4


def _groups(files: list[RemoteFile]) -> deque[list[RemoteFile]]:
    """Keep both lenses adjacent without requiring a complete pair to copy a clip."""
    stamped = []
    for item in files:
        parsed = parse_recording_name(item.name)
        # Rank unknown names at the older end, where they still get regular turns.
        # The camera's local filename clock avoids dependence on server time, local
        # timezone or the card's last-write timestamp, which can reflect a repair.
        when = parsed.started_at if parsed else datetime.min
        stamped.append((when, item, parsed.role if parsed else None))
    stamped.sort(key=lambda entry: (entry[0], entry[1].name), reverse=True)

    groups: deque[list[RemoteFile]] = deque()
    waiting: dict[CameraRole, list[tuple[datetime, list[RemoteFile]]]] = {
        CameraRole.FRONT: [],
        CameraRole.REAR: [],
    }
    for when, item, role in stamped:
        if role in (CameraRole.FRONT, CameraRole.REAR):
            # Traversal is newest first, so the last unmatched opposite lens is
            # closest. Anything behind it is further away. Match each clip once.
            peers = waiting[CameraRole.REAR if role is CameraRole.FRONT else CameraRole.FRONT]
            if peers and (peers[-1][0] - when).total_seconds() <= DEFAULT_PAIR_WINDOW_S:
                _, pair = peers.pop()
                if role is CameraRole.FRONT:
                    pair.insert(0, item)
                else:
                    pair.append(item)
                continue
            group = [item]
            waiting[role].append((when, group))
            groups.append(group)
        else:
            groups.append([item])
    return groups


def incidents_recent(files: list[RemoteFile]) -> list[RemoteFile]:
    """Drain locked directories first and give ordinary backlog regular turns.

    The transport sends a directory at a time. Match only inside each directory
    and preserve its exact path, so this option needs no extra listeners or probes.
    """
    directories: dict[str, list[RemoteFile]] = {}
    for item in files:
        directories.setdefault(item.directory, []).append(item)

    def locked(path: str) -> bool:
        return path.rstrip("/").rsplit("/", 1)[-1] == LOCKED_DIRNAME

    ordered: list[RemoteFile] = []
    for path in sorted(directories, key=locked, reverse=True):
        groups = _groups(directories[path])
        for position in range(1, len(groups) + 1):
            oldest = position % _OLDEST_EVERY == 0
            ordered.extend(groups.pop() if oldest else groups.popleft())
    return ordered
