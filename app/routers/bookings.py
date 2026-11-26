"""Bookings: confirm a hold with payment, see your own bookings, cancel (login required)."""

from typing import Annotated

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from app.core.deps import CurrentUser, DbSession
from app.core.tx import run_tx
from app.schemas.booking import BookingIn, BookingOut
from app.schemas.common import Page, PageNo, PageSize
from app.services import bookings as svc
from app.services.idempotency import Replay

router = APIRouter(tags=["bookings"])

IdempotencyKey = Annotated[
    str,
    Header(
        min_length=1,
        max_length=100,
        description="A unique id for this booking attempt (e.g. a UUID). Send the SAME "
        "value when retrying, so the booking happens at most once.",
    ),
]


@router.post("/bookings", response_model=BookingOut, status_code=201)
async def create_booking(
    body: BookingIn, user: CurrentUser, db: DbSession, idempotency_key: IdempotencyKey
):
    """Book the seats of your hold. The price is calculated by the server. Retrying with
    the same Idempotency-Key returns the original response instead of booking again."""
    result = await svc.book(db, user.id, idempotency_key, body)
    if isinstance(result, Replay):
        return JSONResponse(result.body, result.status, headers={"Idempotent-Replayed": "true"})
    return result


@router.get("/bookings", response_model=Page[BookingOut])
async def list_my_bookings(
    user: CurrentUser, db: DbSession, page: PageNo = 1, size: PageSize = 20
) -> Page[BookingOut]:
    """Your booking history, newest first, including failed and cancelled attempts."""
    return await svc.list_bookings(db, user.id, page, size)


@router.get("/bookings/{booking_id}", response_model=BookingOut)
async def get_my_booking(booking_id: int, user: CurrentUser, db: DbSession) -> BookingOut:
    return await svc.get_booking(db, user.id, booking_id)


@router.post("/bookings/{booking_id}/cancel", response_model=BookingOut)
async def cancel_booking(booking_id: int, user: CurrentUser, db: DbSession) -> BookingOut:
    """Cancel up to 2 hours before the show: the seats are freed and the amount paid is
    refunded. The booking stays in your history as CANCELLED."""
    user_id = user.id  # a rollback inside run_tx expires ORM objects: keep the plain id
    return await run_tx(db, lambda: svc.cancel(db, user_id, booking_id))
