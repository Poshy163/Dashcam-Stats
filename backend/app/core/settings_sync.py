"""Keep each process's settings cache current when another process changes a setting.

The settings service caches every value in memory and tells subscribers when one changes
-- within one process. With the web and the worker in separate processes, a change made
through the UI lands in the web process's cache and nowhere else: the worker would keep
analysing with the old detection model, worker count and scan interval until restarted.

Each process therefore announces its own changes in a small shared file, and reloads from
the database when the file shows a change made by somebody else. A reload dispatches to
local subscribers exactly as a local change would, so the worker pool still resizes itself
and the scheduler still re-reads its intervals.
"""

from __future__ import annotations

import asyncio
import contextlib
import os

from app.core import shared_state
from app.core.logging import get_logger
from app.core.settings_service import SettingsChange, SettingsService

log = get_logger(__name__)

TOKEN = "settings"
POLL_S = 1.0


class SettingsSync:
    def __init__(self, service: SettingsService) -> None:
        self._service = service
        self._reloading = False
        self._seen: tuple[object, object] | None = None
        self._unsubscribe = service.subscribe(self._announce, name="settings-sync")
        self.reloads = 0

    def _announce(self, change: SettingsChange) -> None:
        # A change this process only picked up from the other one is not news to it.
        if self._reloading:
            return
        with contextlib.suppress(OSError):
            shared_state.publish(TOKEN, {"version": change.version, "keys": sorted(change.keys)})

    async def check(self) -> bool:
        """Reload if another process announced a change since the last check."""
        document = shared_state.read(TOKEN)
        token = (document.get("pid"), document.get("written_at")) if document else None
        if token == self._seen:
            return False
        self._seen = token
        if document is None or document.get("pid") == os.getpid():
            return False
        self._reloading = True
        try:
            await self._service.reload()
        finally:
            self._reloading = False
        self.reloads += 1
        return True

    async def run(self) -> None:
        # The first look only records where things stand: this process loaded the table
        # moments ago, so an announcement written before it started is already in effect.
        document = shared_state.read(TOKEN)
        self._seen = (document.get("pid"), document.get("written_at")) if document else None
        while True:
            await asyncio.sleep(POLL_S)
            try:
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("could not follow a settings change", error=str(exc))

    def close(self) -> None:
        self._unsubscribe()
