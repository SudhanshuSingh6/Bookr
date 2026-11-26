"""Bookings: turning a hold into a paid booking (FR9, FR10), history and cancellation
(FR11, FR12).

`confirm` is ONE transaction (run by run_tx): lock the hold, lock its seats, price them,
take the (mock) payment, mark the seats BOOKED and record the booking. Any failure rolls
all of it back, so there is never a payment without a booking or a booking without
seats. Lock order is the global one: the holds row first, then show_seats in seat_id
order (ADR 002). Every deadline check uses the database clock (ADR 003).
"""

import asyncio
import logging
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import SHOW_STARTED, AppError, error_body, not_found
from app.core.tx import TRY_AGAIN, run_tx
from app.models.booking import Booking, BookingSeat, Hold
from app.models.catalog import Seat
from app.models.show import Show, ShowSeat
from app.schemas.booking import BookingIn, BookingOut, BookingSeatOut
from app.schemas.common import Page
from app.services import idempotency as idem
from app.services import payments
from app.services.idempotency import Replay
from app.services.seats import release_booked_seats

CENT = Decimal("0.01")

HOLD_EXPIRED = AppError(410, "HOLD_EXPIRED", "This hold has expired; its seats may be gone")
HOLD_ALREADY_BOOKED = AppError(409, "HOLD_ALREADY_BOOKED", "This hold has already been booked")


class PaymentDeclined(Exception):
    """Raised inside the confirm transaction so run_tx rolls it back; the caller then
    records the FAILED attempt in a separate transaction."""

    def __init__(self, hold_id: uuid.UUID, show_id: int, amount: Decimal):
        super().__init__("payment declined")
        self.hold_id, self.show_id, self.amount = hold_id, show_id, amount


def payment_failed(booking_id: int) -> AppError:
    return AppError(
        402,
        "PAYMENT_FAILED",
        "The payment was declined; your seats stay held until the hold expires. "
        "To try again, send a new Idempotency-Key.",
        details={"booking_id": booking_id},
    )


def money(value: Decimal | str) -> Decimal:
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


async def bookings_out(session: AsyncSession, booking_ids: list[int]) -> list[BookingOut]:
    """Build the responses for several bookings with TWO queries in total (the bookings,
    then all their seats), not one seats query per booking (no N+1 in the history list).
    Returned in the order of `booking_ids`."""
    if not booking_ids:
        return []
    bookings = {
        b.id: b
        for b in await session.scalars(
            select(Booking)
            .where(Booking.id.in_(booking_ids))
            .execution_options(populate_existing=True)
        )
    }
    rows = await session.execute(
        select(
            BookingSeat.booking_id,
            BookingSeat.seat_id,
            Seat.row,
            Seat.number,
            Seat.seat_type,
            BookingSeat.price,
            BookingSeat.status,
        )
        .join(Seat, Seat.id == BookingSeat.seat_id)
        .where(BookingSeat.booking_id.in_(booking_ids))
        .order_by(BookingSeat.seat_id)
    )
    seats: dict[int, list[BookingSeatOut]] = defaultdict(list)
    for booking_id, *seat in rows:
        seats[booking_id].append(BookingSeatOut(**dict(zip(SEAT_FIELDS, seat, strict=True))))
    return [
        BookingOut(
            id=b.id,
            show_id=b.show_id,
            hold_id=b.hold_id,
            status=b.status,
            payment_status=b.payment_status,
            total_amount=b.total_amount,
            discount=b.discount,
            created_at=b.created_at,
            cancelled_at=b.cancelled_at,
            seats=seats[b.id],
        )
        for b in (bookings[i] for i in booking_ids if i in bookings)
    ]


SEAT_FIELDS = ("seat_id", "row", "number", "seat_type", "price", "status")


async def booking_out(session: AsyncSession, booking_id: int) -> BookingOut:
    found = await bookings_out(session, [booking_id])
    if not found:
        raise not_found("Booking")
    return found[0]


async def confirm(
    session: AsyncSession,
    user_id: int,
    data: BookingIn,
    *,
    finalize: Callable[[BookingOut], Awaitable[None]] | None = None,
) -> BookingOut:
    """The confirm transaction. `finalize` runs last, inside the same transaction: the
    idempotency layer uses it to store the response, fenced by its lease (2.4)."""
    # 1. Lock the hold row (first in the global lock order) and judge its deadline on the
    #    database clock, now, after any wait for the lock.
    row = (
        await session.execute(
            select(Hold, Hold.expires_at > func.clock_timestamp())
            .where(Hold.id == data.hold_id)
            .with_for_update()
        )
    ).first()
    if row is None or row[0].user_id != user_id:
        raise not_found("Hold")  # someone else's hold looks exactly like a missing one
    hold, still_valid = row
    if hold.status == "CONFIRMED":
        raise HOLD_ALREADY_BOOKED
    if hold.status != "ACTIVE" or not still_valid:
        raise HOLD_EXPIRED

    # 2. The show must not have started.
    started = await session.scalar(
        select(Show.start_time <= func.clock_timestamp()).where(Show.id == hold.show_id)
    )
    if started:
        raise SHOW_STARTED

    # 3. Lock the seats this hold still owns, in seat_id order. If some are missing, the
    #    hold expired at some point and another user claimed them → 410, BEFORE any
    #    payment is taken. The locks are held to commit, so the set can't change after.
    owned = (ShowSeat.hold_id == hold.id, ShowSeat.status == "HELD")
    seats = (
        await session.execute(
            select(ShowSeat.seat_id, Seat.seat_type)
            .join(Seat, Seat.id == ShowSeat.seat_id)
            .where(*owned)
            .order_by(ShowSeat.seat_id)
            .with_for_update(of=ShowSeat)
        )
    ).all()
    if len(seats) != len(hold.seat_ids):
        raise HOLD_EXPIRED

    # 4. Price on the server, from the show's price list. Decimal throughout, never float.
    prices = (await session.get(Show, hold.show_id)).prices
    seat_prices = {seat_id: money(prices[seat_type]) for seat_id, seat_type in seats}
    total = money(sum(seat_prices.values(), Decimal("0")))

    # 5. Take the payment (mock, no side effect: see payments.py).
    if not await payments.charge(total, data.payment_token):
        raise PaymentDeclined(hold.id, hold.show_id, total)

    # 6. Record the booking and assign the seats, all in this transaction.
    booking_id = await session.scalar(
        insert(Booking)
        .values(
            user_id=user_id,
            show_id=hold.show_id,
            hold_id=hold.id,
            status="CONFIRMED",
            payment_status="PAID",
            total_amount=total,
        )
        .returning(Booking.id)
    )
    booked = await session.execute(
        update(ShowSeat)
        .where(*owned)
        .values(status="BOOKED", booking_id=booking_id, held_until=None)
        .execution_options(synchronize_session=False)
    )
    # The rule from BUILD_PLAN: rows updated must equal the hold's seat count. Step 3
    # already guarantees it; this check keeps the guarantee even if step 3 changes.
    if booked.rowcount != len(hold.seat_ids):
        raise HOLD_EXPIRED
    # The partial unique index on booking_seats is the final guard against a double sale.
    await session.execute(
        insert(BookingSeat),
        [
            {"booking_id": booking_id, "show_id": hold.show_id, "seat_id": s, "price": p}
            for s, p in seat_prices.items()
        ],
    )
    await session.execute(update(Hold).where(Hold.id == hold.id).values(status="CONFIRMED"))

    out = await booking_out(session, booking_id)
    if finalize is not None:
        await finalize(out)
    return out


async def record_failed_payment(session: AsyncSession, user_id: int, declined: PaymentDeclined):
    """A declined payment leaves a FAILED booking as history. The hold stays ACTIVE until
    its deadline; the one-live-booking index ignores FAILED rows, so a retry may follow."""
    return await session.scalar(
        insert(Booking)
        .values(
            user_id=user_id,
            show_id=declined.show_id,
            hold_id=declined.hold_id,
            status="FAILED",
            payment_status="UNPAID",
            total_amount=declined.amount,
        )
        .returning(Booking.id)
    )


# --- POST /bookings with an Idempotency-Key (2.4) -------------------------------------------

log = logging.getLogger(__name__)


async def book(
    session: AsyncSession, user_id: int, key: str, data: BookingIn
) -> BookingOut | Replay:
    """Confirm a hold exactly once per Idempotency-Key.

    1. Claim the key (own committed transaction). A DONE key → replay its response.
    2. Run the confirm transaction under a whole-request deadline; the response is
       stored on the key IN THE SAME COMMIT as the booking (fenced by our lease).
    3. Finish the key whatever happens:
       - payment declined → FAILED booking + stored 402, in one short transaction
       - other final 4xx (404, 409, 410) → stored, so a retry replays it at once
       - errors that may succeed on retry (503, timeout, unexpected) → key deleted
       - lease lost → the key belongs to another request now: leave it alone
    """
    claimed = await idem.claim(
        session, user_id, key, idem.request_hash("/bookings", data.model_dump(mode="json"))
    )
    if isinstance(claimed, Replay):
        return claimed
    lease = claimed

    async def store_success(out: BookingOut) -> None:
        await idem.finish_done(session, lease, 201, out.model_dump(mode="json"))

    try:
        async with asyncio.timeout(get_settings().booking_deadline_seconds):
            return await run_tx(
                session, lambda: confirm(session, user_id, data, finalize=store_success)
            )
    except PaymentDeclined as exc:
        declined = exc
    except AppError as err:
        if err is idem.LEASE_LOST:
            raise
        if err.status >= 500:  # TRY_AGAIN: may well work next time
            await _forget(session, lease)
            raise
        await _store_error(session, lease, err)  # final answer: replay it from now on
        raise
    except TimeoutError:
        await _forget(session, lease)
        raise TRY_AGAIN from None
    except Exception:
        await _forget(session, lease)
        raise

    # Payment declined: record the FAILED attempt and the 402 answer together.
    async def record_failure() -> AppError:
        booking_id = await record_failed_payment(session, user_id, declined)
        err = payment_failed(booking_id)
        await idem.finish_done(session, lease, err.status, _body(err))
        return err

    try:
        err = await run_tx(session, record_failure)
    except AppError as failure:
        if failure is not idem.LEASE_LOST:
            await _forget(session, lease)
        raise
    raise err


def _body(err: AppError) -> dict:
    return error_body(err.code, err.message, err.details)


async def _store_error(session: AsyncSession, lease: idem.Lease, err: AppError) -> None:
    try:
        await run_tx(session, lambda: idem.finish_done(session, lease, err.status, _body(err)))
    except AppError as failure:
        if failure is not idem.LEASE_LOST:
            await _forget(session, lease)


async def _forget(session: AsyncSession, lease: idem.Lease) -> None:
    """Best effort. If even this fails (e.g. the database is down: the client gets 503
    DB_UNAVAILABLE), the key stays IN_PROGRESS exactly as after a server crash, and a
    retry with the same key takes it over after the takeover window, which is safe."""
    try:
        await session.rollback()
        await idem.forget(session, lease)
    except Exception:
        log.warning("could not delete idempotency key %s", lease.key, exc_info=True)


# --- History and cancellation (2.5, FR11, FR12) ---------------------------------------------

ALREADY_CANCELLED = AppError(409, "ALREADY_CANCELLED", "This booking is already cancelled")
NOT_CANCELLABLE = AppError(
    409, "NOT_CANCELLABLE", "Only a confirmed booking can be cancelled (this one was never paid)"
)
CANCEL_WINDOW_CLOSED = AppError(
    409, "CANCEL_WINDOW_CLOSED", "Bookings can only be cancelled up to 2 hours before the show"
)


async def list_bookings(
    session: AsyncSession, user_id: int, page: int, size: int
) -> Page[BookingOut]:
    """The caller's own bookings, newest first, every attempt included (FAILED too)."""
    mine = Booking.user_id == user_id  # ownership in the query itself: no IDOR possible
    total = await session.scalar(select(func.count()).select_from(Booking).where(mine))
    ids = list(
        await session.scalars(
            select(Booking.id)
            .where(mine)
            .order_by(Booking.id.desc())  # ids grow with time, and are unique (stable pages)
            .limit(size)
            .offset((page - 1) * size)
        )
    )
    return Page[BookingOut](
        items=await bookings_out(session, ids), page=page, size=size, total=total
    )


async def get_booking(session: AsyncSession, user_id: int, booking_id: int) -> BookingOut:
    owner = await session.scalar(select(Booking.user_id).where(Booking.id == booking_id))
    if owner != user_id:
        raise not_found("Booking")  # someone else's booking looks exactly like a missing one
    return await booking_out(session, booking_id)


async def cancel(session: AsyncSession, user_id: int, booking_id: int) -> BookingOut:
    """The cancel transaction (run by run_tx). Nothing is deleted (ADR 005): the booking,
    its booking_seats and its hold all stay as history, with new statuses."""
    # 1. Lock the booking row, so two cancels of one booking run one after the other (the
    #    second then sees CANCELLED). The window is judged on the database clock, now,
    #    after any wait for the lock: open while now <= start - cutoff.
    cutoff = timedelta(minutes=get_settings().cancel_cutoff_minutes)
    row = (
        await session.execute(
            select(Booking, func.clock_timestamp() <= Show.start_time - cutoff)
            .join(Show, Show.id == Booking.show_id)
            .where(Booking.id == booking_id)
            .with_for_update(of=Booking)
        )
    ).first()
    if row is None or row[0].user_id != user_id:
        raise not_found("Booking")
    booking, window_open = row
    # 2. Status before window: cancelling twice gives the same answer at any time.
    if booking.status == "CANCELLED":
        raise ALREADY_CANCELLED
    if booking.status != "CONFIRMED":
        raise NOT_CANCELLABLE
    if not window_open:
        raise CANCEL_WINDOW_CLOSED

    # 3. Free the seats this booking owns (ordered lock, then owner-conditional update).
    await release_booked_seats(session, booking.id)
    # 4. The sale rows stay, marked RELEASED: the partial unique index only covers ACTIVE
    #    rows, so the seat can be sold again while this history remains.
    await session.execute(
        update(BookingSeat)
        .where(BookingSeat.booking_id == booking.id, BookingSeat.status == "ACTIVE")
        .values(status="RELEASED")
    )
    # 5. Refund the amount actually paid (after discount), then close the booking.
    await payments.refund(booking.total_amount)
    await session.execute(
        update(Booking)
        .where(Booking.id == booking.id)
        .values(status="CANCELLED", payment_status="REFUNDED", cancelled_at=func.clock_timestamp())
    )
    return await booking_out(session, booking.id)
