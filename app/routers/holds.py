"""Seat holds: reserve seats for a few minutes before booking (login required)."""

import uuid

from fastapi import APIRouter, Response

from app.core.deps import CurrentUser, DbSession
from app.core.tx import run_tx
from app.schemas.hold import HoldIn, HoldOut
from app.services import holds as svc

router = APIRouter(tags=["holds"])


@router.post("/shows/{show_id}/holds", response_model=HoldOut, status_code=201)
async def create_hold(show_id: int, body: HoldIn, user: CurrentUser, db: DbSession) -> HoldOut:
    """Hold 1-10 seats, all or none, for 5 minutes. Returns the hold_id needed to book."""
    user_id = user.id  # plain int: a retry's rollback expires the User object
    return await run_tx(db, lambda: svc.create_hold(db, user_id, show_id, body.seat_ids))


@router.delete("/holds/{hold_id}", status_code=204)
async def release_hold(hold_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Response:
    """Give the seats back before the hold expires (the hold's owner only)."""
    user_id = user.id
    await run_tx(db, lambda: svc.release_hold(db, user_id, hold_id))
    return Response(status_code=204)
