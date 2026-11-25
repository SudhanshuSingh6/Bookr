"""Sub-phase 2.1: booking tables, their safety constraints, and the public seat map (FR7).

Holds and bookings are created directly in the database here; the endpoints that create
them arrive in 2.2+. That also lets the constraint tests prove the DATABASE refuses bad
states on its own, independent of any application code.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.booking import Booking, BookingSeat, Hold
from app.models.show import ShowSeat
from app.models.user import User
from tests.conftest import MakeUser
from tests.factories import at, call, future_day, make_movie, make_screen, make_show, show_body

SOON = timedelta(minutes=5)


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    """A future show on the default screen (row A: 5 REGULAR, row B: 5 PREMIUM)."""
    screen = await make_screen(client, admin)
    movie = await make_movie(client, admin)
    created = await make_show(client, admin, movie["id"], screen["screen_id"], at(future_day(), 19))
    seat_ids = (
        await db_session.scalars(
            select(ShowSeat.seat_id).where(ShowSeat.show_id == created["id"]).order_by("seat_id")
        )
    ).all()
    return {**created, "seat_ids": list(seat_ids), "movie": movie, "screen": screen}


@pytest.fixture
async def user(make_user: MakeUser) -> User:
    return await make_user()


async def add_hold(
    db: AsyncSession,
    user: User,
    show_id: int,
    seat_ids: list[int],
    *,
    expires_in: timedelta = SOON,
    status: str = "ACTIVE",
    mark_seats: bool = True,
) -> Hold:
    """Insert a hold and (optionally) mark its seats HELD, keeping held_until equal to
    the hold's expires_at, as the real hold code will."""
    hold = Hold(
        user_id=user.id,
        show_id=show_id,
        seat_ids=sorted(seat_ids),
        status=status,
        expires_at=datetime.now(UTC) + expires_in,
    )
    db.add(hold)
    await db.flush()
    if mark_seats:
        await db.execute(
            update(ShowSeat)
            .where(ShowSeat.show_id == show_id, ShowSeat.seat_id.in_(seat_ids))
            .values(status="HELD", hold_id=hold.id, held_until=hold.expires_at)
        )
    await db.commit()
    return hold


async def add_booking(
    db: AsyncSession, hold: Hold, *, status: str = "CONFIRMED", seats: bool = True
) -> Booking:
    booking = Booking(
        user_id=hold.user_id,
        show_id=hold.show_id,
        hold_id=hold.id,
        status=status,
        payment_status="PAID" if status == "CONFIRMED" else "UNPAID",
        total_amount=Decimal("200.00") * len(hold.seat_ids),
    )
    db.add(booking)
    await db.flush()
    if seats:
        for seat_id in hold.seat_ids:
            db.add(
                BookingSeat(
                    booking_id=booking.id,
                    show_id=hold.show_id,
                    seat_id=seat_id,
                    price=Decimal("200.00"),
                )
            )
        await db.execute(
            update(ShowSeat)
            .where(ShowSeat.hold_id == hold.id)
            .values(status="BOOKED", booking_id=booking.id)
        )
    await db.commit()
    return booking


async def seat_map(client: AsyncClient, show_id: int, status: int = 200) -> dict:
    resp = await client.get(f"/shows/{show_id}/seats")  # never any auth header: public
    assert resp.status_code == status, resp.text
    return resp.json()


def by_id(page: dict) -> dict[int, dict]:
    return {s["seat_id"]: s for s in page["seats"]}


async def expect_violation(db: AsyncSession, constraint: str) -> None:
    with pytest.raises(IntegrityError) as exc:
        await db.commit()
    await db.rollback()
    assert exc.value.orig.__cause__.constraint_name == constraint


# --- Seat map ------------------------------------------------------------------------------


async def test_new_show_has_every_seat_available(client: AsyncClient, show: dict):
    page = await seat_map(client, show["id"])
    assert page["show_id"] == show["id"]
    assert page["counts"] == {"AVAILABLE": 10, "HELD": 0, "BOOKED": 0}
    labels = [f"{s['row']}{s['number']}" for s in page["seats"]]
    assert labels == [f"A{n}" for n in range(1, 6)] + [f"B{n}" for n in range(1, 6)]
    prices = {(s["seat_type"], s["price"]) for s in page["seats"]}
    assert prices == {("REGULAR", "200.00"), ("PREMIUM", "350.00")}


async def test_seat_map_shows_held_expired_and_booked(
    client: AsyncClient, show: dict, db_session: AsyncSession, make_user: MakeUser
):
    a, b, c, d, *_ = show["seat_ids"]
    await add_hold(db_session, await make_user(), show["id"], [a])  # live hold
    # A hold past its deadline that nothing has cleaned up yet: still HELD in the row,
    # but the seat map must already show the seat as free.
    await add_hold(db_session, await make_user(), show["id"], [b], expires_in=-timedelta(seconds=1))
    booked = await add_hold(db_session, await make_user(), show["id"], [c, d])
    await add_booking(db_session, booked)

    page = await seat_map(client, show["id"])
    seats = by_id(page)
    assert seats[a]["status"] == "HELD"
    assert seats[b]["status"] == "AVAILABLE"
    assert seats[c]["status"] == seats[d]["status"] == "BOOKED"
    assert page["counts"] == {"AVAILABLE": 7, "HELD": 1, "BOOKED": 2}


async def test_seat_map_never_reveals_hold_or_booking_ids(
    client: AsyncClient, show: dict, db_session: AsyncSession, user: User
):
    hold = await add_hold(db_session, user, show["id"], show["seat_ids"][:1])
    resp = await client.get(f"/shows/{show['id']}/seats")
    assert str(hold.id) not in resp.text
    assert all(
        set(s) == {"seat_id", "row", "number", "seat_type", "price", "status"}
        for s in resp.json()["seats"]
    )


async def test_seat_map_unknown_show_is_404(client: AsyncClient):
    err = await seat_map(client, 999_999, status=404)
    assert err["error"]["code"] == "NOT_FOUND"


# --- Database constraints (no application code involved) -----------------------------------


async def test_one_active_hold_per_user_per_show(db_session: AsyncSession, show: dict, user: User):
    a, b, *_ = show["seat_ids"]
    await add_hold(db_session, user, show["id"], [a], mark_seats=False)
    db_session.add(
        Hold(user_id=user.id, show_id=show["id"], seat_ids=[b], expires_at=datetime.now(UTC) + SOON)
    )
    await expect_violation(db_session, "uq_holds_one_active_per_user_show")

    # History rows don't count: a RELEASED (or EXPIRED, CONFIRMED) hold doesn't block.
    await add_hold(db_session, user, show["id"], [b], status="RELEASED", mark_seats=False)


async def test_one_active_booking_seat_per_show_seat(
    db_session: AsyncSession, show: dict, make_user: MakeUser
):
    seat = show["seat_ids"][0]
    first = await add_booking(
        db_session, await add_hold(db_session, await make_user(), show["id"], [seat])
    )
    # Even if application code went wrong, a second ACTIVE sale of the seat is refused.
    other = await add_hold(db_session, await make_user(), show["id"], [seat], mark_seats=False)
    second = await add_booking(db_session, other, seats=False)
    first_id, second_id = first.id, second.id  # read before the rollback expires them
    db_session.add(
        BookingSeat(booking_id=second_id, show_id=show["id"], seat_id=seat, price=Decimal("200.00"))
    )
    await expect_violation(db_session, "uq_booking_seats_one_active_per_seat")

    # Once the first sale is RELEASED (cancelled), the seat can be sold again.
    await db_session.execute(
        update(BookingSeat).where(BookingSeat.booking_id == first_id).values(status="RELEASED")
    )
    db_session.add(
        BookingSeat(booking_id=second_id, show_id=show["id"], seat_id=seat, price=Decimal("200.00"))
    )
    await db_session.commit()


async def test_one_live_booking_per_hold(db_session: AsyncSession, show: dict, user: User):
    hold = await add_hold(db_session, user, show["id"], show["seat_ids"][:1], mark_seats=False)
    # A FAILED attempt (payment declined) doesn't block the retry on the same hold...
    await add_booking(db_session, hold, status="FAILED", seats=False)
    await add_booking(db_session, hold, status="CONFIRMED", seats=False)
    # ...but a second live booking of the same hold is refused.
    db_session.add(
        Booking(
            user_id=user.id,
            show_id=show["id"],
            hold_id=hold.id,
            status="CONFIRMED",
            payment_status="PAID",
            total_amount=Decimal("200.00"),
        )
    )
    await expect_violation(db_session, "uq_bookings_one_live_per_hold")


async def test_booking_seat_must_be_a_seat_of_the_show(
    db_session: AsyncSession, show: dict, user: User
):
    hold = await add_hold(db_session, user, show["id"], show["seat_ids"][:1], mark_seats=False)
    booking = await add_booking(db_session, hold, seats=False)
    db_session.add(
        BookingSeat(
            booking_id=booking.id, show_id=show["id"], seat_id=999_999, price=Decimal("200.00")
        )
    )
    await expect_violation(db_session, "fk_booking_seats_show_id_show_seats")


@pytest.mark.parametrize(
    ("model", "values", "constraint"),
    [
        (Hold, {"status": "PAUSED"}, "ck_holds_status_valid"),
        (Hold, {"seat_ids": list(range(1, 12))}, "ck_holds_seat_count_valid"),
        (Booking, {"total_amount": Decimal("-1.00")}, "ck_bookings_total_amount_non_negative"),
    ],
)
async def test_check_constraints(
    db_session: AsyncSession, show: dict, user: User, model, values: dict, constraint: str
):
    hold = await add_hold(db_session, user, show["id"], show["seat_ids"][:1], mark_seats=False)
    if model is Hold:
        db_session.add(
            Hold(
                **{
                    "user_id": user.id,
                    "show_id": show["id"],
                    "seat_ids": [1],
                    "status": "RELEASED",
                    "expires_at": datetime.now(UTC),
                    "id": uuid.uuid4(),
                    **values,
                }
            )
        )
    else:
        db_session.add(
            Booking(
                user_id=user.id,
                show_id=show["id"],
                hold_id=hold.id,
                status="FAILED",
                payment_status="UNPAID",
                **values,
            )
        )
    with pytest.raises(IntegrityError) as exc:
        await db_session.commit()
    await db_session.rollback()
    assert exc.value.orig.__cause__.constraint_name == constraint


# --- Admin guard now sees the bookings table ------------------------------------------------


async def test_show_with_a_booking_cant_be_moved(
    client: AsyncClient, admin: dict, show: dict, db_session: AsyncSession, user: User
):
    # A FAILED booking leaves every seat AVAILABLE, yet it is still booking history.
    hold = await add_hold(db_session, user, show["id"], show["seat_ids"][:1], mark_seats=False)
    await add_booking(db_session, hold, status="FAILED", seats=False)

    moved = show_body(show["movie"]["id"], show["screen"]["screen_id"], at(future_day(), 22))
    err = await call(client, admin, "PUT", f"/admin/shows/{show['id']}", moved, 409)
    assert err["error"]["code"] == "SHOW_HAS_BOOKINGS"
    err = await call(client, admin, "DELETE", f"/admin/shows/{show['id']}", None, 409)
    assert err["error"]["code"] == "SHOW_HAS_BOOKINGS"
