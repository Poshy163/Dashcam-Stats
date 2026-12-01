"""SQL that has to be spelled differently on SQLite and PostgreSQL.

Kept to the few constructs SQLAlchemy does not already translate. Each renders exactly what
the code wrote before on SQLite -- the text matters there, because SQLite matches an
expression index by structure (``ix_telemetry_heat_cells`` indexes
``strftime('%s', captured_at)`` and is only used when a query says precisely that).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import BigInteger, Float


def dialect_name() -> str:
    from app.db.session import get_engine

    return get_engine().dialect.name


def dialect_insert(table: Any):
    """``INSERT`` supporting ``on_conflict_do_nothing``/``_do_update`` on this database.

    SQLite's and PostgreSQL's insert constructs share that API, ``excluded`` included, but
    each compiles only for its own dialect.
    """
    if dialect_name() == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(table)


class greatest(FunctionElement):
    """The larger of its arguments: SQLite's two-argument ``max``, PostgreSQL's ``GREATEST``."""

    inherit_cache = True


@compiles(greatest)
@compiles(greatest, "sqlite")
def _greatest_sqlite(element, compiler, **kw):
    return f"max({compiler.process(element.clauses, **kw)})"


@compiles(greatest, "postgresql")
def _greatest_postgresql(element, compiler, **kw):
    return f"GREATEST({compiler.process(element.clauses, **kw)})"


async def execute_rows_counted(executor: Any, statement: Any, rows: list[dict]) -> int:
    """Run ``statement`` once per row and return how many rows it changed.

    SQLite's driver reports the total for an executemany. asyncpg reports -1, and folding
    the rows into one multi-row statement is not equivalent: an upsert that meets the same
    key twice in one statement is an error on PostgreSQL, where SQLite applied the rows in
    order. So PostgreSQL gets one execution per row.
    """
    if not rows:
        return 0
    # A session or a connection: only the session has get_bind().
    dialect = getattr(executor, "dialect", None) or executor.get_bind().dialect
    if dialect.name != "postgresql":
        result = await executor.execute(statement, rows)
        return max(0, int(result.rowcount or 0))
    changed = 0
    for row in rows:
        result = await executor.execute(statement, row)
        changed += max(0, int(result.rowcount or 0))
    return changed


class number_after(FunctionElement):
    """The number that follows ``marker`` in a text column, as a float.

    SQLite's CAST reads the leading number of any text, so ``CAST(substr(message,
    instr(message, ' soc=') + 5) AS REAL)`` turns ``" soc=72 | event=..."`` into 72.0.
    PostgreSQL refuses that cast, and has no ``instr``; it extracts the number with a
    pattern instead. A row without one is NULL on PostgreSQL, where SQLite gave 0.0.
    """

    type = Float()
    inherit_cache = True

    def __init__(self, column: Any, marker: str) -> None:
        self.marker = marker
        super().__init__(column)


@compiles(number_after)
@compiles(number_after, "sqlite")
def _number_after_sqlite(element, compiler, **kw):
    column = compiler.process(element.clauses, **kw)
    marker = element.marker.replace("'", "''")
    offset = len(element.marker)
    return f"CAST(substr({column}, instr({column}, '{marker}') + {offset}) AS REAL)"


@compiles(number_after, "postgresql")
def _number_after_postgresql(element, compiler, **kw):
    import re

    column = compiler.process(element.clauses, **kw)
    pattern = re.escape(element.marker).replace("'", "''").replace("%", "%%")
    return f"CAST(substring({column} FROM '{pattern}(-?[0-9]+(?:[.][0-9]+)?)') AS DOUBLE PRECISION)"


class observation_second(FunctionElement):
    """A key for "one second of observation": the fix's epoch second, else its own row.

    SQLite spells it ``coalesce(strftime('%s', captured_at), id)`` -- text for a timed fix,
    an integer id for a time-less one, and since text never equals an integer the two can
    never be counted as the same second. That exact text is also what the
    ``ix_telemetry_heat_cells`` expression index is built on. PostgreSQL's coalesce needs
    one type, so a time-less fix keys on its negated id, which no epoch second here can be.
    """

    type = BigInteger()
    inherit_cache = True


@compiles(observation_second)
@compiles(observation_second, "sqlite")
def _observation_second_sqlite(element, compiler, **kw):
    captured_at, row_id = (compiler.process(c, **kw) for c in element.clauses)
    return f"coalesce(strftime('%s', {captured_at}), {row_id})"


@compiles(observation_second, "postgresql")
def _observation_second_postgresql(element, compiler, **kw):
    captured_at, row_id = (compiler.process(c, **kw) for c in element.clauses)
    return f"coalesce(CAST(floor(extract(epoch FROM {captured_at})) AS BIGINT), -{row_id})"
