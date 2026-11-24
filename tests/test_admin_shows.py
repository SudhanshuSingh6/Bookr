"""Sub-phase 1.5: scheduling shows (FR5): local time → UTC, DST, overlap, seat inventory, guards."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.show import Show, ShowSeat
from tests.conftest import auth_headers
from tests.factories import at, call, future_day, make_movie, make_screen, make_show, show_body

BUFFER_MIN = 15  # SHOW_CLEANING_BUFFER_MINUTES default


@pytest.fixture
async def setup(client: AsyncClient, admin: dict) -> dict:
    """One Kolkata screen with 10 seats (5 REGULAR, 5 PREMIUM) and a 120-minute movie."""
    screen = await make_screen(client, admin)
    movie = await make_movie(client, admin, duration_min=120)
    return {**screen, "movie_id": movie["id"]}


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --- Time conversion -------------------------------------------------------------------


async def test_local_time_is_stored_as_utc(client: AsyncClient, admin: dict, setup: dict):
    day = future_day()
    show = await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))

    # Asia/Kolkata is UTC+05:30, so 19:00 local = 13:30 UTC.
    assert utc(show["start_time"]) == datetime.combine(day, datetime.min.time(), UTC) + timedelta(
        hours=13, minutes=30
    )
    assert show["start_local"] == at(day, 19).isoformat()
    assert show["timezone"] == "Asia/Kolkata"
    # end = start + 120 min movie + 15 min cleaning buffer
    assert utc(show["end_time"]) - utc(show["start_time"]) == timedelta(minutes=120 + BUFFER_MIN)
    assert show["prices"] == {"REGULAR": "200.00", "PREMIUM": "350.00"}


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    first_sunday = first + timedelta(days=(6 - first.weekday()) % 7)
    return first_sunday + timedelta(weeks=n - 1)


@pytest.mark.parametrize(
    ("when", "code"),
    [
        # US clocks jump 02:00 → 03:00 on the 2nd Sunday of March: 02:30 never happens.
        (lambda y: at(_nth_sunday(y, 3, 2), 2, 30), "NONEXISTENT_LOCAL_TIME"),
        # US clocks go back 02:00 → 01:00 on the 1st Sunday of November: 01:30 happens twice.
        (lambda y: at(_nth_sunday(y, 11, 1), 1, 30), "AMBIGUOUS_LOCAL_TIME"),
    ],
    ids=["spring-forward-gap", "fall-back-overlap"],
)
async def test_dst_invalid_local_times_are_rejected(
    client: AsyncClient, admin: dict, when, code: str
):
    screen = await make_screen(client, admin, timezone="America/New_York")
    movie = await make_movie(client, admin)
    next_year = date.today().year + 1  # always in the future
    err = await make_show(
        client, admin, movie["id"], screen["screen_id"], when(next_year), status=422
    )
    assert err["error"]["code"] == code


async def test_valid_time_on_a_dst_day_is_accepted(client: AsyncClient, admin: dict):
    screen = await make_screen(client, admin, timezone="America/New_York")
    movie = await make_movie(client, admin)
    day = _nth_sunday(date.today().year + 1, 3, 2)
    show = await make_show(client, admin, movie["id"], screen["screen_id"], at(day, 19))
    # After the switch New York is on EDT (UTC-4): 19:00 local = 23:00 UTC.
    assert utc(show["start_time"]).hour == 23


async def test_time_with_offset_is_rejected(client: AsyncClient, admin: dict, setup: dict):
    body = show_body(setup["movie_id"], setup["screen_id"], at(future_day(), 19))
    body["start_local"] += "+05:30"
    err = await call(client, admin, "POST", "/admin/shows", body, 422)
    assert err["error"]["code"] == "VALIDATION_ERROR"


async def test_start_in_the_past_is_rejected(client: AsyncClient, admin: dict, setup: dict):
    yesterday = date.today() - timedelta(days=1)
    err = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(yesterday, 19), status=422
    )
    assert err["error"]["code"] == "START_IN_PAST"


# --- Overlap ---------------------------------------------------------------------------


async def test_overlapping_show_on_same_screen_is_409(
    client: AsyncClient, admin: dict, setup: dict
):
    day = future_day()
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))
    # First show runs 19:00–21:15; 21:00 overlaps it.
    err = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(day, 21), status=409
    )
    assert err["error"]["code"] == "SHOW_OVERLAP"


async def test_back_to_back_and_other_screen_are_allowed(
    client: AsyncClient, admin: dict, setup: dict
):
    day = future_day()
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))
    # Starts exactly when the first ends (21:15): ranges are half-open, so no overlap.
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 21, 15))
    # Same time on a different screen is fine.
    other = await make_screen(client, admin)
    await make_show(client, admin, setup["movie_id"], other["screen_id"], at(day, 19))


async def test_concurrent_overlapping_creates_exactly_one_wins(
    client: AsyncClient, admin: dict, setup: dict
):
    # Both requests can pass the app's pre-check at the same time; the database's
    # exclusion constraint must still let only one in.
    body = show_body(setup["movie_id"], setup["screen_id"], at(future_day(), 19))
    for _ in range(5):  # repeat to give the race a real chance to happen
        responses = await asyncio.gather(
            *(client.post("/admin/shows", json=body, headers=admin) for _ in range(2))
        )
        assert sorted(r.status_code for r in responses) == [201, 409]
        loser = next(r for r in responses if r.status_code == 409)
        assert loser.json()["error"]["code"] == "SHOW_OVERLAP"
        winner = next(r for r in responses if r.status_code == 201)
        await call(client, admin, "DELETE", f"/admin/shows/{winner.json()['id']}", status=204)


async def test_constraint_violation_is_reported_as_show_overlap(
    client: AsyncClient, admin: dict, setup: dict, monkeypatch: pytest.MonkeyPatch
):
    # Simulate losing the race: the pre-check passes, so only the database can say no.
    # The API must still answer 409 SHOW_OVERLAP, not 500.
    from app.services import shows

    async def no_precheck(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(shows, "_check_overlap", no_precheck)
    day = future_day()
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))
    err = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(day, 20), status=409
    )
    assert err["error"]["code"] == "SHOW_OVERLAP"


async def test_database_rejects_overlap_without_the_app_check(
    client: AsyncClient, admin: dict, setup: dict, db_session: AsyncSession
):
    # Bypass the service entirely: the constraint alone must refuse the overlap.
    show = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19)
    )
    start = utc(show["start_time"]) + timedelta(minutes=30)
    db_session.add(
        Show(
            movie_id=setup["movie_id"],
            screen_id=setup["screen_id"],
            start_time=start,
            end_time=start + timedelta(hours=2),
            prices={"REGULAR": "1.00"},
        )
    )
    with pytest.raises(IntegrityError, match="ex_shows_no_overlap"):
        await db_session.commit()


# --- Seat inventory and prices -----------------------------------------------------------


async def test_one_available_show_seat_per_seat(
    client: AsyncClient, admin: dict, setup: dict, db_session: AsyncSession
):
    show = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19)
    )
    rows = (
        await db_session.execute(
            select(ShowSeat.status, func.count())
            .where(ShowSeat.show_id == show["id"])
            .group_by(ShowSeat.status)
        )
    ).all()
    assert rows == [("AVAILABLE", 10)]


@pytest.mark.parametrize(
    "prices",
    [
        {"REGULAR": "200.00"},  # PREMIUM missing
        {"REGULAR": "200.00", "PREMIUM": "350.00", "RECLINER": "500.00"},  # no recliners here
    ],
)
async def test_prices_must_match_the_screens_seat_types(
    client: AsyncClient, admin: dict, setup: dict, prices: dict
):
    err = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19), prices, 422
    )
    assert err["error"]["code"] == "PRICES_MISMATCH"


@pytest.mark.parametrize("price", ["-1.00", "10.999", "abc"])
async def test_invalid_price_is_422(client: AsyncClient, admin: dict, setup: dict, price: str):
    prices = {"REGULAR": price, "PREMIUM": "350.00"}
    await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19), prices, 422
    )


async def test_screen_without_seats_is_422(client: AsyncClient, admin: dict, setup: dict):
    venue_id = (await call(client, admin, "GET", f"/admin/screens/{setup['screen_id']}"))[
        "venue_id"
    ]
    empty = await call(
        client, admin, "POST", "/admin/screens", {"venue_id": venue_id, "name": "Empty"}, 201
    )
    err = await make_show(
        client, admin, setup["movie_id"], empty["id"], at(future_day(), 19), status=422
    )
    assert err["error"]["code"] == "SCREEN_HAS_NO_SEATS"


async def test_unknown_movie_or_screen_is_422(client: AsyncClient, admin: dict, setup: dict):
    when = at(future_day(), 19)
    for movie_id, screen_id in [(999_999, setup["screen_id"]), (setup["movie_id"], 999_999)]:
        err = await make_show(client, admin, movie_id, screen_id, when, status=422)
        assert err["error"]["code"] == "REFERENCE_NOT_FOUND"


# --- Update, delete and the history guards ------------------------------------------------


async def _book_one_seat(db_session: AsyncSession, show_id: int) -> None:
    """Stand-in for a Phase 2 booking: mark one seat BOOKED directly."""
    seat_id = await db_session.scalar(
        select(ShowSeat.seat_id).where(ShowSeat.show_id == show_id).limit(1)
    )
    await db_session.execute(
        update(ShowSeat)
        .where(ShowSeat.show_id == show_id, ShowSeat.seat_id == seat_id)
        .values(status="BOOKED")
    )
    await db_session.commit()


async def test_reschedule_without_bookings(client: AsyncClient, admin: dict, setup: dict):
    day = future_day()
    show = await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))
    body = show_body(setup["movie_id"], setup["screen_id"], at(day, 22))
    moved = await call(client, admin, "PUT", f"/admin/shows/{show['id']}", body)
    assert moved["start_local"] == at(day, 22).isoformat()


async def test_moving_to_another_screen_rebuilds_seats(
    client: AsyncClient, admin: dict, setup: dict, db_session: AsyncSession
):
    show = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19)
    )
    other = await make_screen(
        client, admin, rows=[{"row": "C", "count": 3, "seat_type": "REGULAR"}]
    )
    body = show_body(
        setup["movie_id"], other["screen_id"], at(future_day(), 19), {"REGULAR": "150.00"}
    )
    await call(client, admin, "PUT", f"/admin/shows/{show['id']}", body)
    count = await db_session.scalar(
        select(func.count()).select_from(ShowSeat).where(ShowSeat.show_id == show["id"])
    )
    assert count == 3


async def test_show_with_bookings_only_prices_can_change(
    client: AsyncClient, admin: dict, setup: dict, db_session: AsyncSession
):
    day = future_day()
    show = await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(day, 19))
    await _book_one_seat(db_session, show["id"])
    url = f"/admin/shows/{show['id']}"

    moved = show_body(setup["movie_id"], setup["screen_id"], at(day, 22))
    err = await call(client, admin, "PUT", url, moved, 409)
    assert err["error"]["code"] == "SHOW_HAS_BOOKINGS"

    repriced = show_body(
        setup["movie_id"],
        setup["screen_id"],
        at(day, 19),
        {"REGULAR": "220.00", "PREMIUM": "380.00"},
    )
    assert (await call(client, admin, "PUT", url, repriced))["prices"]["REGULAR"] == "220.00"

    err = await call(client, admin, "DELETE", url, status=409)
    assert err["error"]["code"] == "SHOW_HAS_BOOKINGS"


async def test_delete_show_without_bookings_removes_its_seats(
    client: AsyncClient, admin: dict, setup: dict, db_session: AsyncSession
):
    show = await make_show(
        client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19)
    )
    await call(client, admin, "DELETE", f"/admin/shows/{show['id']}", status=204)
    await call(client, admin, "GET", f"/admin/shows/{show['id']}", status=404)
    left = await db_session.scalar(
        select(func.count()).select_from(ShowSeat).where(ShowSeat.show_id == show["id"])
    )
    assert left == 0


async def test_seat_layout_of_screen_with_upcoming_show_is_locked(
    client: AsyncClient, admin: dict, setup: dict
):
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19))
    err = await call(
        client,
        admin,
        "POST",
        f"/admin/screens/{setup['screen_id']}/seats",
        {"rows": [{"row": "Z", "count": 2}]},
        409,
    )
    assert err["error"]["code"] == "SCREEN_IN_USE"


async def test_movie_with_shows_cannot_be_deleted(client: AsyncClient, admin: dict, setup: dict):
    await make_show(client, admin, setup["movie_id"], setup["screen_id"], at(future_day(), 19))
    err = await call(client, admin, "DELETE", f"/admin/movies/{setup['movie_id']}", status=409)
    assert err["error"]["code"] == "IN_USE"


async def test_show_routes_are_admin_only(client: AsyncClient, make_user, setup: dict):
    user = auth_headers(await make_user())
    body = show_body(setup["movie_id"], setup["screen_id"], at(future_day(), 19))
    assert (await client.post("/admin/shows", json=body, headers=user)).status_code == 403
    assert (await client.post("/admin/shows", json=body)).status_code == 401
