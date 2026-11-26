"""Freeing seats. Every path that frees seats goes through here (BUILD_PLAN "Releasing seats").

The rule: free only the seats the hold (or booking) STILL OWNS. Never free seats by
seat_id alone: once a hold expires, another user may have claimed its seats, and a
release by seat_id would hand that user's seats to the next person.
"""

import uuid

from sqlalchemy import ColumnElement, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.show import ShowSeat


async def _release(session: AsyncSession, *owned: ColumnElement[bool]) -> int:
    """Set the seats matching the ownership condition `owned` back to AVAILABLE."""
    # 1. Lock the rows first, in seat_id order. A bare UPDATE would lock rows in whatever
    #    order PostgreSQL reads them, and could deadlock against a hold claiming in order.
    await session.execute(
        select(ShowSeat.seat_id).where(*owned).order_by(ShowSeat.seat_id).with_for_update()
    )
    # 2. Free exactly those rows (same owner condition, so nobody else's seats).
    result = await session.execute(
        update(ShowSeat)
        .where(*owned)
        .values(status="AVAILABLE", hold_id=None, held_until=None, booking_id=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


async def release_held_seats(session: AsyncSession, hold_id: uuid.UUID) -> int:
    """Free this hold's seats. Returns how many were freed (0 is normal when the hold
    expired and its seats were taken over)."""
    return await _release(session, ShowSeat.hold_id == hold_id, ShowSeat.status == "HELD")


async def release_booked_seats(session: AsyncSession, booking_id: int) -> int:
    """Free this booking's seats (cancellation). Returns how many were freed."""
    return await _release(session, ShowSeat.booking_id == booking_id, ShowSeat.status == "BOOKED")
