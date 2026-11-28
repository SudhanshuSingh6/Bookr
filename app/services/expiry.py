"""Hold expiry cleanup (FR14), run by Celery Beat every minute (app/workers/tasks.py).

This is housekeeping, not correctness. The hold and confirm paths already judge every
deadline themselves on the database clock (ADR 003), so a booking is right even if this
job never runs. What it does: mark expired ACTIVE holds EXPIRED and free the seats they
still own, so the seat map and history are tidy.

Plain async service code, testable without a broker: the Celery task only wraps it.
"""

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tx import run_tx
from app.models.booking import Hold
from app.services.seats import release_held_seats


@dataclass
class ExpiryResult:
    holds: int = 0  # holds marked EXPIRED
    seats: int = 0  # seats set back to AVAILABLE


async def _expire_one(session: AsyncSession) -> tuple[int, int] | None:
    """One transaction: expire the next expired hold. None = there is none left."""
    # SKIP LOCKED: a hold some confirm (or release) has locked is skipped, never waited
    # on. If it is still expired afterwards, a later run picks it up. This also makes two
    # overlapping runs safe: they never pick the same hold.
    # `<=`, the same rule as the claim: at the deadline instant the hold is already over.
    hold_id = await session.scalar(
        select(Hold.id)
        .where(Hold.status == "ACTIVE", Hold.expires_at <= func.clock_timestamp())
        .order_by(Hold.expires_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if hold_id is None:
        return None
    # Re-check on the locked row, as BUILD_PLAN asks (it must still be ACTIVE).
    changed = await session.execute(
        update(Hold).where(Hold.id == hold_id, Hold.status == "ACTIVE").values(status="EXPIRED")
    )
    if changed.rowcount == 0:
        return 0, 0
    # Owner-conditional: frees only seats this hold STILL holds. If another user took
    # them over after the deadline, they stay theirs.
    return 1, await release_held_seats(session, hold_id)


async def expire_stale_holds(session: AsyncSession, max_holds: int = 1000) -> ExpiryResult:
    """Expire up to `max_holds` holds, ONE TRANSACTION PER HOLD.

    Why not one big transaction? Locks would then be taken hold by hold (A's seats, then
    B's seats), which is not seat_id order across holds, and could deadlock against a
    concurrent claim locking the same seats in seat_id order. One hold per transaction
    locks exactly like every other path (the hold row, then its seats in seat_id order),
    and each transaction holds its locks only briefly.
    """
    result = ExpiryResult()
    for _ in range(max_holds):
        done = await run_tx(session, lambda: _expire_one(session))
        if done is None:
            break
        result.holds += done[0]
        result.seats += done[1]
    return result
