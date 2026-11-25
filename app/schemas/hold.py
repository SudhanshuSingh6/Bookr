import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class HoldIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Count and duplicates are checked by the service, so the client gets the specific
    # 422 INVALID_SEATS code; max_length here only bounds the request size.
    seat_ids: list[int] = Field(max_length=50, examples=[[101, 102]])


class HoldOut(BaseModel):
    hold_id: uuid.UUID  # the token needed to book (POST /bookings) or release the seats
    show_id: int
    seat_ids: list[int]
    expires_at: datetime  # UTC, set by the database clock
