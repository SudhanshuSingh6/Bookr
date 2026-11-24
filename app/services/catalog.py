"""Catalog business logic (cities, venues, screens, seats, movies).

The four simple resources share one generic create/update/delete/get/list
implementation: they differ only in their table and fields. Data integrity
(unique names, existing parents, no deleting rows still in use) is enforced by
database constraints; `integrity_error` turns a violation into a clear API error.
"""

from collections.abc import Sequence

from pydantic import BaseModel
from sqlalchemy import delete, exists, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, integrity_error, not_found
from app.models.base import Base
from app.models.catalog import Screen, Seat
from app.models.show import Show
from app.schemas.catalog import SeatLayoutIn


async def _commit(session: AsyncSession, *, deleting: bool = False) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise integrity_error(exc, deleting=deleting) from exc


async def get[M: Base](session: AsyncSession, model: type[M], obj_id: int) -> M:
    obj = await session.get(model, obj_id)
    if obj is None:
        raise not_found(model.__name__)
    return obj


async def list_all[M: Base](
    session: AsyncSession,
    model: type[M],
    *,
    filters: dict[str, int | None] | None = None,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[M]:
    query = select(model).order_by(model.id).limit(limit).offset(offset)  # type: ignore[attr-defined]
    for column, value in (filters or {}).items():
        if value is not None:
            query = query.where(getattr(model, column) == value)
    return (await session.scalars(query)).all()


async def create[M: Base](session: AsyncSession, model: type[M], data: BaseModel) -> M:
    obj = model(**data.model_dump())
    session.add(obj)
    await _commit(session)
    return obj


async def update[M: Base](session: AsyncSession, model: type[M], obj_id: int, data: BaseModel) -> M:
    """Full replace (PUT): every field comes from the request."""
    obj = await get(session, model, obj_id)
    for field, value in data.model_dump().items():
        setattr(obj, field, value)
    await _commit(session)
    return obj


async def remove[M: Base](session: AsyncSession, model: type[M], obj_id: int) -> None:
    obj = await get(session, model, obj_id)
    await session.delete(obj)
    # A RESTRICT foreign key fails here if anything still refers to this row → 409 IN_USE.
    await _commit(session, deleting=True)


async def get_seats(session: AsyncSession, screen_id: int) -> Sequence[Seat]:
    await get(session, Screen, screen_id)  # 404 for an unknown screen
    query = select(Seat).where(Seat.screen_id == screen_id).order_by(Seat.row, Seat.number)
    return (await session.scalars(query)).all()


async def replace_seat_layout(
    session: AsyncSession, screen_id: int, layout: SeatLayoutIn
) -> Sequence[Seat]:
    """Replace a screen's whole seat layout in one transaction: all old seats go,
    all new seats arrive, or (on any error) nothing changes.

    Guards:
    - a screen with an upcoming show → 409 SCREEN_IN_USE (its seat inventory is live);
    - seats used by past shows are kept as history by RESTRICT foreign keys → 409 IN_USE.
    """
    await get(session, Screen, screen_id)
    upcoming = select(exists().where(Show.screen_id == screen_id, Show.end_time > func.now()))
    if await session.scalar(upcoming):
        raise AppError(
            409, "SCREEN_IN_USE", "This screen has upcoming shows; its seats can't change"
        )
    rows = [
        {"screen_id": screen_id, "row": r.row, "number": n, "seat_type": r.seat_type}
        for r in layout.rows
        for n in range(1, r.count + 1)
    ]
    try:
        await session.execute(delete(Seat).where(Seat.screen_id == screen_id))
        await session.execute(insert(Seat), rows)  # one multi-row INSERT, not N round-trips
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise integrity_error(exc, deleting=True) from exc
    return await get_seats(session, screen_id)
