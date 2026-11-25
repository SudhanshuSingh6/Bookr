"""Sub-phase 1.7: the seed script creates the sample data once and is safe to re-run."""

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.catalog import City, Movie, Screen, Seat, Venue
from app.models.show import Show, ShowSeat
from scripts.seed import seed

EXPECTED = {City: 1, Venue: 2, Screen: 4, Movie: 5, Show: 20}
SEATS = 2 * (8 * 12) + 2 * (7 * 14 + 2 * 14 + 10)  # 2 standard + 2 luxe screens = 464


async def counts(session: AsyncSession) -> dict:
    models = [*EXPECTED, Seat, ShowSeat]
    return {m: await session.scalar(select(func.count()).select_from(m)) for m in models}


async def test_seed_creates_sample_data_once(
    session_factory: async_sessionmaker[AsyncSession], client: AsyncClient
):
    async with session_factory() as session:
        first = await seed(session)
        after_first = await counts(session)

    assert all(old == 0 for _, old in first.values()), first
    assert {m: after_first[m] for m in EXPECTED} == EXPECTED
    assert after_first[Seat] == SEATS
    assert after_first[ShowSeat] == 5 * SEATS  # every show gets one row per seat on its screen

    async with session_factory() as session:
        second = await seed(session)
        assert await counts(session) == after_first
    assert all(new == 0 for new, _ in second.values()), second

    # The seeded shows are visible to anonymous browsing.
    city_id = (await client.get("/shows")).json()["items"][0]["city"]["id"]
    page = (await client.get("/shows", params={"city": city_id, "size": 100})).json()
    assert page["total"] == 20
    assert {i["prices"]["RECLINER"] for i in page["items"] if "RECLINER" in i["prices"]} == {
        "650.00"
    }
