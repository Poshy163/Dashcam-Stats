"""PostgreSQL support: schema creation and the few SQL functions SQLite has and it lacks.

Phase 3 of docs/platform-migration-plan-2026-11-30.md. SQLite remains the default and the
deployed database; PostgreSQL is selected with ``DASHCAM_DATABASE_URL`` (for example
``postgresql+asyncpg://user:password@host/dashcam``).

**Schema.** The 36 Alembic migrations were written for SQLite, several in raw SQLite DDL,
and replaying that history on an empty PostgreSQL database would buy nothing: there is no
PostgreSQL deployment to carry forward. A new PostgreSQL database is therefore created from
the models and stamped at the current head. Migrations from here on must work on both
dialects (``op.get_context().dialect.name``), and the test suite runs on both.

**The map revision, coarser.** On SQLite thirty-odd triggers (migrations 0029, 0031,
0033) keep a revision that moves only when a *published* map input changes, per-journey
route revisions, and a set of dirty heat cells. Here ``map_source_state.revision`` is moved
by statement-level triggers on the same tables and columns, without the row conditions:
any change to telemetry positions, recording visibility, journey motion or cameras. That
is enough for the in-memory and on-disk map caches (``app.api.map_cache``) to work, at the
cost of invalidating them a little more often. The per-journey route revisions and the
incremental heat cells stay SQLite-only (their readers compute live elsewhere); Phase 4
replaces all of it with PostGIS vector tiles.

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


#: Table -> the columns whose change can alter a published map layer. The same lists the
#: SQLite triggers watch (migrations 0029 and 0033).
MAP_INPUTS: dict[str, tuple[str, ...]] = {
    "telemetry_points": (
        "id",
        "recording_id",
        "journey_id",
        "has_fix",
        "lat",
        "lon",
        "captured_at",
        "t_offset_s",
        "gps_quality",
        "speed_kmh",
        "breaks_segment",
    ),
    "recordings": ("id", "state", "ignored", "processed_at", "telemetry_revision", "camera_id"),
    "journeys": ("id", "motion_json"),
    "cameras": ("id", "role", "key"),
}


def install_map_revision(connection: Connection) -> None:
    """Create ``map_source_state`` and the triggers that move its revision. Idempotent."""
    connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS map_source_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                revision BYTEA NOT NULL CHECK (length(revision) = 16)
            )
            """
        )
    )
    connection.execute(
        text(
            "INSERT INTO map_source_state (id, revision) "
            "VALUES (1, decode(md5(random()::text || clock_timestamp()::text), 'hex')) "
            "ON CONFLICT (id) DO NOTHING"
        )
    )
    connection.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION map_source_bump() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                UPDATE map_source_state
                SET revision = decode(md5(random()::text || clock_timestamp()::text), 'hex')
                WHERE id = 1;
                RETURN NULL;
            END $$
            """
        )
    )
    for table, columns in MAP_INPUTS.items():
        for suffix, event in (
            ("rows", "INSERT OR DELETE OR TRUNCATE"),
            ("update", f"UPDATE OF {', '.join(columns)}"),
        ):
            name = f"map_source_{table}_{suffix}"
            connection.execute(text(f'DROP TRIGGER IF EXISTS "{name}" ON "{table}"'))
            connection.execute(
                text(
                    f'CREATE TRIGGER "{name}" AFTER {event} ON "{table}" '
                    "FOR EACH STATEMENT EXECUTE FUNCTION map_source_bump()"
                )
            )


def create_schema(connection: Connection) -> bool:
    """Create the schema from the models and stamp head, unless it already exists.

    Returns True when it created the schema. Runs in the caller's transaction.
    """
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect

    from app.db.models import Base, HevcArchive
    from app.db.session import alembic_config

    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK_KEY})
    install_compat_functions(connection)
    if inspect(connection).has_table("alembic_version"):
        HevcArchive.__table__.create(connection, checkfirst=True)
        # Idempotent, so a database created before the map revision existed gains it.
        install_map_revision(connection)
        return False
    Base.metadata.create_all(connection)
    install_map_revision(connection)
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    MigrationContext.configure(connection).stamp(
        ScriptDirectory.from_config(alembic_config()), head
    )
    log.info("created the PostgreSQL schema from the models", revision=head)
    return True
