"""Seat holds (FR8): reserve 1-10 seats of a show for a few minutes, all or none.

The core technique (ADR 002): LOCK the seat rows, CHECK, then CLAIM with the
availability rule inside the UPDATE itself and compare the row count with what was
asked for. All deadlines use the database clock, clock_timestamp() (ADR 003).

Every function here runs inside run_tx (app/core/tx.py): one transaction, rolled back
completely on any error, so a failed hold leaves nothing behind.
"""

import uuid
from datetime import timedelta

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, integrity_error, not_found
from app.models.booking import Hold
from app.models.show import Show, ShowSeat
from app.schemas.hold import HoldOut
from app.services.seats import release_held_seats

HOLD_EXISTS = AppError(409, "HOLD_EXISTS", "You already have an active hold for this show")
SHOW_STARTED = AppError(409, "SHOW_STARTED", "This show has already started")


def invalid_seats(message: str, details: dict | None = None) -> AppError:
    return AppError(422, "INVALID_SEATS", message, details=details)


def _check_seat_list(seat_ids: list[int]) -> list[int]:
    limit = get_settings().max_seats_per_hold
    if not 1 <= len(seat_ids) <= limit:
        raise invalid_seats(f"Choose between 1 and {limit} seats")
    if len(set(seat_ids)) != len(seat_ids):
        raise invalid_seats("Each seat may be listed only once")
    return sorted(seat_ids)


async def _check_show_not_started(session: AsyncSession, show_id: int) -> None:
    upcoming = await session.scalar(
        select(Show.start_time > func.clock_timestamp()).where(Show.id == show_id)
    )
    if upcoming is None:
        raise not_found("Show")
    if not upcoming:
        raise SHOW_STARTED


async def _expire_own_stale_hold(session: AsyncSession, user_id: int, show_id: int) -> None:
    """If the caller's ACTIVE hold for this show is past its deadline, mark it EXPIRED and
    free its seats now. The one-active-hold index only sees `status`, not the clock, so
    without this an expired hold would block the user until the cleanup job ran."""
    row = (
        await session.execute(
            select(Hold.id, Hold.expires_at <= func.clock_timestamp())
            .where(Hold.user_id == user_id, Hold.show_id == show_id, Hold.status == "ACTIVE")
            .with_for_update()  # lock order: the holds row before any show_seats rows
        )
    ).first()
    if row is None:
        return
    hold_id, expired = row
    if expired:
        await session.execute(update(Hold).where(Hold.id == hold_id).values(status="EXPIRED"))
        await release_held_seats(session, hold_id)


async def create_hold(
    session: AsyncSession, user_id: int, show_id: int, seat_ids: list[int]
) -> HoldOut:
    seat_ids = _check_seat_list(seat_ids)
    await _check_show_not_started(session, show_id)
    await _expire_own_stale_hold(session, user_id, show_id)

    # Insert the hold. Its deadline comes from the database clock; show_seats.held_until
    # gets the same value below (the two are always set together).
    hold_id = uuid.uuid4()
    ttl = timedelta(seconds=get_settings().hold_ttl_seconds)
    try:
        expires_at = await session.scalar(
            insert(Hold)
            .values(
                id=hold_id,
                user_id=user_id,
                show_id=show_id,
                seat_ids=seat_ids,
                status="ACTIVE",
                expires_at=func.clock_timestamp() + ttl,
            )
            .returning(Hold.expires_at)
        )
    except IntegrityError as exc:  # uq_holds_one_active_per_user_show
        raise integrity_error(
            exc, overrides={"uq_holds_one_active_per_user_show": HOLD_EXISTS}
        ) from exc

    # 1. LOCK the requested rows, in seat_id order (every path locks in this order, so two
    #    transactions can't each hold a lock the other is waiting for: no deadlock).
    locked = (
        await session.scalars(
            select(ShowSeat.seat_id)
            .where(ShowSeat.show_id == show_id, ShowSeat.seat_id.in_(seat_ids))
            .order_by(ShowSeat.seat_id)
            .with_for_update()
        )
    ).all()
    if len(locked) != len(seat_ids):
        # Some ids aren't seats of this show (wrong screen or don't exist): a bad request,
        # reported as 422, never misreported as "unavailable".
        unknown = sorted(set(seat_ids) - set(locked))
        raise invalid_seats("Some seats are not part of this show", {"unknown_seat_ids": unknown})

    # 2. CLAIM. The availability rule is in the WHERE clause, evaluated on rows we hold
    #    locked, on the database clock. A seat counts as free if AVAILABLE, or HELD by a
    #    hold whose deadline has passed (<=: at the deadline instant the old owner can no
    #    longer confirm, since confirm needs expires_at > now, so the seat is free).
    claimed = await session.execute(
        update(ShowSeat)
        .where(
            ShowSeat.show_id == show_id,
            ShowSeat.seat_id.in_(seat_ids),
            (ShowSeat.status == "AVAILABLE")
            | ((ShowSeat.status == "HELD") & (ShowSeat.held_until <= func.clock_timestamp())),
        )
        .values(status="HELD", hold_id=hold_id, held_until=expires_at, booking_id=None)
        .execution_options(synchronize_session=False)
    )
    # 3. CHECK the row count: all or none. Raising makes run_tx roll back everything,
    #    including the hold row inserted above, so nothing stays held.
    if claimed.rowcount != len(seat_ids):
        got = set(
            await session.scalars(
                select(ShowSeat.seat_id).where(
                    ShowSeat.show_id == show_id, ShowSeat.hold_id == hold_id
                )
            )
        )
        raise AppError(
            409,
            "SEAT_UNAVAILABLE",
            "Some seats are already held or booked; nothing was held",
            details={"unavailable_seat_ids": sorted(set(seat_ids) - got)},
        )

    return HoldOut(hold_id=hold_id, show_id=show_id, seat_ids=seat_ids, expires_at=expires_at)


async def release_hold(session: AsyncSession, user_id: int, hold_id: uuid.UUID) -> None:
    row = (
        await session.execute(
            select(Hold.user_id, Hold.status).where(Hold.id == hold_id).with_for_update()
        )
    ).first()
    # Someone else's hold looks exactly like a missing one: don't reveal that it exists.
    if row is None or row.user_id != user_id:
        raise not_found("Hold")
    if row.status != "ACTIVE":
        raise AppError(409, "HOLD_NOT_ACTIVE", f"This hold is already {row.status.lower()}")
    await session.execute(update(Hold).where(Hold.id == hold_id).values(status="RELEASED"))
    # Frees only seats this hold still owns: if it expired and another user took the
    # seats, this frees nothing, which is correct.
    await release_held_seats(session, hold_id)
