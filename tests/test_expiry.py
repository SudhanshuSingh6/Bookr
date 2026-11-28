"""Sub-phase 3.2: the hold expiry cleanup (FR14) and its Celery task.

The service is tested directly (no broker). The Celery task is run eagerly, which also
runs the real async-in-a-sync-worker bridge (asyncio.run + a NullPool engine).
"""

import asyncio
import time
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.booking import Hold
from app.models.show import ShowSeat
from app.services.expiry import ExpiryResult, expire_stale_holds
from app.workers import tasks
from app.workers.celery_app import celery_app
from tests.conftest import TEST_DB, MakeUser, auth_headers, settings
from tests.factories import (
    assert_seat_invariants,
    book,
    call,
    expire_hold,
    make_bookable_show,
    place_hold,
)


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    return await make_bookable_show(client, admin, db_session)


@pytest.fixture
async def users(make_user: MakeUser) -> list[dict]:
    return [auth_headers(await make_user()) for _ in range(4)]


@pytest.fixture
def run_cleanup(session_factory: async_sessionmaker[AsyncSession]):
    """Run the cleanup in its own session, as the worker would."""

    async def _run() -> ExpiryResult:
        async with session_factory() as session:
            return await expire_stale_holds(session)

    return _run


async def hold_status(db: AsyncSession, hold_id: str) -> str:
    db.expire_all()
    return await db.scalar(select(Hold.status).where(Hold.id == uuid.UUID(hold_id)))


async def seats(db: AsyncSession, show_id: int) -> dict[int, tuple[str, uuid.UUID | None]]:
    db.expire_all()
    rows = await db.execute(
        select(ShowSeat.seat_id, ShowSeat.status, ShowSeat.hold_id).where(
            ShowSeat.show_id == show_id
        )
    )
    return {seat_id: (status, hold_id) for seat_id, status, hold_id in rows}


async def test_expires_only_expired_active_holds(
    client: AsyncClient, show: dict, users: list[dict], db_session: AsyncSession, run_cleanup
):
    s = show["seat_ids"]
    stale = await place_hold(client, users[0], show["id"], s[0:2])
    live = await place_hold(client, users[1], show["id"], s[2:4])
    released = await place_hold(client, users[2], show["id"], s[4:5])
    await call(client, users[2], "DELETE", f"/holds/{released['hold_id']}", status=204)
    booked = await place_hold(client, users[3], show["id"], s[5:6])
    await book(client, users[3], booked["hold_id"])
    for h in (stale, released, booked):  # their deadlines pass too: only status matters
        await expire_hold(db_session, h["hold_id"])

    assert await run_cleanup() == ExpiryResult(holds=1, seats=2)

    assert await hold_status(db_session, stale["hold_id"]) == "EXPIRED"
    assert await hold_status(db_session, live["hold_id"]) == "ACTIVE"
    assert await hold_status(db_session, released["hold_id"]) == "RELEASED"
    assert await hold_status(db_session, booked["hold_id"]) == "CONFIRMED"
    state = await seats(db_session, show["id"])
    assert [state[i][0] for i in s[0:6]] == [
        "AVAILABLE", "AVAILABLE", "HELD", "HELD", "AVAILABLE", "BOOKED"
    ]  # fmt: skip
    await assert_seat_invariants(db_session, show["id"])

    assert await run_cleanup() == ExpiryResult()  # running again finds nothing


async def test_cleanup_after_a_takeover_leaves_the_new_owner_alone(
    client: AsyncClient, show: dict, users: list[dict], db_session: AsyncSession, run_cleanup
):
    a, b, c = show["seat_ids"][:3]
    alice, bob = users[0], users[1]
    old = await place_hold(client, alice, show["id"], [a, b])
    await expire_hold(db_session, old["hold_id"])
    new = await place_hold(client, bob, show["id"], [b, c])  # Bob takes b over

    assert await run_cleanup() == ExpiryResult(holds=1, seats=1)  # only a was still Alice's

    state = await seats(db_session, show["id"])
    assert state[a] == ("AVAILABLE", None)
    assert state[b] == state[c] == ("HELD", uuid.UUID(new["hold_id"]))
    assert await hold_status(db_session, old["hold_id"]) == "EXPIRED"
    await book(client, bob, new["hold_id"])  # Bob's hold is fully intact
    await assert_seat_invariants(db_session, show["id"])


async def test_a_locked_hold_is_skipped_then_cleaned_later(
    client: AsyncClient,
    show: dict,
    users: list[dict],
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    run_cleanup,
):
    held = await place_hold(client, users[0], show["id"], show["seat_ids"][:2])
    await expire_hold(db_session, held["hold_id"])

    # Another transaction holds the hold row locked, as a confirm in progress would.
    async with session_factory() as confirm:
        await confirm.execute(
            select(Hold.id).where(Hold.id == uuid.UUID(held["hold_id"])).with_for_update()
        )
        started = time.perf_counter()
        assert await run_cleanup() == ExpiryResult()  # skipped...
        assert time.perf_counter() - started < 2  # ...without waiting for the lock (5 s)
        assert await hold_status(db_session, held["hold_id"]) == "ACTIVE"
        await confirm.rollback()

    assert await run_cleanup() == ExpiryResult(holds=1, seats=2)  # next run gets it


async def test_after_cleanup_the_hold_is_over_for_its_owner(
    client: AsyncClient, show: dict, users: list[dict], db_session: AsyncSession, run_cleanup
):
    alice = users[0]
    held = await place_hold(client, alice, show["id"], show["seat_ids"][:2])
    await expire_hold(db_session, held["hold_id"])
    await run_cleanup()

    resp = await book(client, alice, held["hold_id"], status=410)
    assert resp.json()["error"]["code"] == "HOLD_EXPIRED"
    err = await call(client, alice, "DELETE", f"/holds/{held['hold_id']}", status=409)
    assert err["error"]["code"] == "HOLD_NOT_ACTIVE"
    await place_hold(client, alice, show["id"], show["seat_ids"][:2])  # can hold again


async def test_overlapping_runs_are_safe(
    client: AsyncClient, show: dict, make_user: MakeUser, db_session: AsyncSession, run_cleanup
):
    # SKIP LOCKED: two runs at once never process the same hold, and nothing deadlocks.
    for seat in show["seat_ids"]:
        held = await place_hold(client, auth_headers(await make_user()), show["id"], [seat])
        await expire_hold(db_session, held["hold_id"])

    first, second = await asyncio.gather(run_cleanup(), run_cleanup())
    assert first.holds + second.holds == len(show["seat_ids"])
    assert first.seats + second.seats == len(show["seat_ids"])
    assert await assert_seat_invariants(db_session, show["id"]) == {
        "AVAILABLE": len(show["seat_ids"])
    }


async def test_celery_task_runs_without_a_broker(
    client: AsyncClient, show: dict, users: list[dict], db_session: AsyncSession, monkeypatch
):
    held = await place_hold(client, users[0], show["id"], show["seat_ids"][:3])
    await expire_hold(db_session, held["hold_id"])
    monkeypatch.setattr(tasks, "_database_url", lambda: settings.database_url(TEST_DB))

    # .apply() runs the task in this process (no Redis needed). It is synchronous and
    # calls asyncio.run(), which can't run inside pytest's event loop, hence the thread.
    result = await asyncio.to_thread(tasks.expire_holds.apply)
    assert result.get() == {"holds": 1, "seats": 3}
    assert await hold_status(db_session, held["hold_id"]) == "EXPIRED"


def test_beat_runs_the_cleanup_every_minute():
    entry = celery_app.conf.beat_schedule["expire-holds"]
    assert entry["task"] == tasks.expire_holds.name
    assert entry["schedule"] == 60.0
    assert entry["task"] in celery_app.tasks
