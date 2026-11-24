"""Admin catalog endpoints: /admin/cities, /admin/venues, /admin/screens, /admin/movies,
plus the seat layout of a screen. Every route here requires an admin (router-level dependency).
"""

from collections.abc import Sequence

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from app.core.deps import DbSession, require_admin
from app.models.base import Base
from app.models.catalog import City, Movie, Screen, Seat, Venue
from app.schemas.catalog import (
    CityIn,
    CityOut,
    MovieIn,
    MovieOut,
    ScreenIn,
    ScreenOut,
    SeatLayoutIn,
    SeatOut,
    VenueIn,
    VenueOut,
)
from app.services import catalog as svc

router = APIRouter(prefix="/admin", tags=["admin: catalog"], dependencies=[Depends(require_admin)])


def add_crud_routes(
    path: str,
    model: type[Base],
    schema_in: type[BaseModel],
    schema_out: type[BaseModel],
    parent_filter: str | None = None,
) -> None:
    """Register list/get/create/update/delete for one resource.

    The four resources behave identically, so one function defines the routes once
    instead of four copies. `parent_filter` adds an optional query filter to the list
    (e.g. GET /admin/venues?city_id=1).
    """

    @router.get(f"/{path}", response_model=list[schema_out], name=f"list_{path}")
    async def list_items(
        db: DbSession,
        parent_id: int | None = Query(
            None, alias=parent_filter or "parent_id", include_in_schema=parent_filter is not None
        ),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
    ) -> Sequence[Base]:
        filters = {parent_filter: parent_id} if parent_filter else None
        return await svc.list_all(db, model, filters=filters, limit=limit, offset=offset)

    @router.get(f"/{path}/{{obj_id}}", response_model=schema_out, name=f"get_{path}")
    async def get_item(obj_id: int, db: DbSession) -> Base:
        return await svc.get(db, model, obj_id)

    @router.post(f"/{path}", response_model=schema_out, status_code=201, name=f"create_{path}")
    async def create_item(data: schema_in, db: DbSession) -> Base:  # type: ignore[valid-type]
        return await svc.create(db, model, data)

    @router.put(f"/{path}/{{obj_id}}", response_model=schema_out, name=f"update_{path}")
    async def update_item(obj_id: int, data: schema_in, db: DbSession) -> Base:  # type: ignore[valid-type]
        return await svc.update(db, model, obj_id, data)

    @router.delete(f"/{path}/{{obj_id}}", status_code=204, name=f"delete_{path}")
    async def delete_item(obj_id: int, db: DbSession) -> Response:
        await svc.remove(db, model, obj_id)
        return Response(status_code=204)


add_crud_routes("cities", City, CityIn, CityOut)
add_crud_routes("venues", Venue, VenueIn, VenueOut, parent_filter="city_id")
add_crud_routes("screens", Screen, ScreenIn, ScreenOut, parent_filter="venue_id")
add_crud_routes("movies", Movie, MovieIn, MovieOut)


@router.get("/screens/{screen_id}/seats", response_model=list[SeatOut])
async def get_seat_layout(screen_id: int, db: DbSession) -> Sequence[Seat]:
    return await svc.get_seats(db, screen_id)


@router.post("/screens/{screen_id}/seats", response_model=list[SeatOut])
async def replace_seat_layout(
    screen_id: int, layout: SeatLayoutIn, db: DbSession
) -> Sequence[Seat]:
    """Replace the screen's entire seat layout (all or nothing)."""
    return await svc.replace_seat_layout(db, screen_id, layout)
