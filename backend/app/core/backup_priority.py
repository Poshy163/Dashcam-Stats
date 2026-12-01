"""Coordinate server-side footage transfer and video processing.

The ingest counts its footage transfers here, and the queue, the scheduler and the map
warm-up stand back while any is running. In one process that is a counter. When analysis
runs in a worker process of its own (``app.core.roles``) the counter is in the other
process, so while a transfer is active the ingest side also publishes a beacon file that
the worker reads: refreshed every few seconds, and treated as gone once it goes stale, so
an ingest process that dies mid-transfer cannot hold analysis back for ever.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from app.core import roles, shared_state
from app.core.settings_service import get_settings_service

_active_footage_transfers = 0

_BEACON = "backup-priority"
_BEACON_REFRESH_S = 5.0
#: Several missed refreshes, so a slow disk cannot flicker priority off mid-transfer.
_BEACON_STALE_S = 20.0
#: The worker asks on every queue claim; reading the file at most once a second is plenty.
_BEACON_READ_INTERVAL_S = 1.0

_beacon: asyncio.Task[None] | None = None
_beacon_seen: tuple[float, bool] = (float("-inf"), False)


@asynccontextmanager
async def prioritize_footage_transfer() -> AsyncIterator[None]:
    """Give a footage pass priority across its listeners and retries.

    Registering a transfer never waits for the database or for previously admitted
    jobs. Cancelling one transfer releases only its own claim on the share.
    """
    global _active_footage_transfers
    _active_footage_transfers += 1
    if roles.is_split():
        _raise_beacon()
    try:
        yield
    finally:
        _active_footage_transfers -= 1
        if _active_footage_transfers == 0 and roles.is_split():
            _lower_beacon()


def _raise_beacon() -> None:
    global _beacon
    if _beacon is None or _beacon.done():
        _beacon = asyncio.create_task(_publish_beacon(), name="backup-priority-beacon")


async def _publish_beacon() -> None:
    while True:
        with contextlib.suppress(OSError):
            shared_state.publish(_BEACON, {"transfers": _active_footage_transfers})
        await asyncio.sleep(_BEACON_REFRESH_S)


def _lower_beacon() -> None:
    global _beacon
    if _beacon is not None:
        _beacon.cancel()
        _beacon = None
    shared_state.withdraw(_BEACON)


def _transfers_active() -> bool:
    global _beacon_seen
    if roles.role() != roles.WORKER:
        return _active_footage_transfers > 0
    now = time.monotonic()
    if now - _beacon_seen[0] >= _BEACON_READ_INTERVAL_S:
        present = shared_state.read(_BEACON, max_age_s=_BEACON_STALE_S) is not None
        _beacon_seen = (now, present)
    return _beacon_seen[1]


def backup_priority_active() -> bool:
    return _transfers_active() and bool(
        get_settings_service().get_nowait("processing.prioritize_footage_backup")
    )
