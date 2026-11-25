from decimal import Decimal

from pydantic import BaseModel


class SeatMapSeat(BaseModel):
    seat_id: int
    row: str
    number: int
    seat_type: str
    price: Decimal
    status: str  # AVAILABLE / HELD / BOOKED; a hold past its deadline shows as AVAILABLE


class SeatMapOut(BaseModel):
    """A show's seats and their current state. Deliberately has no hold_id or booking_id:
    those belong to other users (a hold id is the token that confirms a booking)."""

    show_id: int
    counts: dict[str, int]  # seats per status, e.g. {"AVAILABLE": 94, "HELD": 2, "BOOKED": 0}
    seats: list[SeatMapSeat]
