"""Public browse endpoints: no login needed."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from app.core.deps import DbSession
from app.schemas.browse import ShowListItem
from app.schemas.catalog import MovieOut
from app.schemas.common import Page
from app.services import browse as svc

router = APIRouter(tags=["browse"])

PageNo = Annotated[int, Query(ge=1, description="1-based page number")]
PageSize = Annotated[int, Query(ge=1, le=100, description="Items per page (max 100)")]


@router.get("/movies", response_model=Page[MovieOut])
async def list_movies(
    db: DbSession,
    q: Annotated[str | None, Query(max_length=100, description="Search in titles")] = None,
    page: PageNo = 1,
    size: PageSize = 20,
) -> Page[MovieOut]:
    return await svc.list_movies(db, q, page, size)


@router.get("/movies/{movie_id}", response_model=MovieOut)
async def get_movie(movie_id: int, db: DbSession) -> MovieOut:
    return await svc.get_movie(db, movie_id)


@router.get("/shows", response_model=Page[ShowListItem])
async def list_shows(
    db: DbSession,
    city: Annotated[int | None, Query(description="City id")] = None,
    day: Annotated[
        date | None, Query(alias="date", description="Venue-local date, YYYY-MM-DD")
    ] = None,
    movie: Annotated[int | None, Query(description="Movie id")] = None,
    page: PageNo = 1,
    size: PageSize = 20,
) -> Page[ShowListItem]:
    """Upcoming shows, soonest first, optionally filtered by city, local date and movie."""
    return await svc.list_shows(db, city_id=city, day=day, movie_id=movie, page=page, size=size)
