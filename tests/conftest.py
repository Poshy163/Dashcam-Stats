"""Shared test fixtures.

Video fixtures are *generated*, not committed. ``backend/scripts/make_fixtures.py``
synthesises clips that match the real dashcam format — MPEG-TS, H.264 Baseline, 1920x1080,
front/rear split, and a 1 Hz burned-in telemetry overlay — so the tests exercise the real
code paths without publishing anyone's actual driving footage.

Generation needs ffmpeg. Tests that genuinely need video are skipped when it is absent;
everything else (settings, retention safety, journey grouping, migrations, the API) runs
regardless, so a developer without ffmpeg still gets a useful suite.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND = REPO_ROOT / "backend"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


# --------------------------------------------------------------------------------------
# Media fixtures
# --------------------------------------------------------------------------------------


def _ffmpeg() -> str | None:
    return shutil.which("ffmpeg")


@pytest.fixture(scope="session")
def ffmpeg_path() -> str:
    path = _ffmpeg()
    if not path:
        pytest.skip("ffmpeg not available; skipping tests that need real video")
    return path


@pytest.fixture(scope="session")
def fixture_dir(ffmpeg_path: str) -> Path:
    """Directory of synthetic dashcam clips, generated once per session if missing.

    Regeneration is keyed on the expected filenames rather than a timestamp, so a normal
    run costs nothing after the first.
    """
    expected = {
        "20260804174353_camera_0.ts",  # front, GPS, with audio
        "20260804174354_camera_1.ts",  # rear, GPS, no audio, 1s filename offset
        "20260804174359_camera_0.ts",  # contiguous next segment (same journey)
        "20260805150358_camera_0.ts",  # no GPS fix: E:00.0000 N:00.0000
        "20260803091500_camera_0.ts",  # other day (separate journey)
        "20260807214113_camera_0.ts",  # zero bytes
        "20260807214114_camera_0.ts",  # not a transport stream
        "20260807214200_camera_0.ts",  # truncated mid-GOP
    }
    missing = {n for n in expected if not (FIXTURE_DIR / n).exists()}
    if missing:
        subprocess.run(
            [
                sys.executable,
                str(BACKEND / "scripts" / "make_fixtures.py"),
                "--out",
                str(FIXTURE_DIR),
                "--ffmpeg",
                ffmpeg_path,
            ],
            check=True,
            capture_output=True,
        )
    return FIXTURE_DIR


@pytest.fixture
def front_clip(fixture_dir: Path) -> Path:
    """A front-camera segment with a moving GPS fix and rising speed."""
    return fixture_dir / "20260804174353_camera_0.ts"


@pytest.fixture
def rear_clip(fixture_dir: Path) -> Path:
    """The rear counterpart, whose filename is deliberately 1 s off the front."""
    return fixture_dir / "20260804174354_camera_1.ts"


@pytest.fixture
def nofix_clip(fixture_dir: Path) -> Path:
    """Parked, no satellite fix — the ``E:00.0000 N:00.0000`` case."""
    return fixture_dir / "20260805150358_camera_0.ts"


@pytest.fixture
def damaged_clips(fixture_dir: Path) -> dict[str, Path]:
    """The failure modes that genuinely occur in the real corpus."""
    return {
        "zero_byte": fixture_dir / "20260807214113_camera_0.ts",
        "garbage": fixture_dir / "20260807214114_camera_0.ts",
        "truncated": fixture_dir / "20260807214200_camera_0.ts",
    }


# --------------------------------------------------------------------------------------
# Application fixtures
# --------------------------------------------------------------------------------------


# --------------------------------------------------------------------------------------
# PostgreSQL mode (Phase 3 of docs/platform-migration-plan-2026-11-30.md)
#
# With DASHCAM_TEST_POSTGRES_URL set to an administrative connection
# (postgresql://user:password@host:port/postgres), every test that uses ``app_config`` gets
# a database of its own, cloned from a template that each pytest-xdist worker builds once
# with the application's own schema creation. Without it, the suite runs on SQLite exactly
# as before. Tests of SQLite itself are marked ``sqlite_only`` and skipped in this mode.
# --------------------------------------------------------------------------------------

POSTGRES_ADMIN_URL = os.environ.get("DASHCAM_TEST_POSTGRES_URL")


class _PostgresDatabase:
    def __init__(self, admin_url: str, name: str) -> None:
        from sqlalchemy.engine import make_url

        self._admin_url = admin_url
        self.name = name
        url = make_url(admin_url).set(database=name)
        self.async_url = url.set(drivername="postgresql+asyncpg").render_as_string(
            hide_password=False
        )

    def drop(self) -> None:
        _admin_execute(self._admin_url, f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')


def _admin_execute(admin_url: str, statement: str) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(admin_url).set(drivername="postgresql+psycopg")
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()


_postgres_template: str | None = None


def _postgres_template_name() -> str:
    """Build this worker's template once: the schema exactly as the app creates it."""
    global _postgres_template
    if _postgres_template is not None:
        return _postgres_template
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    name = f"dashcam_test_template_{worker}_{os.getpid()}"
    _admin_execute(POSTGRES_ADMIN_URL, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    _admin_execute(POSTGRES_ADMIN_URL, f'CREATE DATABASE "{name}"')
    from app.db.postgres import create_schema

    url = make_url(POSTGRES_ADMIN_URL).set(drivername="postgresql+psycopg", database=name)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            create_schema(connection)
    finally:
        engine.dispose()
    _postgres_template = name
    return name


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Drop this worker's template. Each run names its own, so none would ever be reused."""
    global _postgres_template
    if _postgres_template is None:
        return
    name, _postgres_template = _postgres_template, None
    _admin_execute(POSTGRES_ADMIN_URL, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _postgres_database() -> _PostgresDatabase:
    import uuid

    template = _postgres_template_name()
    name = f"dashcam_test_{uuid.uuid4().hex[:16]}"
    _admin_execute(POSTGRES_ADMIN_URL, f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    return _PostgresDatabase(POSTGRES_ADMIN_URL, name)


def _skip_sqlite_only(items: list[pytest.Item]) -> None:
    if not POSTGRES_ADMIN_URL:
        return
    skip = pytest.mark.skip(reason="tests SQLite itself; running on PostgreSQL")
    for item in items:
        if item.get_closest_marker("sqlite_only"):
            item.add_marker(skip)


@pytest.fixture
def temp_dirs(tmp_path: Path) -> tuple[Path, Path]:
    """An isolated (data_dir, footage_dir) pair.

    Both are real directories on the test's own tmpfs so that retention's mount and
    writability probes have something genuine to inspect.
    """
    data = tmp_path / "data"
    footage = tmp_path / "dashcam"
    data.mkdir()
    footage.mkdir()
    return data, footage


@pytest.fixture
def app_config(temp_dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch):
    """Point the app at the temporary directories and clear the config cache.

    ``get_config`` is ``lru_cache``d, so the cache must be cleared on the way in *and*
    on the way out; otherwise one test's temp path leaks into the next one's config.
    """
    from app.config import get_config

    data, footage = temp_dirs
    monkeypatch.setenv("DASHCAM_DATA_DIR", str(data))
    monkeypatch.setenv("DASHCAM_FOOTAGE_DIR", str(footage))
    database = _postgres_database() if POSTGRES_ADMIN_URL else None
    if database is not None:
        monkeypatch.setenv("DASHCAM_DATABASE_URL", database.async_url)
    else:
        monkeypatch.delenv("DASHCAM_DATABASE_URL", raising=False)
    get_config.cache_clear()

    cfg = get_config()
    cfg.ensure_dirs()
    yield cfg

    # The footage-tree measurement cache is process-wide and keyed on the path. Temporary
    # directories are unique per test so a stale entry cannot normally be read back, but a
    # cleared cache is one less thing that can make a test depend on its neighbours.
    from app.core.paths import forget_tree_measurements

    forget_tree_measurements()
    get_config.cache_clear()
    if database is not None:
        database.drop()


@pytest.fixture
async def db_session(app_config) -> AsyncIterator:
    """A migrated, seeded database with the settings service live.

    The settings service is initialised here rather than in its own fixture because
    almost everything under test reads configuration through it, and a half-initialised
    service fails in a confusing way (`RuntimeError: settings service is not initialised`)
    far from the code that actually needed it.
    """
    from app.auth import ratelimit
    from app.auth.service import reset_auth_state
    from app.core.settings_service import (
        init_settings_service,
        set_settings_service,
        shutdown_settings_service,
    )
    from app.db.session import dispose_engine, get_session_factory, init_db, session_scope

    await init_db()
    await init_settings_service(get_session_factory())
    # Whether an account exists and who has failed to sign in are both process-wide, for
    # the same reason the settings cache is: the gate answers them without a query. Left
    # standing, one test's account would decide whether the next one's requests are
    # challenged.
    reset_auth_state()
    ratelimit.reset()
    # Each test gets a cold in-process aggregate and per-journey geometry cache.
    from app.api import map_cache

    map_cache.clear()

    try:
        async with session_scope() as session:
            yield session
    finally:
        reset_auth_state()
        ratelimit.reset()
        map_cache.clear()
        await shutdown_settings_service()
        # Reset the process-wide singleton so the next test does not inherit this
        # database's settings cache.
        set_settings_service(None)
        await dispose_engine()


@pytest.fixture
async def client(db_session):
    """Talks to the real app over ASGI.

    The lifespan is deliberately not run: it would start the worker pool and scheduler,
    which these tests neither need nor want. `db_session` has already migrated the
    database and initialised the settings service, which is what the routes depend on.
    """
    import httpx
    from httpx import ASGITransport

    from app.main import app

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="Run only the I-th of N groups of test files (CI runs the groups in parallel).",
    )


def _shard_of_each_file(items: list[pytest.Item], total: int) -> dict[str, int]:
    """Deal test files to ``total`` groups, biggest first, each to the lightest group.

    Whole files, so a module's fixtures are set up once. Weighted by test count, which is a
    rough proxy for time but needs no stored timings, and deterministic: every xdist worker
    collects the same items and must arrive at the same split.
    """
    counts: dict[str, int] = {}
    for item in items:
        path = item.nodeid.split("::", 1)[0]
        counts[path] = counts.get(path, 0) + 1
    loads = [0] * total
    owner: dict[str, int] = {}
    for path in sorted(counts, key=lambda name: (-counts[name], name)):
        group = loads.index(min(loads))
        owner[path] = group
        loads[group] += counts[path]
    return owner


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    _skip_sqlite_only(items)
    spec = config.getoption("--shard")
    if not spec:
        return
    try:
        index, total = (int(part) for part in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard expects I/N, got {spec!r}") from None
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {spec}: I must be between 1 and N")
    owner = _shard_of_each_file(items, total)
    keep, drop = [], []
    for item in items:
        (keep if owner[item.nodeid.split("::", 1)[0]] == index - 1 else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "needs_ffmpeg: requires a real ffmpeg binary")
    config.addinivalue_line("markers", "slow: decodes video and takes a few seconds")
    # Keep tests from ever reaching a real share, whatever the developer's environment says.
    os.environ.pop("DASHCAM_SMB_URL", None)

    # The default proactor policy is left in place on Windows. An earlier version forced
    # the selector policy here, which broke every test that shells out to ffmpeg:
    # SelectorEventLoop raises NotImplementedError from create_subprocess_exec, and only
    # the proactor loop can spawn subprocesses on Windows. aiosqlite runs its work in a
    # thread and is happy either way, so there is nothing to trade off.
