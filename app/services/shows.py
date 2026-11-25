"""Scheduling shows: local time → UTC, overlap protection, per-show seat inventory."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import delete, exists, func, insert, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError, integrity_error, not_found
from app.models.booking import Booking
from app.models.catalog import Movie, Screen, Seat, Venue
from app.models.show import Show, ShowSeat
from app.schemas.show import ShowIn, ShowOut

SHOW_OVERLAP = AppError(409, "SHOW_OVERLAP", "Another show on this screen overlaps this time")
SHOW_HAS_BOOKINGS = AppError(
    409, "SHOW_HAS_BOOKINGS", "This show has bookings: only its prices can change"
)


# --- Time ------------------------------------------------------------------------------


def local_to_utc(local: datetime, tz_name: str) -> datetime:
    """Convert a venue wall-clock time to UTC, refusing times that daylight saving makes
    invalid instead of guessing.

    - Non-existent (spring forward, e.g. 02:30 when clocks jump 02:00 → 03:00): converting
      to UTC and back gives a different wall-clock time.
    - Ambiguous (fall back, e.g. 01:30 happens twice): the first and second occurrence
      (`fold=0` / `fold=1`) have different UTC offsets.
    """
    tz = ZoneInfo(tz_name)
    first = local.replace(tzinfo=tz, fold=0)
    if first.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != local:
        raise AppError(
            422,
            "NONEXISTENT_LOCAL_TIME",
            f"{local:%Y-%m-%d %H:%M} does not exist in {tz_name} (clocks skip it)",
        )
    if first.utcoffset() != local.replace(tzinfo=tz, fold=1).utcoffset():
        raise AppError(
            422,
            "AMBIGUOUS_LOCAL_TIME",
            f"{local:%Y-%m-%d %H:%M} happens twice in {tz_name} (clocks go back); "
            "choose another time",
        )
    return first.astimezone(UTC)


def to_out(show: Show, tz_name: str) -> ShowOut:
    tz = ZoneInfo(tz_name)
    return ShowOut(
        id=show.id,
        movie_id=show.movie_id,
        screen_id=show.screen_id,
        timezone=tz_name,
        start_time=show.start_time,
        end_time=show.end_time,
        start_local=show.start_time.astimezone(tz).replace(tzinfo=None),
        end_local=show.end_time.astimezone(tz).replace(tzinfo=None),
        prices={k: Decimal(v) for k, v in show.prices.items()},
    )


# --- Lookups and checks ----------------------------------------------------------------


async def _screen_timezone(session: AsyncSession, screen_id: int) -> str:
    tz = await session.scalar(
        select(Venue.timezone)
        .join(Screen, Screen.venue_id == Venue.id)
        .where(Screen.id == screen_id)
    )
    if tz is None:
        raise AppError(422, "REFERENCE_NOT_FOUND", "Screen does not exist")
    return tz


async def _movie(session: AsyncSession, movie_id: int) -> Movie:
    movie = await session.get(Movie, movie_id)
    if movie is None:
        raise AppError(422, "REFERENCE_NOT_FOUND", "Movie does not exist")
    return movie


def _end_time(start: datetime, movie: Movie) -> datetime:
    buffer = get_settings().show_cleaning_buffer_minutes
    return start + timedelta(minutes=movie.duration_min + buffer)


async def _check_prices(session: AsyncSession, screen_id: int, prices: dict) -> dict[str, str]:
    """Require a price for exactly the seat types this screen has. Returns the prices
    as 2-decimal strings for storage."""
    seat_types = set(
        (
            await session.scalars(
                select(Seat.seat_type).where(Seat.screen_id == screen_id).distinct()
            )
        ).all()
    )
    if not seat_types:
        raise AppError(422, "SCREEN_HAS_NO_SEATS", "Add a seat layout to this screen first")
    if set(prices) != seat_types:
        raise AppError(
            422,
            "PRICES_MISMATCH",
            f"Give a price for exactly these seat types: {', '.join(sorted(seat_types))}",
        )
    return {k: str(Decimal(v).quantize(Decimal("0.01"))) for k, v in prices.items()}


async def _check_overlap(
    session: AsyncSession, screen_id: int, start: datetime, end: datetime, exclude_id: int | None
) -> None:
    """Friendly pre-check for a clear error. It is NOT the guarantee: two concurrent
    requests can both pass it. The ex_shows_no_overlap constraint is the guarantee."""
    conditions = [
        Show.screen_id == screen_id,
        # Same test as the constraint: half-open ranges [start, end) that share any instant.
        func.tstzrange(Show.start_time, Show.end_time).op("&&")(func.tstzrange(start, end)),
    ]
    if exclude_id is not None:  # on update, a show doesn't overlap itself
        conditions.append(Show.id != exclude_id)
    if await session.scalar(select(exists().where(*conditions))):
        raise SHOW_OVERLAP


async def has_bookings(session: AsyncSession, show_id: int) -> bool:
    """True if the show has any booking (in any status, so history is never orphaned)
    or any seat that is currently held or booked."""
    booked = exists().where(Booking.show_id == show_id)
    seats_in_use = exists().where(ShowSeat.show_id == show_id, ShowSeat.status != "AVAILABLE")
    return bool(await session.scalar(select(or_(booked, seats_in_use))))


def _check_future(start: datetime) -> None:
    if start <= datetime.now(UTC):
        raise AppError(422, "START_IN_PAST", "A show must start in the future")


async def _create_show_seats(session: AsyncSession, show_id: int, screen_id: int) -> None:
    # One INSERT ... SELECT: a row per seat of the screen, all AVAILABLE.
    await session.execute(
        insert(ShowSeat).from_select(
            ["show_id", "seat_id"],
            select(literal(show_id, Show.id.type), Seat.id).where(Seat.screen_id == screen_id),
        )
    )


async def _commit(session: AsyncSession, *, deleting: bool = False) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise integrity_error(
            exc, deleting=deleting, overrides={"ex_shows_no_overlap": SHOW_OVERLAP}
        ) from exc


async def _locked_show(session: AsyncSession, show_id: int) -> Show:
    # FOR UPDATE: concurrent edits of the same show run one after the other.
    show = await session.get(Show, show_id, with_for_update=True)
    if show is None:
        raise not_found("Show")
    return show


# --- Public service functions ----------------------------------------------------------


async def create_show(session: AsyncSession, data: ShowIn) -> ShowOut:
    tz = await _screen_timezone(session, data.screen_id)
    movie = await _movie(session, data.movie_id)
    start = local_to_utc(data.start_local, tz)
    _check_future(start)
    end = _end_time(start, movie)
    prices = await _check_prices(session, data.screen_id, data.prices)
    await _check_overlap(session, data.screen_id, start, end, exclude_id=None)

    show = Show(
        movie_id=movie.id, screen_id=data.screen_id, start_time=start, end_time=end, prices=prices
    )
    session.add(show)
    try:
        # Show and its seat inventory are created in ONE transaction: never a show without seats.
        await session.flush()  # sends the INSERT; the exclusion constraint is checked here
        await _create_show_seats(session, show.id, data.screen_id)
    except IntegrityError as exc:
        await session.rollback()
        raise integrity_error(exc, overrides={"ex_shows_no_overlap": SHOW_OVERLAP}) from exc
    await _commit(session)
    return to_out(show, tz)


async def get_show(session: AsyncSession, show_id: int) -> ShowOut:
    show = await session.get(Show, show_id)
    if show is None:
        raise not_found("Show")
    return to_out(show, await _screen_timezone(session, show.screen_id))


async def update_show(session: AsyncSession, show_id: int, data: ShowIn) -> ShowOut:
    show = await _locked_show(session, show_id)
    tz = await _screen_timezone(session, data.screen_id)
    start = local_to_utc(data.start_local, tz)
    reschedules = (data.movie_id, data.screen_id, start) != (
        show.movie_id,
        show.screen_id,
        show.start_time,
    )
    prices = await _check_prices(session, data.screen_id, data.prices)

    if reschedules:
        # Moving a show that people have tickets for would silently change their booking.
        if await has_bookings(session, show_id):
            raise SHOW_HAS_BOOKINGS
        _check_future(start)
        end = _end_time(start, await _movie(session, data.movie_id))
        await _check_overlap(session, data.screen_id, start, end, exclude_id=show_id)
        if data.screen_id != show.screen_id:
            # Different screen → different seats: rebuild the inventory.
            await session.execute(delete(ShowSeat).where(ShowSeat.show_id == show_id))
            await _create_show_seats(session, show_id, data.screen_id)
        show.movie_id, show.screen_id = data.movie_id, data.screen_id
        show.start_time, show.end_time = start, end
    show.prices = prices
    await _commit(session)
    return to_out(show, tz)


async def delete_show(session: AsyncSession, show_id: int) -> None:
    await _locked_show(session, show_id)
    if await has_bookings(session, show_id):
        raise SHOW_HAS_BOOKINGS
    # Explicit deletes (no ON DELETE CASCADE anywhere): the inventory, then the show.
    await session.execute(delete(ShowSeat).where(ShowSeat.show_id == show_id))
    await session.execute(delete(Show).where(Show.id == show_id))
    await _commit(session, deleting=True)
