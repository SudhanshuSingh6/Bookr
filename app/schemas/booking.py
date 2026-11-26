import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class BookingIn(BaseModel):
    # extra="forbid": a client can't send a price, total or discount. The server always
    # calculates the amount from shows.prices (no price tampering).
    model_config = ConfigDict(extra="forbid")

    hold_id: uuid.UUID
    # Mock payment: "tok_fail" is declined, anything else succeeds.
    payment_token: str = Field(default="tok_success", min_length=1, max_length=50)


class BookingSeatOut(BaseModel):
    seat_id: int
    row: str
    number: int
    seat_type: str
    price: Decimal
    status: str  # ACTIVE, or RELEASED after a cancellation


class BookingOut(BaseModel):
    id: int
    show_id: int
    hold_id: uuid.UUID
    status: str
    payment_status: str
    total_amount: Decimal  # amount charged, after discount
    discount: Decimal
    created_at: datetime
    cancelled_at: datetime | None
    seats: list[BookingSeatOut]
