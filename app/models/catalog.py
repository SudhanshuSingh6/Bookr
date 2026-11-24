"""Catalog tables: where shows happen (city → venue → screen → seats) and what is shown (movies).

All foreign keys are ON DELETE RESTRICT: deleting a city that still has venues fails
(409 IN_USE) instead of silently cascading. Once shows and bookings exist, a cascade
could wipe booking history, which BUILD_PLAN.md forbids.
"""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

SEAT_TYPES = ("REGULAR", "PREMIUM", "RECLINER")


def _pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(), primary_key=True)


class City(Base):
    __tablename__ = "cities"

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(String(100), unique=True)


class Venue(Base):
    __tablename__ = "venues"
    __table_args__ = (UniqueConstraint("city_id", "name"),)

    id: Mapped[int] = _pk()
    city_id: Mapped[int] = mapped_column(ForeignKey("cities.id", ondelete="RESTRICT"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    address: Mapped[str] = mapped_column(String(300))
    # IANA zone name (e.g. "Asia/Kolkata"). Admins enter show times in this zone;
    # they are converted to UTC for storage (sub-phase 1.5).
    timezone: Mapped[str] = mapped_column(String(64))


class Screen(Base):
    __tablename__ = "screens"
    __table_args__ = (UniqueConstraint("venue_id", "name"),)

    id: Mapped[int] = _pk()
    venue_id: Mapped[int] = mapped_column(ForeignKey("venues.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(50))


class Seat(Base):
    __tablename__ = "seats"
    __table_args__ = (
        UniqueConstraint("screen_id", "row", "number"),  # no two "A5" seats on a screen
        CheckConstraint(
            "seat_type IN (" + ", ".join(f"'{t}'" for t in SEAT_TYPES) + ")",
            name="seat_type_valid",
        ),
        CheckConstraint("number > 0", name="number_positive"),
    )

    id: Mapped[int] = _pk()
    screen_id: Mapped[int] = mapped_column(ForeignKey("screens.id", ondelete="RESTRICT"))
    row: Mapped[str] = mapped_column(String(3))
    number: Mapped[int] = mapped_column(Integer)
    seat_type: Mapped[str] = mapped_column(String(10))


class Movie(Base):
    __tablename__ = "movies"
    __table_args__ = (CheckConstraint("duration_min > 0", name="duration_positive"),)

    id: Mapped[int] = _pk()
    title: Mapped[str] = mapped_column(String(200), index=True)
    duration_min: Mapped[int] = mapped_column(Integer)
    language: Mapped[str] = mapped_column(String(50))
    genre: Mapped[str] = mapped_column(String(50))
