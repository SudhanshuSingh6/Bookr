"""Public browsing: movies and upcoming shows. Read-only."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import Date, Select, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import not_found
from app.models.catalog import City, Movie, Screen, Venue
from app.models.show import Show
from app.schemas.browse import ShowListItem
from app.schemas.catalog import CityOut, MovieOut, ScreenOut, VenueOut
from app.schemas.common import Page


async def _page(session: AsyncSession, query: Select, page: int, size: int) -> tuple[list, int]:
    """Run `query` for one page, plus a count of all matching rows (same filters)."""
    total = await session.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = (await session.execute(query.limit(size).offset((page - 1) * size))).all()
    return rows, total or 0


async def list_movies(session: AsyncSession, q: str | None, page: int, size: int) -> Page[MovieOut]:
    query = select(Movie).order_by(Movie.title, Movie.id)
    if q:
        # icontains = case-insensitive LIKE; autoescape makes "%" and "_" in the
        # search text literal characters instead of wildcards.
        query = query.where(Movie.title.icontains(q, autoescape=True))
    rows, total = await _page(session, query, page, size)
    items = [MovieOut.model_validate(movie) for (movie,) in rows]
    return Page[MovieOut](items=items, page=page, size=size, total=total)


async def get_movie(session: AsyncSession, movie_id: int) -> MovieOut:
    movie = await session.get(Movie, movie_id)
    if movie is None:
        raise not_found("Movie")
    return MovieOut.model_validate(movie)


async def list_shows(
    session: AsyncSession,
    *,
    city_id: int | None,
    day: date | None,
    movie_id: int | None,
    page: int,
    size: int,
) -> Page[ShowListItem]:
    # ONE query joins everything a listing needs, instead of loading each show's movie,
    # screen, venue and city separately (which would be 1 + 4N queries: the "N+1" problem).
    query = (
        select(Show, Movie, Screen, Venue, City)
        .join(Movie, Movie.id == Show.movie_id)
        .join(Screen, Screen.id == Show.screen_id)
        .join(Venue, Venue.id == Screen.venue_id)
        .join(City, City.id == Venue.city_id)
        .where(Show.start_time > func.now())  # upcoming only
        .order_by(Show.start_time, Show.id)
    )
    if city_id is not None:
        query = query.where(City.id == city_id)
    if movie_id is not None:
        query = query.where(Show.movie_id == movie_id)
    if day is not None:
        # "date" means the day on the venue's own calendar. `start_time AT TIME ZONE
        # venue.timezone` converts each show with its own venue's zone (DST-correct),
        # so a 23:30 show in Los Angeles counts on its local day, not the UTC day.
        local_day = cast(func.timezone(Venue.timezone, Show.start_time), Date)
        # Any local day lies within [day-1, day+2) in UTC (offsets range from -12h to +14h).
        # This coarse range lets the index on start_time narrow the rows first.
        utc_from = datetime.combine(day, time.min, UTC) - timedelta(days=1)
        query = query.where(
            local_day == day,
            Show.start_time >= utc_from,
            Show.start_time < utc_from + timedelta(days=3),
        )

    rows, total = await _page(session, query, page, size)
    items = []
    for show, movie, screen, venue, city in rows:
        tz = ZoneInfo(venue.timezone)
        items.append(
            ShowListItem(
                id=show.id,
                start_time=show.start_time,
                end_time=show.end_time,
                start_local=show.start_time.astimezone(tz).replace(tzinfo=None),
                end_local=show.end_time.astimezone(tz).replace(tzinfo=None),
                timezone=venue.timezone,
                prices={k: Decimal(v) for k, v in show.prices.items()},
                movie=MovieOut.model_validate(movie),
                city=CityOut.model_validate(city),
                venue=VenueOut.model_validate(venue),
                screen=ScreenOut.model_validate(screen),
            )
        )
    return Page[ShowListItem](items=items, page=page, size=size, total=total)
