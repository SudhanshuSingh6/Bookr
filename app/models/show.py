"""Shows (a movie on a screen at a time) and their per-seat inventory (show_seats).

PostgreSQL is the single source of truth for seat state: one show_seats row per seat
per show holds that seat's status. Phase 2 claims seats with row locks on these rows.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

SEAT_STATUSES = ("AVAILABLE", "HELD", "BOOKED")


class Show(Base):
    __tablename__ = "shows"
    __table_args__ = (
        CheckConstraint("end_time > start_time", name="ends_after_start"),
        # The database itself refuses two shows on the same screen whose time ranges
        # overlap, even if two admins create them at the same instant. tstzrange is
        # half-open [start, end), so a show may begin exactly when the previous one ends.
        # `screen_id WITH =` inside a GiST index needs the btree_gist extension.
        ExcludeConstraint(
            ("screen_id", "="),
            (text("tstzrange(start_time, end_time)"), "&&"),  # columns, not strings
            name="ex_shows_no_overlap",
            using="gist",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    movie_id: Mapped[int] = mapped_column(ForeignKey("movies.id", ondelete="RESTRICT"), index=True)
    screen_id: Mapped[int] = mapped_column(ForeignKey("screens.id", ondelete="RESTRICT"))
    # Always timezone-aware UTC. The venue's local time is derived for display.
    start_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Price per seat type, amounts as strings ({"REGULAR": "250.00"}): JSON numbers
    # would be read back as floats, and money is never a float.
    prices: Mapped[dict[str, str]] = mapped_column(JSONB)


class ShowSeat(Base):
    __tablename__ = "show_seats"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in SEAT_STATUSES) + ")",
            name="status_valid",
        ),
    )

    show_id: Mapped[int] = mapped_column(
        ForeignKey("shows.id", ondelete="RESTRICT"), primary_key=True
    )
    seat_id: Mapped[int] = mapped_column(
        ForeignKey("seats.id", ondelete="RESTRICT"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(10), default="AVAILABLE", server_default="AVAILABLE")
    # HELD: hold_id + held_until (a copy of holds.expires_at; always set together).
    # BOOKED: booking_id. A HELD seat whose held_until has passed counts as free, even
    # before the cleanup job sets it back to AVAILABLE.
    hold_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("holds.id", ondelete="RESTRICT"), index=True
    )
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id", ondelete="RESTRICT"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
