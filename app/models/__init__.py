"""SQLAlchemy models. Every model module must be imported here so that
`Base.metadata` knows all tables (Alembic autogenerate and the tests rely on it)."""

from app.models.base import Base
from app.models.catalog import City, Movie, Screen, Seat, Venue
from app.models.show import Show, ShowSeat
from app.models.user import User

__all__ = ["Base", "City", "Movie", "Screen", "Seat", "Show", "ShowSeat", "User", "Venue"]
