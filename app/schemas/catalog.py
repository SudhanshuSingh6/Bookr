"""Request/response models for the catalog. `...In` = request body (create and full PUT),
`...Out` = response. Validation errors here become 422 VALIDATION_ERROR."""

from functools import lru_cache
from typing import Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.catalog import SEAT_TYPES

SeatType = Literal[SEAT_TYPES]  # type: ignore[valid-type]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- City ---
class CityIn(_In):
    name: str = Field(min_length=1, max_length=100)


class CityOut(_Out):
    id: int
    name: str


# --- Venue ---
@lru_cache
def _known_timezones() -> frozenset[str]:
    return frozenset(available_timezones())


class VenueIn(_In):
    city_id: int
    name: str = Field(min_length=1, max_length=100)
    address: str = Field(min_length=1, max_length=300)
    timezone: str = Field(examples=["Asia/Kolkata"])

    @field_validator("timezone")
    @classmethod
    def must_be_iana_zone(cls, v: str) -> str:
        # Only real IANA zones: show times are converted with zoneinfo in sub-phase 1.5,
        # and an offset like "+05:30" would ignore daylight-saving changes.
        if v not in _known_timezones():
            raise ValueError("must be an IANA time zone name, e.g. 'Asia/Kolkata'")
        return v


class VenueOut(_Out):
    id: int
    city_id: int
    name: str
    address: str
    timezone: str


# --- Screen ---
class ScreenIn(_In):
    venue_id: int
    name: str = Field(min_length=1, max_length=50)


class ScreenOut(_Out):
    id: int
    venue_id: int
    name: str


# --- Seat layout ---
class SeatRowIn(_In):
    row: str = Field(pattern=r"^[A-Z]{1,3}$", examples=["A"])
    count: int = Field(ge=1, le=50)
    seat_type: SeatType = "REGULAR"


class SeatLayoutIn(_In):
    """The whole layout of a screen, row by row. Seats are numbered 1..count in each row."""

    rows: list[SeatRowIn] = Field(min_length=1, max_length=60)

    @field_validator("rows")
    @classmethod
    def rows_unique(cls, rows: list[SeatRowIn]) -> list[SeatRowIn]:
        names = [r.row for r in rows]
        if len(names) != len(set(names)):
            raise ValueError("each row may appear only once")
        return rows


class SeatOut(_Out):
    id: int
    row: str
    number: int
    seat_type: str


# --- Movie ---
class MovieIn(_In):
    title: str = Field(min_length=1, max_length=200)
    duration_min: int = Field(ge=1, le=600)
    language: str = Field(min_length=1, max_length=50)
    genre: str = Field(min_length=1, max_length=50)


class MovieOut(_Out):
    id: int
    title: str
    duration_min: int
    language: str
    genre: str
