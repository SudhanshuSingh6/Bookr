"""Admin show scheduling: /admin/shows. Times are entered in the venue's local time."""

from fastapi import APIRouter, Depends, Response

from app.core.deps import DbSession, require_admin
from app.schemas.show import ShowIn, ShowOut
from app.services import shows as svc

router = APIRouter(
    prefix="/admin/shows", tags=["admin: shows"], dependencies=[Depends(require_admin)]
)


@router.post("", response_model=ShowOut, status_code=201)
async def create_show(data: ShowIn, db: DbSession) -> ShowOut:
    """Schedule a show. `start_local` is the venue's wall-clock time (no offset); the
    end time is computed (movie duration + cleaning buffer). One seat row per seat is created."""
    return await svc.create_show(db, data)


@router.get("/{show_id}", response_model=ShowOut)
async def get_show(show_id: int, db: DbSession) -> ShowOut:
    return await svc.get_show(db, show_id)


@router.put("/{show_id}", response_model=ShowOut)
async def update_show(show_id: int, data: ShowIn, db: DbSession) -> ShowOut:
    """Full update. Once a show has bookings, only its prices may change."""
    return await svc.update_show(db, show_id, data)


@router.delete("/{show_id}", status_code=204)
async def delete_show(show_id: int, db: DbSession) -> Response:
    await svc.delete_show(db, show_id)
    return Response(status_code=204)
