from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel

from app.schemas.catalog import CityOut, MovieOut, ScreenOut, VenueOut


class ShowListItem(BaseModel):
    """A show as listed to the public, with everything needed to display it."""

    id: int
    start_time: datetime  # UTC
    end_time: datetime  # UTC
    start_local: datetime  # wall-clock time at the venue
    end_local: datetime
    timezone: str
    prices: dict[str, Decimal]
    movie: MovieOut
    city: CityOut
    venue: VenueOut
    screen: ScreenOut
