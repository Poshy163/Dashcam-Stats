"""Copy a SQLite library into an empty PostgreSQL database, then prove the copy.

Phase 3 of docs/platform-migration-plan-2026-11-30.md:

    python -m app.db.copy_to_postgres --source /data/dashcam.db \\
        --target postgresql+psycopg://dashcam:secret@postgres/dashcam

Read the source from a backup snapshot (Settings > Advanced, or ``sqlite3 .backup``), never
from the live file: it is opened read-only and immutable, and a database being written
while it is read would give a copy of no single moment.

How it copies. Each table goes through PostgreSQL's ``COPY`` in foreign-key order, values
exactly as SQLite stored them: PostgreSQL parses SQLite's text for booleans (0/1),
timestamps (UTC, no zone -- the session runs in UTC) and JSON itself, so nothing is
converted in Python on the way and nothing can be converted differently. Id sequences are
then moved past the highest copied id.

How it proves it. Per table: the row count, the sum of ids and the highest id must match,
and a spread of whole rows (every column, read back through the models' own types on both
sides) must compare equal. Any difference fails the run with the table and the column.

Only columns the models declare are copied. The SQLite-only map machinery
(``map_source_state``, ``map_heat_*`` and their triggers, ``journeys.route_revision``) is
rebuilt state that PostgreSQL computes live instead (see app.db.postgres).
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Table, create_engine, func, select, text
from sqlalchemy.engine import Engine, make_url

BATCH = 5_000
SAMPLE_ROWS = 400


@dataclass
class TableReport:
    name: str
    rows: int = 0
    seconds: float = 0.0
    problems: list[str] = field(default_factory=list)


def _sqlite_columns(source: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in source.execute(f'PRAGMA table_info("{table}")')]


def _batches(cursor: sqlite3.Cursor) -> Iterator[list[tuple]]:
    while rows := cursor.fetchmany(BATCH):
        yield rows


def copy_table(source: sqlite3.Connection, target, table: Table) -> TableReport:
    report = TableReport(table.name)
    started = time.perf_counter()
    present = set(_sqlite_columns(source, table.name))
    columns = [column.name for column in table.columns if column.name in present]
    missing = [column.name for column in table.columns if column.name not in present]
    if missing:
        # A model column the source never had: the source is older than this code.
        report.problems.append(f"source lacks columns {missing}; migrate it first")
        return report
    quoted = ", ".join(f'"{name}"' for name in columns)
    order = ' ORDER BY "id"' if "id" in present else ""
    cursor = source.execute(f'SELECT {quoted} FROM "{table.name}"{order}')
    with target.cursor() as out, out.copy(f'COPY "{table.name}" ({quoted}) FROM STDIN') as copy:
        for rows in _batches(cursor):
            for row in rows:
                copy.write_row(row)
            report.rows += len(rows)
    report.seconds = time.perf_counter() - started
    return report


def reset_sequences(target, tables: list[Table]) -> None:
    with target.cursor() as cursor:
        for table in tables:
            if "id" not in table.columns or not table.columns["id"].primary_key:
                continue
            cursor.execute(
                f"SELECT setval(pg_get_serial_sequence('\"{table.name}\"', 'id'), "
                f'COALESCE((SELECT max(id) FROM "{table.name}"), 0) + 1, false)'
            )


def verify_table(source_engine: Engine, target_engine: Engine, table: Table) -> list[str]:
    problems: list[str] = []
    with source_engine.connect() as source, target_engine.connect() as target:
        has_id = "id" in table.columns
        aggregates = [func.count()]
        if has_id:
            aggregates += [func.coalesce(func.sum(table.c.id), 0), func.max(table.c.id)]
        left = tuple(source.execute(select(*aggregates).select_from(table)).one())
        right = tuple(target.execute(select(*aggregates).select_from(table)).one())
        if [int(v or 0) for v in left] != [int(v or 0) for v in right]:
            problems.append(f"count/sum/max of ids differ: sqlite {left} vs postgresql {right}")
            return problems
        if not has_id or not left[0]:
            return problems
        # A spread of whole rows, every column through the models' own types.
        total = int(left[0])
        step = max(1, total // SAMPLE_ROWS)
        ids = [
            row[0]
            for row in source.execute(select(table.c.id).order_by(table.c.id)).fetchall()[::step]
        ][:SAMPLE_ROWS]
        query = select(table).where(table.c.id.in_(ids)).order_by(table.c.id)
        for a, b in zip(source.execute(query), target.execute(query), strict=True):
            for column in table.columns:
                if a._mapping[column.name] != b._mapping[column.name]:
                    problems.append(
                        f"row {a._mapping['id']} column {column.name}: "
                        f"{a._mapping[column.name]!r} vs {b._mapping[column.name]!r}"
                    )
                    if len(problems) >= 5:
                        return problems
    return problems


def run(source_path: Path, target_url: str, *, verify: bool = True) -> int:
    from app.db.models import Base
    from app.db.postgres import create_schema

    url = make_url(target_url)
    if url.get_backend_name() != "postgresql":
        print("--target must be a postgresql:// URL", file=sys.stderr)
        return 2
    url = url.set(drivername="postgresql+psycopg")
    target_engine = create_engine(url)
    with target_engine.begin() as connection:
        create_schema(connection)
        busy = [
            table.name
            for table in Base.metadata.sorted_tables
            if connection.execute(text(f'SELECT EXISTS (SELECT 1 FROM "{table.name}")')).scalar()
            and table.name not in ("app_settings", "cameras", "osd_profiles")
        ]
    if busy:
        print(f"the target already holds data in {busy}; copy only into an empty database")
        return 2

    source = sqlite3.connect(f"{source_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    reports: list[TableReport] = []
    tables = list(Base.metadata.sorted_tables)
    raw = target_engine.raw_connection()
    try:
        with raw.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
            # The rows seeded on first start are replaced by the library's own.
            for name in ("osd_profiles", "cameras", "app_settings"):
                cursor.execute(f'DELETE FROM "{name}"')
        for table in tables:
            report = copy_table(source, raw, table)
            reports.append(report)
            print(
                f"  {table.name:32s} {report.rows:>10,} rows  {report.seconds:6.1f} s", flush=True
            )
            if report.problems:
                raw.rollback()
                print(f"FAILED {table.name}: {report.problems}")
                return 1
        reset_sequences(raw, tables)
        # Ten million rows arrived with no planner statistics; without these the first
        # queries plan blind (measured: the Vehicles page 1.9 s before, 0.7 s after).
        with raw.cursor() as cursor:
            cursor.execute("ANALYZE")
        raw.commit()
    finally:
        raw.close()
        source.close()

    if not verify:
        return 0
    source_uri = f"{source_path.resolve().as_uri()}?mode=ro&immutable=1"
    source_engine = create_engine(
        "sqlite://", creator=lambda: sqlite3.connect(source_uri, uri=True, check_same_thread=False)
    )
    failed = False
    for table in tables:
        problems = verify_table(source_engine, target_engine, table)
        if problems:
            failed = True
            print(f"MISMATCH {table.name}:")
            for problem in problems:
                print(f"    {problem}")
    source_engine.dispose()
    target_engine.dispose()
    total = sum(report.rows for report in reports)
    print(f"{'FAILED' if failed else 'verified'}: {total:,} rows in {len(reports)} tables")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, required=True, help="a SQLite snapshot")
    parser.add_argument("--target", required=True, help="postgresql://user:password@host/db")
    parser.add_argument("--no-verify", action="store_true")
    args = parser.parse_args(argv)
    return run(args.source, args.target, verify=not args.no_verify)


if __name__ == "__main__":
    raise SystemExit(main())
