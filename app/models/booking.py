"""Booking engine tables: holds, bookings, booking_seats, idempotency_keys.

Seat ownership lives in PostgreSQL (ADR 001). Besides the row locks the services take,
three PARTIAL unique indexes make the important rules impossible to break, even by a bug
or a race in application code:

  - one ACTIVE hold per user per show          (uq_holds_one_active_per_user_show)
  - one live (PENDING/CONFIRMED) booking per hold (uq_bookings_one_live_per_hold)
  - one ACTIVE booking_seat per show seat       (uq_booking_seats_one_active_per_seat)
    -> the final guarantee that a seat is never sold twice

"Partial" = the index only covers rows matching its WHERE clause, so history rows
(RELEASED holds, FAILED/CANCELLED bookings, RELEASED booking_seats) never block new ones.
Rows are never deleted: status columns record what happened.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

HOLD_STATUSES = ("ACTIVE", "CONFIRMED", "RELEASED", "EXPIRED")
BOOKING_STATUSES = ("PENDING", "CONFIRMED", "CANCELLED", "FAILED")
PAYMENT_STATUSES = ("UNPAID", "PAID", "REFUNDED")
BOOKING_SEAT_STATUSES = ("ACTIVE", "RELEASED")
IDEMPOTENCY_STATUSES = ("IN_PROGRESS", "DONE")

Money = Numeric(10, 2)  # exact decimal; never a float


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _fk(target: str):
    return ForeignKey(target, ondelete="RESTRICT")


class Hold(Base):
    """A user's claim on some seats of a show, valid until `expires_at` (DB clock)."""

    __tablename__ = "holds"
    __table_args__ = (
        CheckConstraint(_in("status", HOLD_STATUSES), name="status_valid"),
        CheckConstraint("cardinality(seat_ids) BETWEEN 1 AND 10", name="seat_count_valid"),
        # One ACTIVE hold per user per show. Time passing doesn't change `status`, so an
        # expired hold must be set to EXPIRED before the user can hold again (BUILD_PLAN
        # "Releasing seats"); an index predicate can't depend on the clock.
        Index(
            "uq_holds_one_active_per_user_show",
            "user_id",
            "show_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        # For the expiry job (Phase 3): find ACTIVE holds past their deadline.
        Index("ix_holds_status_expires_at", "status", "expires_at"),
    )

    # The hold id doubles as the hold token returned to the client: a random UUID
    # can't be guessed, unlike a sequential integer.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(_fk("users.id"))
    show_id: Mapped[int] = mapped_column(_fk("shows.id"))
    # Kept on the hold because once another hold takes over these (expired) seats,
    # show_seats no longer records which seats this hold had. Stored sorted.
    seat_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger))
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", server_default="ACTIVE")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint(_in("status", BOOKING_STATUSES), name="status_valid"),
        CheckConstraint(_in("payment_status", PAYMENT_STATUSES), name="payment_status_valid"),
        CheckConstraint("total_amount >= 0", name="total_amount_non_negative"),
        CheckConstraint("discount >= 0", name="discount_non_negative"),
        # At most one live booking per hold. FAILED attempts (payment declined) are
        # outside the index, so the user can retry payment on the same hold.
        Index(
            "uq_bookings_one_live_per_hold",
            "hold_id",
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'CONFIRMED')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(_fk("users.id"), index=True)  # booking history
    show_id: Mapped[int] = mapped_column(_fk("shows.id"))
    hold_id: Mapped[uuid.UUID] = mapped_column(_fk("holds.id"))
    status: Mapped[str] = mapped_column(String(10))
    payment_status: Mapped[str] = mapped_column(String(10))
    total_amount: Mapped[Decimal] = mapped_column(Money)  # amount charged, after discount
    discount: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"), server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BookingSeat(Base):
    """One seat of one booking, with the price paid for it. Never deleted: a
    cancellation sets status RELEASED, which keeps the history and frees the seat."""

    __tablename__ = "booking_seats"
    __table_args__ = (
        CheckConstraint(_in("status", BOOKING_SEAT_STATUSES), name="status_valid"),
        CheckConstraint("price >= 0", name="price_non_negative"),
        # The booked seat must be a real seat of that show.
        ForeignKeyConstraint(
            ["show_id", "seat_id"],
            ["show_seats.show_id", "show_seats.seat_id"],
            ondelete="RESTRICT",
        ),
        # THE final guarantee: whatever the application does, PostgreSQL refuses a
        # second ACTIVE booking of the same seat for the same show.
        Index(
            "uq_booking_seats_one_active_per_seat",
            "show_id",
            "seat_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    booking_id: Mapped[int] = mapped_column(_fk("bookings.id"), index=True)
    show_id: Mapped[int] = mapped_column(BigInteger)
    seat_id: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[Decimal] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE", server_default="ACTIVE")


class IdempotencyKey(Base):
    """A client's Idempotency-Key for POST /bookings, claimed before any work is done
    (used from sub-phase 2.4). `lease_id` is a fencing token: only the request holding
    the current lease may write the final result."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (CheckConstraint(_in("status", IDEMPOTENCY_STATUSES), name="status_valid"),)

    user_id: Mapped[int] = mapped_column(_fk("users.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))  # SHA-256 hex of the request
    status: Mapped[str] = mapped_column(String(12))
    lease_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    response_code: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict | None] = mapped_column(JSONB)
    locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
