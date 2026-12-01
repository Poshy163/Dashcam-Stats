"""PostgreSQL support: schema creation and the few SQL functions SQLite has and it lacks.

Phase 3 of docs/platform-migration-plan-2026-11-30.md. SQLite remains the default and the
deployed database; PostgreSQL is selected with ``DASHCAM_DATABASE_URL`` (for example
``postgresql+asyncpg://user:password@host/dashcam``).

**Schema.** The 36 Alembic migrations were written for SQLite, several in raw SQLite DDL,
and replaying that history on an empty PostgreSQL database would buy nothing: there is no
PostgreSQL deployment to carry forward. A new PostgreSQL database is therefore created from
the models and stamped at the current head. Migrations from here on must work on both
dialects (``op.get_context().dialect.name``), and the test suite runs on both.

**What is deliberately not created.** The map revision and heat-cell machinery
(``map_source_state``, ``map_heat_cells``, ``map_heat_dirty`` and the thirty-odd triggers
behind them, migrations 0029, 0031 and 0033) is SQLite-only, and the code that reads it
already falls back to computing live on any other dialect (``app.api.map_cache``,
``app.api.heat_cells``). Phase 4 replaces it with PostGIS vector tiles rather than porting
it.

**Compatibility functions.** Code written against SQLite calls ``round(double, int)``,
which PostgreSQL only defines for ``numeric``. Defining it here (IMMUTABLE, so expression
indexes may use it) keeps one SQL text for both dialects instead of a branch at every call.
"""

from __future__ import annotations

from sqlalchemy import Connection, text

from app.core.logging import get_logger

log = get_logger(__name__)

#: Held for the duration of schema creation, so two processes starting together against an
#: empty database cannot both create it. Arbitrary, stable, and private to this app.
SCHEMA_LOCK_KEY = 7_335_210_041

COMPAT_FUNCTIONS: tuple[str, ...] = (
    """
    CREATE OR REPLACE FUNCTION round(value double precision, places integer)
    RETURNS double precision
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT round(value::numeric, places)::double precision $$
    """,
    # SQLite's planner hints; plain identity functions here.
    """
    CREATE OR REPLACE FUNCTION likely(condition boolean) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT condition $$
    """,
    """
    CREATE OR REPLACE FUNCTION unlikely(condition boolean) RETURNS boolean
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT condition $$
    """,
)


def install_compat_functions(connection: Connection) -> None:
    for statement in COMPAT_FUNCTIONS:
        connection.execute(text(statement))


def create_schema(connection: Connection) -> bool:
    """Create the schema from the models and stamp head, unless it already exists.

    Returns True when it created the schema. Runs in the caller's transaction.
    """
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect

    from app.db.models import Base
    from app.db.session import alembic_config

    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
    install_compat_functions(connection)
    if inspect(connection).has_table("alembic_version"):
        return False
    Base.metadata.create_all(connection)
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    MigrationContext.configure(connection).stamp(
        ScriptDirectory.from_config(alembic_config()), head
    )
    log.info("created the PostgreSQL schema from the models", revision=head)
    return True
