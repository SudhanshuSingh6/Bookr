"""Run one database transaction, retrying once on transient lock conflicts.

Every write path that locks seat rows (hold, release, confirm, cancel) runs through
`run_tx`. Ordered locking (always holds row first, then show_seats in seat_id order)
should prevent deadlocks; this is the safety net for when PostgreSQL still aborts a
transaction. The client gets a defined outcome (success, or 503 TRY_AGAIN), never a 500.
"""

from collections.abc import Awaitable, Callable

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError

# SQLSTATEs that mean "this transaction was aborted, but trying again may well work".
# PostgreSQL rolled the transaction back, so no state changed and a retry is safe.
RETRYABLE = {
    "40P01",  # deadlock_detected: PostgreSQL killed one of two transactions waiting on each other
    "40001",  # serialization_failure
    "55P03",  # lock_not_available: waited longer than lock_timeout (5 s) for a row lock
    "57014",  # query_canceled: statement_timeout (15 s) hit
}
ATTEMPTS = 2  # the first try + one retry

TRY_AGAIN = AppError(503, "TRY_AGAIN", "The system is busy; please try again", {"Retry-After": "1"})


def sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


async def run_tx[T](session: AsyncSession, fn: Callable[[], Awaitable[T]]) -> T:
    """Run `fn` and commit, as one transaction. On a retryable error, roll back and run
    the WHOLE transaction again once (re-reading everything, so no stale decisions).

    Any other error (including AppError, e.g. SEAT_UNAVAILABLE) rolls back and is raised:
    a half-done transaction never commits.

    Note: a rollback expires ORM objects loaded in this session, so `fn` must not rely on
    objects loaded before it (pass plain ids instead).
    """
    for attempt in range(1, ATTEMPTS + 1):
        try:
            result = await fn()
            await session.commit()
            return result
        except DBAPIError as exc:
            await session.rollback()
            if sqlstate(exc) not in RETRYABLE:
                raise
            if attempt == ATTEMPTS:
                raise TRY_AGAIN from exc
        except BaseException:
            await session.rollback()
            raise
    raise AssertionError("unreachable")
