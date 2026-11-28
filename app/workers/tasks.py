"""Celery tasks. Each one only wraps a plain async service function.

How a Celery task runs our async database code (decided in sub-phase 3.2):
  Celery's default (prefork) workers run ordinary synchronous Python, but all our database
  code is async (asyncpg). Each task run therefore starts its own event loop with
  asyncio.run() and builds a fresh engine with NullPool (one connection, closed at the
  end). The API's pooled engine can't be reused: asyncpg connections belong to the event
  loop that opened them, and every asyncio.run() makes a new loop. One connection per run,
  once a minute, costs nothing.

  Rejected: a second, synchronous copy of the logic (psycopg), since that is two code paths and two
  drivers for the same seat rule, which could drift apart. Also rejected: a long-lived
  event loop per worker process, which means more moving parts for no gain at this rate.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.database import make_engine
from app.services.expiry import ExpiryResult, expire_stale_holds
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)


def _database_url() -> str:
    return get_settings().database_url()  # a function, so tests can point it elsewhere


def run_with_session[T](fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run `fn(session)` to completion from synchronous code, on its own event loop."""

    async def main() -> T:
        engine = make_engine(_database_url(), poolclass=NullPool)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return asyncio.run(main())


@celery_app.task(name="app.workers.tasks.expire_holds")
def expire_holds() -> dict:
    result: ExpiryResult = run_with_session(expire_stale_holds)
    log.info("expired %d holds, freed %d seats", result.holds, result.seats)
    return {"holds": result.holds, "seats": result.seats}
