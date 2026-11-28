"""SQLAlchemy models. Every model module must be imported here so that
`Base.metadata` knows all tables (Alembic autogenerate and the tests rely on it)."""

from app.models.auth import RefreshToken
from app.models.base import Base
from app.models.booking import Booking, BookingSeat, Hold, IdempotencyKey
from app.models.catalog import City, Movie, Screen, Seat, Venue
from app.models.show import Show, ShowSeat
from app.models.user import User

__all__ = [
    "Base",
    "Booking",
    "BookingSeat",
    "Hold",
    "IdempotencyKey",
    "RefreshToken",
    "City",
    "Movie",
    "Screen",
    "Seat",
    "Show",
    "ShowSeat",
    "User",
    "Venue",
]
