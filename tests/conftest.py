"""Shared test fixtures.

Tests run against a real, separate PostgreSQL database (`bookr_test`), never SQLite:
the booking guarantees rely on Postgres features (exclusion constraints, partial
unique indexes, row locks) that SQLite doesn't have.

Lifecycle:
  1. once per run: drop and recreate `bookr_test`, then `alembic upgrade head` on it,
     so tests always run against the real migrations (not `create_all`)
  2. before each test: TRUNCATE every table, so tests never depend on each other
  3. the app's `get_db` dependency is overridden to use the test database
"""

import asyncio
from collections.abc import AsyncIterator

import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from alembic import command
from app.core.config import get_settings
from app.core.database import make_engine
from app.core.deps import get_db
from app.main import app

settings = get_settings()
TEST_DB = settings.postgres_test_db


def _alembic_upgrade(url: str) -> None:
    cfg = Config("alembic.ini")
    cfg.attributes["database_url"] = url
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")


@pytest_asyncio.fixture(scope="session")
async def test_engine() -> AsyncIterator[AsyncEngine]:
    # Safety check: never let the test suite wipe the development database.
    assert TEST_DB != settings.postgres_db, "POSTGRES_TEST_DB must differ from POSTGRES_DB"

    # CREATE/DROP DATABASE can't run inside a transaction, hence AUTOCOMMIT.
    admin = make_engine(settings.database_url("postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{TEST_DB}"'))
    await admin.dispose()

    url = settings.database_url(TEST_DB)
    # Alembic's env.py calls asyncio.run(), which can't run inside this event loop,
    # so the migration runs in a worker thread with its own loop.
    await asyncio.to_thread(_alembic_upgrade, url)

    engine = make_engine(url, pool_size=20, max_overflow=0)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(scope="session")
async def session_factory(test_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, expire_on_commit=False)


@pytest_asyncio.fixture(autouse=True)
async def clean_tables(test_engine: AsyncEngine) -> None:
    """Empty every table before each test (keeps the schema and alembic_version)."""
    async with test_engine.begin() as conn:
        tables = (
            (
                await conn.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                    )
                )
            )
            .scalars()
            .all()
        )
        if tables:
            names = ", ".join(f'"{t}"' for t in tables)
            await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest_asyncio.fixture
async def db_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """A session on the test DB, for tests that call services directly (no HTTP)."""
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def client(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    """HTTP client for the app, with `get_db` pointed at the test database."""

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
