"""Sub-phase 2.3: confirming a hold into a paid booking (FR9, FR10)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.booking import Booking, BookingSeat, Hold
from app.models.show import Show, ShowSeat
from tests.conftest import MakeUser, auth_headers
from tests.factories import book, call, expire_hold, make_bookable_show, place_hold


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    return await make_bookable_show(client, admin, db_session)


@pytest.fixture
async def alice(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


@pytest.fixture
async def bob(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


def code(resp) -> str:
    return resp.json()["error"]["code"]


async def count(db: AsyncSession, model, *where) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*where))


async def seats_of(db: AsyncSession, show_id: int) -> dict[int, tuple]:
    db.expire_all()
    rows = await db.execute(
        select(ShowSeat.seat_id, ShowSeat.status, ShowSeat.hold_id, ShowSeat.booking_id).where(
            ShowSeat.show_id == show_id
        )
    )
    return {r.seat_id: (r.status, r.hold_id, r.booking_id) for r in rows}


# --- The happy path, durably recorded -------------------------------------------------------


async def test_confirmation_is_recorded_durably(
    client: AsyncClient,
    show: dict,
    alice: dict,
    session_factory: async_sessionmaker[AsyncSession],
):
    """Acceptance: confirmation durably records the booking and seat assignment."""
    regular, premium = show["seat_ids"][0], show["seat_ids"][5]  # row A REGULAR, row B PREMIUM
    hold = await place_hold(client, alice, show["id"], [regular, premium])
    booking = (await book(client, alice, hold["hold_id"])).json()

    assert (booking["status"], booking["payment_status"]) == ("CONFIRMED", "PAID")
    assert booking["total_amount"] == "550.00"  # 200.00 + 350.00, priced by the server
    assert {(s["seat_id"], s["price"]) for s in booking["seats"]} == {
        (regular, "200.00"),
        (premium, "350.00"),
    }

    # Read everything back through a brand-new session: it is committed, not cached.
    async with session_factory() as fresh:
        stored = await fresh.get(Booking, booking["id"])
        assert stored.total_amount == Decimal("550.00") and stored.status == "CONFIRMED"
        assert await fresh.scalar(select(Hold.status).where(Hold.id == stored.hold_id)) == (
            "CONFIRMED"
        )
        rows = await fresh.execute(
            select(BookingSeat.seat_id, BookingSeat.status).where(
                BookingSeat.booking_id == booking["id"]
            )
        )
        assert sorted(rows.all()) == [(regular, "ACTIVE"), (premium, "ACTIVE")]
        seats = await seats_of(fresh, show["id"])
        assert seats[regular][0] == seats[premium][0] == "BOOKED"
        assert seats[regular][2] == seats[premium][2] == booking["id"]

    page = (await client.get(f"/shows/{show['id']}/seats")).json()
    assert page["counts"]["BOOKED"] == 2


async def test_total_is_exact_decimal(
    client: AsyncClient, admin: dict, alice: dict, db_session: AsyncSession
):
    rows = [{"row": "A", "count": 3, "seat_type": "REGULAR"}]
    show = await make_bookable_show(client, admin, db_session, {"REGULAR": "199.99"}, rows=rows)
    hold = await place_hold(client, alice, show["id"], show["seat_ids"])
    booking = (await book(client, alice, hold["hold_id"])).json()
    assert booking["total_amount"] == "599.97"  # summing floats would give 599.9699999999999


async def test_client_cannot_send_a_price(client: AsyncClient, show: dict, alice: dict):
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:1])
    resp = await client.post(
        "/bookings",
        json={"hold_id": hold["hold_id"], "total_amount": "1.00"},
        headers={**alice, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp.status_code == 422


# --- Who may confirm, and when ---------------------------------------------------------------


async def test_only_the_owner_can_confirm(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    """Acceptance (part): only the hold's owner can confirm it (release: see test_holds)."""
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:1])
    assert code(await book(client, bob, hold["hold_id"], status=404)) == "NOT_FOUND"
    assert code(await book(client, alice, str(uuid.uuid4()), status=404)) == "NOT_FOUND"
    assert await count(db_session, Booking) == 0
    await book(client, alice, hold["hold_id"])


async def test_one_active_hold_per_seat(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    """Acceptance (part): only one active hold exists for a show seat at a time."""
    seat = show["seat_ids"][0]
    await place_hold(client, alice, show["id"], [seat])
    await place_hold(client, bob, show["id"], [seat], status=409)
    holding = await db_session.scalar(
        select(func.count()).select_from(Hold).where(Hold.status == "ACTIVE")
    )
    assert holding == 1


async def test_expired_hold_cannot_be_confirmed(
    client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession
):
    """Acceptance: an expired hold can't be confirmed."""
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:2])
    await expire_hold(db_session, hold["hold_id"])
    assert code(await book(client, alice, hold["hold_id"], status=410)) == "HOLD_EXPIRED"
    assert await count(db_session, Booking) == 0
    assert {s for s, *_ in (await seats_of(db_session, show["id"])).values()} <= {
        "HELD",
        "AVAILABLE",
    }


async def test_expired_hold_takeover(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    """Acceptance: A's hold expires, B claims the same seats, then A confirms → 410;
    B's seats are untouched and B can still confirm. A's later release frees nothing."""
    a, b, *_ = show["seat_ids"]
    old = await place_hold(client, alice, show["id"], [a, b])
    await expire_hold(db_session, old["hold_id"])
    new = await place_hold(client, bob, show["id"], [a, b])

    assert code(await book(client, alice, old["hold_id"], status=410)) == "HOLD_EXPIRED"
    await call(client, alice, "DELETE", f"/holds/{old['hold_id']}", status=204)
    seats = await seats_of(db_session, show["id"])
    assert seats[a][:2] == seats[b][:2] == ("HELD", uuid.UUID(new["hold_id"]))

    booking = (await book(client, bob, new["hold_id"])).json()
    assert booking["status"] == "CONFIRMED"
    assert await count(db_session, Booking) == 1


async def test_partly_taken_over_hold_is_expired(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    """Even if only ONE of A's seats was taken over, A's confirm fails as a whole."""
    a, b, *_ = show["seat_ids"]
    old = await place_hold(client, alice, show["id"], [a, b])
    await expire_hold(db_session, old["hold_id"])
    await place_hold(client, bob, show["id"], [b])
    # Make A's hold look valid again: only the seat-ownership check can catch this now.
    await db_session.execute(
        update(Hold)
        .where(Hold.id == uuid.UUID(old["hold_id"]))
        .values(expires_at=datetime.now(UTC) + timedelta(minutes=5))
    )
    await db_session.commit()
    assert code(await book(client, alice, old["hold_id"], status=410)) == "HOLD_EXPIRED"
    assert (await seats_of(db_session, show["id"]))[a][0] == "HELD"  # not booked


async def test_hold_cannot_be_booked_twice(client: AsyncClient, show: dict, alice: dict):
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:1])
    await book(client, alice, hold["hold_id"])
    resp = await book(client, alice, hold["hold_id"], status=409)  # a new key: not a replay
    assert code(resp) == "HOLD_ALREADY_BOOKED"


async def test_show_started(client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession):
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:1])
    past = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.execute(
        update(Show)
        .where(Show.id == show["id"])
        .values(start_time=past, end_time=past + timedelta(hours=2))
    )
    await db_session.commit()
    assert code(await book(client, alice, hold["hold_id"], status=409)) == "SHOW_STARTED"


# --- Payment -------------------------------------------------------------------------------


async def test_declined_payment(
    client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession
):
    a, b, *_ = show["seat_ids"]
    hold = await place_hold(client, alice, show["id"], [a, b])
    resp = await book(client, alice, hold["hold_id"], token="tok_fail", status=402)
    assert code(resp) == "PAYMENT_FAILED"

    failed = await db_session.get(Booking, resp.json()["error"]["details"]["booking_id"])
    assert (failed.status, failed.payment_status) == ("FAILED", "UNPAID")
    assert failed.total_amount == Decimal("400.00")
    assert await count(db_session, BookingSeat) == 0  # nothing was sold
    # The hold and its seats are kept until the deadline, so the user can retry.
    assert await db_session.scalar(select(Hold.status).where(Hold.id == failed.hold_id)) == (
        "ACTIVE"
    )
    seats = await seats_of(db_session, show["id"])
    assert seats[a][0] == seats[b][0] == "HELD"
