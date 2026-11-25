"""Sub-phase 2.2: seat holds and release (FR8)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.tx import run_tx
from app.models.booking import Hold
from app.models.show import Show, ShowSeat
from app.services import holds as holds_svc
from tests.conftest import MakeUser, auth_headers
from tests.factories import call, expire_hold, make_bookable_show, place_hold


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    return await make_bookable_show(client, admin, db_session)


@pytest.fixture
async def alice(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


@pytest.fixture
async def bob(make_user: MakeUser) -> dict:
    return auth_headers(await make_user())


async def seat_states(db: AsyncSession, show_id: int) -> dict[int, tuple[str, uuid.UUID | None]]:
    db.expire_all()  # read fresh rows, not this session's cached ones
    rows = await db.execute(
        select(ShowSeat.seat_id, ShowSeat.status, ShowSeat.hold_id).where(
            ShowSeat.show_id == show_id
        )
    )
    return {seat_id: (status, hold_id) for seat_id, status, hold_id in rows}


async def hold_status(db: AsyncSession, hold_id: str) -> str:
    db.expire_all()
    return await db.scalar(select(Hold.status).where(Hold.id == uuid.UUID(hold_id)))


def code(err: dict) -> str:
    return err["error"]["code"]


# --- Holding ---------------------------------------------------------------------------------


async def test_hold_seats(client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession):
    a, b, *_ = show["seat_ids"]
    hold = await place_hold(client, alice, show["id"], [b, a])  # any order in, sorted out
    assert hold["seat_ids"] == [a, b] and hold["show_id"] == show["id"]

    left = datetime.fromisoformat(hold["expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=4) < left <= timedelta(minutes=5)

    states = await seat_states(db_session, show["id"])
    assert states[a] == states[b] == ("HELD", uuid.UUID(hold["hold_id"]))
    page = (await client.get(f"/shows/{show['id']}/seats")).json()
    assert page["counts"]["HELD"] == 2


@pytest.mark.parametrize(
    "pick", [lambda ids: [], lambda ids: list(range(1, 12)), lambda ids: [ids[0], ids[0]]]
)
async def test_bad_seat_lists_are_invalid_seats(client: AsyncClient, show: dict, alice: dict, pick):
    err = await place_hold(client, alice, show["id"], pick(show["seat_ids"]), 422)
    assert code(err) == "INVALID_SEATS"


async def test_seat_not_in_show_is_422_not_409(
    client: AsyncClient, admin: dict, show: dict, alice: dict, db_session: AsyncSession
):
    """Acceptance: a seat id that isn't part of the show → 422 INVALID_SEATS, not 409."""
    other = await make_bookable_show(client, admin, db_session)  # a different screen
    foreign, missing = other["seat_ids"][0], 999_999
    err = await place_hold(client, alice, show["id"], [show["seat_ids"][0], foreign, missing], 422)
    assert code(err) == "INVALID_SEATS"
    assert err["error"]["details"]["unknown_seat_ids"] == sorted([foreign, missing])
    # Nothing was held, not even the valid seat.
    assert {s for s, _ in (await seat_states(db_session, show["id"])).values()} == {"AVAILABLE"}


async def test_all_or_none(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    a, b, c, *_ = show["seat_ids"]
    await place_hold(client, alice, show["id"], [b])
    err = await place_hold(client, bob, show["id"], [a, b, c], 409)
    assert code(err) == "SEAT_UNAVAILABLE"
    assert err["error"]["details"]["unavailable_seat_ids"] == [b]

    states = await seat_states(db_session, show["id"])
    assert states[a][0] == states[c][0] == "AVAILABLE"  # B got nothing
    holds = await db_session.scalar(select(func.count()).select_from(Hold))
    assert holds == 1  # B's hold row was rolled back too


async def test_one_active_hold_per_show(
    client: AsyncClient, admin: dict, show: dict, alice: dict, db_session: AsyncSession
):
    a, b, *_ = show["seat_ids"]
    await place_hold(client, alice, show["id"], [a])
    err = await place_hold(client, alice, show["id"], [b], 409)
    assert code(err) == "HOLD_EXISTS"

    other = await make_bookable_show(client, admin, db_session)
    await place_hold(client, alice, other["id"], other["seat_ids"][:1])  # another show is fine


async def test_show_started(client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession):
    past = datetime.now(UTC) - timedelta(minutes=10)
    await db_session.execute(
        update(Show)
        .where(Show.id == show["id"])
        .values(start_time=past, end_time=past + timedelta(hours=2))
    )
    await db_session.commit()
    err = await place_hold(client, alice, show["id"], show["seat_ids"][:1], 409)
    assert code(err) == "SHOW_STARTED"


async def test_unknown_show_and_auth(client: AsyncClient, show: dict, alice: dict):
    assert code(await place_hold(client, alice, 999_999, [1], 404)) == "NOT_FOUND"
    resp = await client.post(f"/shows/{show['id']}/holds", json={"seat_ids": [1]})
    assert resp.status_code == 401
    assert (await client.delete(f"/holds/{uuid.uuid4()}")).status_code == 401


# --- Expired holds -------------------------------------------------------------------------


async def test_expired_hold_owner_can_hold_again_straight_away(
    client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession
):
    """Acceptance: a user whose hold expired (before any cleanup job) can hold again."""
    a, b, *_ = show["seat_ids"]
    old = await place_hold(client, alice, show["id"], [a])
    await expire_hold(db_session, old["hold_id"])

    new = await place_hold(client, alice, show["id"], [a, b])  # no HOLD_EXISTS
    assert await hold_status(db_session, old["hold_id"]) == "EXPIRED"
    states = await seat_states(db_session, show["id"])
    assert states[a] == states[b] == ("HELD", uuid.UUID(new["hold_id"]))


async def test_takeover_and_late_release_leave_new_owner_alone(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    a, b, *_ = show["seat_ids"]
    old = await place_hold(client, alice, show["id"], [a, b])
    await expire_hold(db_session, old["hold_id"])

    taken = await place_hold(client, bob, show["id"], [a, b])  # expired seats count as free
    # Alice's hold is still ACTIVE (nothing cleaned it up), so she may release it...
    await call(client, alice, "DELETE", f"/holds/{old['hold_id']}", status=204)
    # ...but the release frees only seats her hold still owns: none. Bob keeps both.
    states = await seat_states(db_session, show["id"])
    assert states[a] == states[b] == ("HELD", uuid.UUID(taken["hold_id"]))


# --- Release -------------------------------------------------------------------------------


async def test_release(
    client: AsyncClient, show: dict, alice: dict, bob: dict, db_session: AsyncSession
):
    a, *_ = show["seat_ids"]
    hold = await place_hold(client, alice, show["id"], [a])
    url = f"/holds/{hold['hold_id']}"

    # Someone else's hold is indistinguishable from a missing one.
    assert code(await call(client, bob, "DELETE", url, status=404)) == "NOT_FOUND"
    await call(client, alice, "DELETE", url, status=204)
    assert (await seat_states(db_session, show["id"]))[a] == ("AVAILABLE", None)
    assert await hold_status(db_session, hold["hold_id"]) == "RELEASED"

    assert code(await call(client, alice, "DELETE", url, status=409)) == "HOLD_NOT_ACTIVE"
    unknown = f"/holds/{uuid.uuid4()}"
    assert code(await call(client, alice, "DELETE", unknown, status=404)) == "NOT_FOUND"
    # Released seats can be held again at once.
    await place_hold(client, bob, show["id"], [a])


# --- Concurrency -----------------------------------------------------------------------------


async def test_100_simultaneous_holds_on_one_seat(
    client: AsyncClient, show: dict, make_user: MakeUser, db_session: AsyncSession
):
    """Acceptance: 100 users, one seat, all at once → exactly one hold succeeds.
    Each request runs on its own DB session; the test pool (20 connections, no overflow)
    makes the rest queue for a connection rather than fail."""
    users = [auth_headers(await make_user()) for _ in range(100)]

    for seat in show["seat_ids"][:3]:  # three rounds, a fresh seat each time

        async def attempt(headers: dict, seat: int = seat):
            return await client.post(
                f"/shows/{show['id']}/holds", json={"seat_ids": [seat]}, headers=headers
            )

        responses = await asyncio.gather(*(attempt(h) for h in users))
        statuses = sorted(r.status_code for r in responses)
        assert statuses == [201] + [409] * 99, statuses
        assert {r.json()["error"]["code"] for r in responses if r.status_code == 409} == {
            "SEAT_UNAVAILABLE"
        }
        active = await db_session.scalar(
            select(func.count()).select_from(Hold).where(Hold.status == "ACTIVE")
        )
        assert active == 1
        # Release the winner so every user may hold again next round (one hold per show).
        winner = next(r for r in responses if r.status_code == 201)
        owner = users[responses.index(winner)]
        await call(client, owner, "DELETE", f"/holds/{winner.json()['hold_id']}", status=204)


# --- Transaction retry safety net ----------------------------------------------------------


class FakePgError(Exception):
    def __init__(self, sqlstate: str):
        self.sqlstate = sqlstate


def pg_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("SELECT 1", {}, FakePgError(sqlstate))


async def test_run_tx_retries_once_then_try_again(db_session: AsyncSession):
    calls = 0

    def failing(times: int, sqlstate: str = "40P01"):
        async def fn():
            nonlocal calls
            calls += 1
            if calls <= times:
                raise pg_error(sqlstate)
            return "ok"

        return fn

    assert await run_tx(db_session, failing(1)) == "ok"  # deadlock once → retried, works
    assert calls == 2

    calls = 0
    with pytest.raises(AppError) as exc:
        await run_tx(db_session, failing(2, "55P03"))  # lock timeout twice → give up
    assert (exc.value.status, exc.value.code) == (503, "TRY_AGAIN")
    assert calls == 2

    calls = 0
    with pytest.raises(DBAPIError):  # not a transient error: no retry, raised as is
        await run_tx(db_session, failing(1, "22P02"))
    assert calls == 1


async def test_hold_survives_one_deadlock(
    client: AsyncClient, show: dict, alice: dict, monkeypatch: pytest.MonkeyPatch
):
    real = holds_svc._check_show_not_started
    calls = 0

    async def deadlock_once(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise pg_error("40P01")
        return await real(*args)

    monkeypatch.setattr(holds_svc, "_check_show_not_started", deadlock_once)
    await place_hold(client, alice, show["id"], show["seat_ids"][:1])  # 201 on the retry
    assert calls == 2
