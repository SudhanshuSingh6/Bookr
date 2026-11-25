"""The seat map of a show (FR7): read straight from show_seats, the source of truth."""

from decimal import Decimal

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import not_found
from app.models.catalog import Seat
from app.models.show import SEAT_STATUSES, Show, ShowSeat
from app.schemas.seat_map import SeatMapOut, SeatMapSeat

# A HELD seat whose hold has passed its deadline is free: show it as AVAILABLE right away,
# without waiting for the cleanup job to reset the row. The check runs in SQL on the
# database clock, the same clock every other hold deadline uses. clock_timestamp() is the
# actual current time; now() would be the time the transaction started.
EFFECTIVE_STATUS = case(
    (
        and_(ShowSeat.status == "HELD", ShowSeat.held_until <= func.clock_timestamp()),
        "AVAILABLE",
    ),
    else_=ShowSeat.status,
)


async def get_seat_map(session: AsyncSession, show_id: int) -> SeatMapOut:
    show = await session.get(Show, show_id)
    if show is None:
        raise not_found("Show")

    # One query for all seats (show_seats joined to seats for row/number/type).
    query = (
        select(Seat.id, Seat.row, Seat.number, Seat.seat_type, EFFECTIVE_STATUS)
        .join(ShowSeat, ShowSeat.seat_id == Seat.id)
        .where(ShowSeat.show_id == show_id)
        # Row "B" before "AA": shorter row names first, then alphabetical.
        .order_by(func.length(Seat.row), Seat.row, Seat.number)
    )
    seats = [
        SeatMapSeat(
            seat_id=seat_id,
            row=row,
            number=number,
            seat_type=seat_type,
            price=Decimal(show.prices[seat_type]),
            status=status,
        )
        for seat_id, row, number, seat_type, status in await session.execute(query)
    ]
    counts = {s: 0 for s in SEAT_STATUSES}
    for seat in seats:
        counts[seat.status] += 1
    return SeatMapOut(show_id=show_id, counts=counts, seats=seats)
