"""Apply ``advanced.log_level`` to the stdlib chain and the database sink, now and on change."""

from __future__ import annotations

from collections.abc import Callable

from app.core.logging import get_db_sink, set_log_level
from app.core.settings_service import SettingsService


def follow_log_level(settings: SettingsService) -> Callable[[], None]:
    """Apply the configured level and keep applying it. Returns the unsubscribe handle.

    Two levels exist and both must be wired. ``configure_logging`` sets the root logger
    from the ``DASHCAM_LOG_LEVEL`` environment variable, while the setting used to reach
    only the database sink -- and structlog's ``filter_by_level`` consults the stdlib
    logger before the sink ever sees a record, so choosing DEBUG in the UI produced no
    DEBUG line anywhere.
    """

    def apply(change: object = None) -> None:
        level = str(settings.get_nowait("advanced.log_level"))
        # The stdlib chain is taken over only once the operator has actually chosen a
        # level; overwriting DASHCAM_LOG_LEVEL with the schema default would make that
        # documented variable a silent no-op. A real change always wins.
        if change is not None or not settings.is_default("advanced.log_level"):
            set_log_level(level)
        sink = get_db_sink()
        if sink is not None:
            sink.set_min_level(level)

    apply()
    return settings.subscribe(apply, keys=("advanced.log_level",), name="log-level")
