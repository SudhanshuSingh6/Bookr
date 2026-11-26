"""Sub-phase 2.5: booking history and cancellation (FR11, FR12)."""

import asyncio
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.booking import Booking, BookingSeat, Hold
from app.models.show import ShowSeat
from tests.conftest import MakeUser, auth_headers
from tests.factories import (
    at,
    book,
    call,
    cancel,
    future_day,
    make_bookable_show,
    place_hold,
    show_body,
    start_show_in,
)


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    return await make_bookable_show(client, admin, db_session)


@pytest.fixture
async def alice(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


@pytest.fixture
async def bob(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


def code(err: dict) -> str:
    return err["error"]["code"]


async def booked(client: AsyncClient, headers: dict, show_id: int, seats: list[int]) -> dict:
    hold = await place_hold(client, headers, show_id, seats)
    return (await book(client, headers, hold["hold_id"])).json()


# --- Cancellation --------------------------------------------------------------------------


async def test_cancel_frees_seats_and_keeps_history(
    client: AsyncClient,
    show: dict,
    alice: dict,
    bob: dict,
    session_factory: async_sessionmaker[AsyncSession],
):
    """Acceptance: cancellation frees seats for rebooking and keeps the original history."""
    a, b, c, *_ = show["seat_ids"]
    first = await booked(client, alice, show["id"], [a, b])
    bystander = await booked(client, bob, show["id"], [c])  # must be untouched by the cancel

    out = await cancel(client, alice, first["id"])
    assert (out["status"], out["payment_status"]) == ("CANCELLED", "REFUNDED")
    assert out["cancelled_at"] is not None
    assert {s["status"] for s in out["seats"]} == {"RELEASED"}

    # Read back in a brand-new session: committed, and nothing was deleted.
    async with session_factory() as fresh:
        stored = await fresh.get(Booking, first["id"])
        assert (stored.status, stored.payment_status) == ("CANCELLED", "REFUNDED")
        assert str(stored.total_amount) == first["total_amount"]  # refunded in full
        rows = await fresh.execute(
            select(BookingSeat.seat_id, BookingSeat.status, BookingSeat.price).where(
                BookingSeat.booking_id == first["id"]
            )
        )
        assert [(s, st, str(p)) for s, st, p in sorted(rows.all())] == [
            (a, "RELEASED", "200.00"),
            (b, "RELEASED", "200.00"),
        ]
        hold = await fresh.scalar(select(Hold.status).where(Hold.id == stored.hold_id))
        assert hold == "CONFIRMED"  # the hold is history too
        seats = await fresh.execute(
            select(ShowSeat.status, ShowSeat.hold_id, ShowSeat.booking_id).where(
                ShowSeat.show_id == show["id"], ShowSeat.seat_id.in_([a, b])
            )
        )
        assert set(seats.all()) == {("AVAILABLE", None, None)}
        still = await fresh.execute(
            select(ShowSeat.status, ShowSeat.booking_id).where(
                ShowSeat.show_id == show["id"], ShowSeat.seat_id == c
            )
        )
        assert still.one() == ("BOOKED", bystander["id"])  # only Alice's seats were freed

    # The freed seats can be sold again, to someone else.
    second = await booked(client, bob, show["id"], [a, b])
    assert second["status"] == "CONFIRMED"
    async with session_factory() as fresh:
        assert await fresh.scalar(select(func.count()).select_from(Booking)) == 3
        by_status = dict(
            (
                await fresh.execute(
                    select(BookingSeat.status, func.count()).group_by(BookingSeat.status)
                )
            ).all()
        )
        assert by_status == {"ACTIVE": 3, "RELEASED": 2}  # Bob's 2 new + bystander


async def test_cancel_someone_elses_booking_is_404(
    client: AsyncClient, show: dict, alice: dict, bob: dict
):
    mine = await booked(client, alice, show["id"], show["seat_ids"][:1])
    assert code(await cancel(client, bob, mine["id"], status=404)) == "NOT_FOUND"
    assert code(await cancel(client, alice, 999_999, status=404)) == "NOT_FOUND"
    detail = await call(client, alice, "GET", f"/bookings/{mine['id']}")
    assert detail["status"] == "CONFIRMED"  # bob's attempt changed nothing


async def test_already_cancelled(client: AsyncClient, show: dict, alice: dict):
    mine = await booked(client, alice, show["id"], show["seat_ids"][:1])
    await cancel(client, alice, mine["id"])
    assert code(await cancel(client, alice, mine["id"], status=409)) == "ALREADY_CANCELLED"


async def test_failed_booking_is_not_cancellable(client: AsyncClient, show: dict, alice: dict):
    hold = await place_hold(client, alice, show["id"], show["seat_ids"][:1])
    failed = (await book(client, alice, hold["hold_id"], token="tok_fail", status=402)).json()
    booking_id = failed["error"]["details"]["booking_id"]
    assert code(await cancel(client, alice, booking_id, status=409)) == "NOT_CANCELLABLE"


@pytest.mark.parametrize(
    ("starts_in", "status"),
    [
        (timedelta(hours=1, minutes=59), 409),  # inside the last 2 hours: closed
        (timedelta(hours=2, minutes=1), 200),  # just outside: still allowed
    ],
)
async def test_cancel_window(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    starts_in: timedelta,
    status: int,
):
    mine = await booked(client, alice, show["id"], show["seat_ids"][:1])
    await start_show_in(db_session, show["id"], starts_in)
    resp = await cancel(client, alice, mine["id"], status=status)
    if status == 409:
        assert code(resp) == "CANCEL_WINDOW_CLOSED"
        seat = await db_session.scalar(
            select(ShowSeat.status).where(
                ShowSeat.show_id == show["id"], ShowSeat.seat_id == show["seat_ids"][0]
            )
        )
        assert seat == "BOOKED"  # nothing changed


async def test_two_cancels_at_once(client: AsyncClient, show: dict, alice: dict):
    """The booking row lock serialises them: exactly one wins, the other is told why."""
    for seat in show["seat_ids"][:5]:  # five rounds, a fresh booking each time
        mine = await booked(client, alice, show["id"], [seat])
        url = f"/bookings/{mine['id']}/cancel"
        responses = await asyncio.gather(*(client.post(url, headers=alice) for _ in range(2)))
        assert sorted(r.status_code for r in responses) == [200, 409]
        loser = next(r for r in responses if r.status_code == 409)
        assert code(loser.json()) == "ALREADY_CANCELLED"


async def test_cancelled_booking_still_blocks_moving_the_show(
    client: AsyncClient, admin: dict, show: dict, alice: dict
):
    """History counts: a show whose only booking was cancelled still can't be moved."""
    mine = await booked(client, alice, show["id"], show["seat_ids"][:1])
    await cancel(client, alice, mine["id"])
    moved = show_body(show["movie"]["id"], show["screen"]["screen_id"], at(future_day(), 22))
    err = await call(client, admin, "PUT", f"/admin/shows/{show['id']}", moved, 409)
    assert code(err) == "SHOW_HAS_BOOKINGS"


# --- History -------------------------------------------------------------------------------


async def test_history_is_own_newest_first_and_paged(
    client: AsyncClient, admin: dict, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    a, b, c, *_ = show["seat_ids"]
    hold = await place_hold(client, alice, show["id"], [a, b])
    await book(client, alice, hold["hold_id"], token="tok_fail", status=402)  # 1: FAILED
    ok = (await book(client, alice, hold["hold_id"])).json()  # 2: CONFIRMED, same hold
    other = await make_bookable_show(client, admin, db_session)
    later = await booked(client, alice, other["id"], other["seat_ids"][:1])  # 3
    theirs = await booked(client, bob, show["id"], [c])

    page1 = await call(client, alice, "GET", "/bookings?size=2")
    assert (page1["total"], page1["page"], page1["size"]) == (3, 1, 2)
    assert [i["id"] for i in page1["items"]] == [later["id"], ok["id"]]
    assert [s["seat_id"] for s in page1["items"][1]["seats"]] == [a, b]
    page2 = await call(client, alice, "GET", "/bookings?size=2&page=2")
    assert [i["status"] for i in page2["items"]] == ["FAILED"]
    assert page2["items"][0]["seats"] == []  # a failed attempt sold nothing

    everything = await call(client, alice, "GET", "/bookings")
    assert theirs["id"] not in {i["id"] for i in everything["items"]}
    assert (await call(client, bob, "GET", "/bookings"))["total"] == 1


async def test_booking_detail_is_owner_only(
    client: AsyncClient, show: dict, alice: dict, bob: dict
):
    mine = await booked(client, alice, show["id"], show["seat_ids"][:1])
    assert (await call(client, alice, "GET", f"/bookings/{mine['id']}")) == mine
    err = await call(client, bob, "GET", f"/bookings/{mine['id']}", status=404)
    assert code(err) == "NOT_FOUND"
    assert code(await call(client, alice, "GET", "/bookings/999999", status=404)) == "NOT_FOUND"
    resp = await client.get("/bookings")
    assert resp.status_code == 401
