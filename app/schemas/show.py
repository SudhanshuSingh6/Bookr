from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.catalog import SeatType

# Money: Decimal with at most 2 decimal places, never a float. Serialized as a string ("250.00").
Price = Annotated[Decimal, Field(ge=0, max_digits=10, decimal_places=2)]


class ShowIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    movie_id: int
    screen_id: int
    # Wall-clock time at the venue, e.g. "2026-12-24T19:00:00". The server converts it
    # to UTC using the venue's time zone.
    start_local: datetime = Field(examples=["2026-12-24T19:00:00"])
    prices: dict[SeatType, Price] = Field(examples=[{"REGULAR": "250.00", "PREMIUM": "400.00"}])

    @field_validator("start_local")
    @classmethod
    def must_be_local_wall_clock(cls, v: datetime) -> datetime:
        if v.tzinfo is not None:
            raise ValueError(
                "give the venue's local time without a UTC offset, e.g. 2026-12-24T19:00:00"
            )
        return v


class ShowOut(BaseModel):
    id: int
    movie_id: int
    screen_id: int
    timezone: str  # the venue's IANA zone
    start_time: datetime  # UTC
    end_time: datetime  # UTC (start + movie duration + cleaning buffer)
    start_local: datetime  # venue wall-clock time, no offset
    end_local: datetime
    prices: dict[str, Decimal]
