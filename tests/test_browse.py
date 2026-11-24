"""Sub-phase 1.6: public browsing of movies and upcoming shows (FR6)."""

from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.models.show import Show
from tests.factories import at, future_day, make_movie, make_screen, make_show


async def get(client: AsyncClient, path: str, status: int = 200, **params) -> dict:
    # No auth headers anywhere in this file: browsing is public.
    resp = await client.get(path, params={k: v for k, v in params.items() if v is not None})
    assert resp.status_code == status, resp.text
    return resp.json()


def ids(page: dict) -> list[int]:
    return [item["id"] for item in page["items"]]


@pytest.fixture
async def world(client: AsyncClient, admin: dict) -> dict:
    """Two cities, two movies, five upcoming shows:
    Kolkata screen: Interstellar on day D at 10:00 and 19:00, Dune on D+1 at 19:00
    Los Angeles screen: Interstellar on D at 19:00, Dune on D at 22:00
    """
    blr = await make_screen(client, admin, timezone="Asia/Kolkata")
    la = await make_screen(client, admin, timezone="America/Los_Angeles")
    inter = await make_movie(client, admin, title="Interstellar")
    dune = await make_movie(client, admin, title="Dune: Part Two")
    d = future_day(10)

    s = {
        "blr_d_10": await make_show(client, admin, inter["id"], blr["screen_id"], at(d, 10)),
        "blr_d_19": await make_show(client, admin, inter["id"], blr["screen_id"], at(d, 19)),
        "blr_d1_19": await make_show(
            client, admin, dune["id"], blr["screen_id"], at(d + timedelta(days=1), 19)
        ),
        "la_d_19": await make_show(client, admin, inter["id"], la["screen_id"], at(d, 19)),
        "la_d_22": await make_show(client, admin, dune["id"], la["screen_id"], at(d, 22)),
    }
    return {
        "blr_city": blr["city_id"],
        "la_city": la["city_id"],
        "inter": inter["id"],
        "dune": dune["id"],
        "d": d,
        "shows": {k: v["id"] for k, v in s.items()},
    }


# --- Shows: filters ---------------------------------------------------------------------


async def test_all_upcoming_shows_soonest_first(client: AsyncClient, world: dict):
    page = await get(client, "/shows")
    assert page["total"] == 5
    starts = [item["start_time"] for item in page["items"]]
    assert starts == sorted(starts)


async def test_filter_by_city(client: AsyncClient, world: dict):
    s = world["shows"]
    page = await get(client, "/shows", city=world["la_city"])
    assert sorted(ids(page)) == sorted([s["la_d_19"], s["la_d_22"]])
    assert {item["city"]["id"] for item in page["items"]} == {world["la_city"]}


async def test_filter_by_movie(client: AsyncClient, world: dict):
    s = world["shows"]
    page = await get(client, "/shows", movie=world["dune"])
    assert sorted(ids(page)) == sorted([s["blr_d1_19"], s["la_d_22"]])


async def test_filter_by_venue_local_date(client: AsyncClient, world: dict):
    s, d = world["shows"], world["d"]
    page = await get(client, "/shows", date=d.isoformat())
    assert sorted(ids(page)) == sorted([s["blr_d_10"], s["blr_d_19"], s["la_d_19"], s["la_d_22"]])


async def test_filters_combine(client: AsyncClient, world: dict):
    s, d = world["shows"], world["d"]
    page = await get(
        client, "/shows", city=world["blr_city"], date=d.isoformat(), movie=world["inter"]
    )
    assert sorted(ids(page)) == sorted([s["blr_d_10"], s["blr_d_19"]])


async def test_date_boundary_across_time_zones(client: AsyncClient, admin: dict):
    """The date filter uses each venue's own calendar, not UTC's."""
    la = await make_screen(client, admin, timezone="America/Los_Angeles")
    blr = await make_screen(client, admin, timezone="Asia/Kolkata")
    movie = await make_movie(client, admin, duration_min=90)
    d = future_day(12)

    # 23:30 in LA on day D is already day D+1 in UTC (LA is UTC-7/-8).
    late_la = await make_show(client, admin, movie["id"], la["screen_id"], at(d, 23, 30))
    # 00:30 in Kolkata on day D+1 is still day D in UTC (Kolkata is UTC+5:30).
    early_blr = await make_show(
        client, admin, movie["id"], blr["screen_id"], at(d + timedelta(days=1), 0, 30)
    )
    assert datetime.fromisoformat(late_la["start_time"]).astimezone(UTC).date() == d + timedelta(1)
    assert datetime.fromisoformat(early_blr["start_time"]).astimezone(UTC).date() == d

    on_d = await get(client, "/shows", date=d.isoformat())
    on_d1 = await get(client, "/shows", date=(d + timedelta(days=1)).isoformat())
    assert ids(on_d) == [late_la["id"]]
    assert ids(on_d1) == [early_blr["id"]]


async def test_past_shows_are_hidden(
    client: AsyncClient, world: dict, db_session: AsyncSession, admin: dict
):
    # The API refuses to schedule in the past, so insert a past show directly.
    screen = await make_screen(client, admin)
    yesterday = datetime.now(UTC) - timedelta(days=1)
    db_session.add(
        Show(
            movie_id=world["inter"],
            screen_id=screen["screen_id"],
            start_time=yesterday,
            end_time=yesterday + timedelta(hours=2),
            prices={"REGULAR": "100.00", "PREMIUM": "150.00"},
        )
    )
    await db_session.commit()
    assert (await get(client, "/shows"))["total"] == 5


async def test_show_item_has_everything_needed_to_display_it(client: AsyncClient, world: dict):
    item = (await get(client, "/shows", city=world["la_city"], movie=world["inter"]))["items"][0]
    assert item["movie"]["title"] == "Interstellar"
    assert item["timezone"] == "America/Los_Angeles"
    assert item["start_local"] == at(world["d"], 19).isoformat()
    assert item["prices"] == {"REGULAR": "200.00", "PREMIUM": "350.00"}
    assert {"id", "name"} <= set(item["city"]) and {"id", "name"} <= set(item["screen"])
    assert item["venue"]["timezone"] == "America/Los_Angeles"


async def test_bad_date_is_422(client: AsyncClient):
    await get(client, "/shows", status=422, date="24-12-2026")


# --- Pagination --------------------------------------------------------------------------


async def test_pagination(client: AsyncClient, world: dict):
    first = await get(client, "/shows", size=2, page=1)
    second = await get(client, "/shows", size=2, page=2)
    third = await get(client, "/shows", size=2, page=3)
    beyond = await get(client, "/shows", size=2, page=4)

    assert first["total"] == second["total"] == 5
    assert (first["page"], first["size"]) == (1, 2)
    assert [len(p["items"]) for p in (first, second, third, beyond)] == [2, 2, 1, 0]
    all_ids = ids(first) + ids(second) + ids(third)
    assert len(set(all_ids)) == 5  # no show repeated or skipped across pages


@pytest.mark.parametrize("params", [{"page": 0}, {"size": 0}, {"size": 101}])
async def test_bad_pagination_is_422(client: AsyncClient, params: dict):
    await get(client, "/shows", status=422, **params)
    await get(client, "/movies", status=422, **params)


async def test_listing_uses_a_fixed_number_of_queries(
    client: AsyncClient, world: dict, test_engine: AsyncEngine
):
    """No N+1: listing 5 shows (each with movie, screen, venue, city) costs 2 queries,
    a count and one joined SELECT, however many shows there are."""
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", count)
    try:
        await get(client, "/shows")
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", count)
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 2, selects


# --- Movies ------------------------------------------------------------------------------


async def test_movies_list_and_search(client: AsyncClient, world: dict):
    everything = await get(client, "/movies")
    assert [m["title"] for m in everything["items"]] == ["Dune: Part Two", "Interstellar"]

    found = await get(client, "/movies", q="STELLAR")  # case-insensitive, matches inside titles
    assert [m["title"] for m in found["items"]] == ["Interstellar"]

    # "%" is searched literally, not used as a wildcard that matches everything.
    assert (await get(client, "/movies", q="%"))["total"] == 0


async def test_movie_by_id(client: AsyncClient, world: dict):
    movie = await get(client, f"/movies/{world['dune']}")
    assert movie["title"] == "Dune: Part Two"
    err = await get(client, "/movies/999999", status=404)
    assert err["error"]["code"] == "NOT_FOUND"


async def test_no_shows_is_an_empty_page(client: AsyncClient):
    assert await get(client, "/shows") == {"items": [], "page": 1, "size": 20, "total": 0}
    assert (await get(client, "/shows", date=date(2099, 1, 1).isoformat()))["total"] == 0
