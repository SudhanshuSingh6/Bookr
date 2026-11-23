"""Async database engine and session factory (SQLAlchemy 2.x + asyncpg).

PostgreSQL is the single source of truth for seat state, so every connection
gets the safety timeouts from BUILD_PLAN.md "Critical rules":
  - lock_timeout: a statement waiting on a row lock gives up after 5 s instead of hanging
  - statement_timeout: no single statement runs longer than 15 s
  - idle_in_transaction_session_timeout: a transaction left open (e.g. a crashed request)
    is killed after 30 s, releasing its locks
Together they keep every live request well under the 60 s idempotency takeover window.
"""

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.core.config import get_settings

# Sent to PostgreSQL when each connection opens (asyncpg `server_settings`).
SESSION_TIMEOUTS = {
    "lock_timeout": "5s",
    "statement_timeout": "15s",
    "idle_in_transaction_session_timeout": "30s",
}


def make_engine(url: str, **kwargs) -> AsyncEngine:
    """Build an engine. Used by the app, by Alembic and by tests (with the test DB URL)."""
    return create_async_engine(
        url,
        pool_pre_ping=True,  # drop dead connections (e.g. after a DB restart) before use
        connect_args={"server_settings": SESSION_TIMEOUTS},
        **kwargs,
    )


engine = make_engine(get_settings().database_url(), pool_size=10, max_overflow=10)

# expire_on_commit=False: objects stay readable after commit, so a router can build
# its response from them without another round-trip to the database.
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
