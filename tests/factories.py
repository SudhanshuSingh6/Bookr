"""Helpers that build catalog data through the real admin API (so tests exercise the
same code paths a user would). Names get a counter suffix so they never collide."""

import itertools
from datetime import date, datetime, time, timedelta

from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.booking import Hold
from app.models.show import ShowSeat

_n = itertools.count(1)


async def call(
    client: AsyncClient, headers: dict, method: str, path: str, body=None, status: int = 200
) -> dict:
    resp = await client.request(method, path, json=body, headers=headers)
    assert resp.status_code == status, f"{method} {path} → {resp.status_code}: {resp.text}"
    return resp.json() if resp.content else {}


async def make_screen(
    client: AsyncClient,
    admin: dict,
    *,
    timezone: str = "Asia/Kolkata",
    city_id: int | None = None,
    rows: list[dict] | None = None,
) -> dict:
    """City (unless given) → venue → screen → seats. Returns the ids."""
    n = next(_n)
    if city_id is None:
        city_id = (await call(client, admin, "POST", "/admin/cities", {"name": f"City {n}"}, 201))[
            "id"
        ]
    venue = await call(
        client,
        admin,
        "POST",
        "/admin/venues",
        {"city_id": city_id, "name": f"Venue {n}", "address": "Main St", "timezone": timezone},
        201,
    )
    screen = await call(
        client, admin, "POST", "/admin/screens", {"venue_id": venue["id"], "name": f"Audi {n}"}, 201
    )
    layout = rows or [
        {"row": "A", "count": 5, "seat_type": "REGULAR"},
        {"row": "B", "count": 5, "seat_type": "PREMIUM"},
    ]
    await call(client, admin, "POST", f"/admin/screens/{screen['id']}/seats", {"rows": layout})
    return {"city_id": city_id, "venue_id": venue["id"], "screen_id": screen["id"]}


async def make_movie(
    client: AsyncClient, admin: dict, title: str | None = None, duration_min: int = 120
) -> dict:
    body = {
        "title": title or f"Movie {next(_n)}",
        "duration_min": duration_min,
        "language": "English",
        "genre": "Drama",
    }
    return await call(client, admin, "POST", "/admin/movies", body, 201)


PRICES = {"REGULAR": "200.00", "PREMIUM": "350.00"}


def show_body(movie_id: int, screen_id: int, start_local: datetime, prices=None) -> dict:
    return {
        "movie_id": movie_id,
        "screen_id": screen_id,
        "start_local": start_local.isoformat(),
        "prices": prices or PRICES,
    }


async def make_show(
    client: AsyncClient,
    admin: dict,
    movie_id: int,
    screen_id: int,
    start_local: datetime,
    prices=None,
    status: int = 201,
) -> dict:
    body = show_body(movie_id, screen_id, start_local, prices)
    return await call(client, admin, "POST", "/admin/shows", body, status)


def future_day(days: int = 10) -> date:
    return date.today() + timedelta(days=days)


def at(day: date, hh: int, mm: int = 0) -> datetime:
    """A naive local wall-clock time on `day`."""
    return datetime.combine(day, time(hh, mm))


# --- Booking-engine helpers (Phase 2) -----------------------------------------------------


async def make_bookable_show(client: AsyncClient, admin: dict, db: AsyncSession, **screen_kw):
    """A future show on a fresh screen (default: row A 5 REGULAR, row B 5 PREMIUM).
    Returns the show plus its seat ids (sorted) and the movie/screen it was made from."""
    screen = await make_screen(client, admin, **screen_kw)
    movie = await make_movie(client, admin)
    show = await make_show(client, admin, movie["id"], screen["screen_id"], at(future_day(), 19))
    seat_ids = await db.scalars(
        select(ShowSeat.seat_id).where(ShowSeat.show_id == show["id"]).order_by(ShowSeat.seat_id)
    )
    return {**show, "seat_ids": list(seat_ids), "movie": movie, "screen": screen}


async def place_hold(
    client: AsyncClient, headers: dict, show_id: int, seat_ids: list[int], status: int = 201
) -> dict:
    body = {"seat_ids": seat_ids}
    return await call(client, headers, "POST", f"/shows/{show_id}/holds", body, status)


async def expire_hold(db: AsyncSession, hold_id) -> None:
    """Make a hold's deadline pass, without sleeping. Moves holds.expires_at AND
    show_seats.held_until together, as the real code always keeps them equal.
    (Nothing marks the hold EXPIRED: that's the cleanup job's work, so tests see the
    'expired but not yet cleaned up' state the app must handle on its own.)"""
    past = func.clock_timestamp() - timedelta(seconds=1)
    await db.execute(update(Hold).where(Hold.id == hold_id).values(expires_at=past))
    await db.execute(update(ShowSeat).where(ShowSeat.hold_id == hold_id).values(held_until=past))
    await db.commit()
