"""Sub-phase 1.2: the test database is real PostgreSQL, fully migrated, and isolated."""

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings


async def test_round_trip(db_session: AsyncSession):
    assert (await db_session.execute(text("SELECT 1"))).scalar_one() == 1


async def test_tests_never_touch_the_dev_database(db_session: AsyncSession):
    current = (await db_session.execute(text("SELECT current_database()"))).scalar_one()
    assert current == get_settings().postgres_test_db


async def test_migrations_are_at_head(db_session: AsyncSession):
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    applied = (
        await db_session.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()
    assert applied == head


async def test_btree_gist_is_installed(db_session: AsyncSession):
    # Needed by the shows EXCLUDE constraint (sub-phase 1.5).
    found = await db_session.execute(
        text("SELECT 1 FROM pg_extension WHERE extname = 'btree_gist'")
    )
    assert found.scalar_one_or_none() == 1


async def test_safety_timeouts_are_set_on_every_connection(db_session: AsyncSession):
    # From BUILD_PLAN.md: no live request may approach the 60 s idempotency takeover window.
    async def show(name: str) -> str:
        return (await db_session.execute(text(f"SHOW {name}"))).scalar_one()

    assert await show("lock_timeout") == "5s"
    assert await show("statement_timeout") == "15s"
    assert await show("idle_in_transaction_session_timeout") == "30s"
