"""Public show endpoints (no login needed)."""

from fastapi import APIRouter

from app.core.deps import DbSession
from app.schemas.seat_map import SeatMapOut
from app.services.seat_map import get_seat_map

router = APIRouter(tags=["shows"])


@router.get("/shows/{show_id}/seats", response_model=SeatMapOut)
async def seat_map(show_id: int, db: DbSession) -> SeatMapOut:
    """Every seat of the show with its price and status (AVAILABLE / HELD / BOOKED)."""
    return await get_seat_map(db, show_id)
