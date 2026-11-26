"""Sub-phase 2.6: every row of BUILD_PLAN "Defined outcomes" returns exactly its status and
error code, plus the failure cases (database down, Redis down, races, mixed load).

The CASES table below is ordered like the BUILD_PLAN table, and each case's pytest id is
the situation's name, so `pytest -v tests/test_outcomes.py` reads like that table.
Coupon rows and the Phase 5 Redis row are left out (they don't exist before Phase 5).
Some rows repeat tests from 2.2–2.5 on purpose: this is the one place to check them all.
"""

import asyncio
import random
import sys
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, insert, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.database import make_engine
from app.core.deps import get_db
from app.main import app
from app.models.booking import Booking, Hold, IdempotencyKey
from app.models.show import ShowSeat
from app.services import bookings as bookings_svc
from app.services.idempotency import request_hash
from tests.conftest import MakeUser, auth_headers
from tests.factories import (
    assert_seat_invariants,
    at,
    book,
    expire_hold,
    future_day,
    make_bookable_show,
    place_hold,
    set_hold_deadline,
    show_body,
    start_show_in,
)
from tests.test_holds import pg_error

# A port nothing listens on: connecting is refused at once, like a stopped database.
DEAD_DB_URL = "postgresql+asyncpg://bookr:bookr@127.0.0.1:1/bookr"
DEAD_REDIS_URL = "redis://127.0.0.1:1/0"


@dataclass
class Ctx:
    client: AsyncClient
    db: AsyncSession
    admin: dict
    show: dict
    alice: dict
    alice_id: int
    bob: dict
    monkeypatch: pytest.MonkeyPatch

    async def hold(self, headers: dict, seats: list[int]) -> str:
        return (await place_hold(self.client, headers, self.show["id"], seats))["hold_id"]

    async def booked(self, headers: dict, seats: list[int]) -> int:
        return (await book(self.client, headers, await self.hold(headers, seats))).json()["id"]

    def post(self, path: str, headers: dict, body=None, key: str | None = None):
        if key is not None:
            headers = {**headers, "Idempotency-Key": key}
        return self.client.post(path, json=body, headers=headers)

    def confirm(self, hold_id: str, key: str = "k", token: str = "tok_success"):
        body = {"hold_id": hold_id, "payment_token": token}
        return self.post("/bookings", self.alice, body, key)

    def cancel(self, headers: dict, booking_id: int):
        return self.post(f"/bookings/{booking_id}/cancel", headers)

    async def count(self, model, *where) -> int:
        self.db.expire_all()
        return await self.db.scalar(select(func.count()).select_from(model).where(*where))

    async def seat(self, seat_id: int) -> tuple:
        self.db.expire_all()
        row = await self.db.execute(
            select(ShowSeat.status, ShowSeat.hold_id).where(
                ShowSeat.show_id == self.show["id"], ShowSeat.seat_id == seat_id
            )
        )
        return tuple(row.one())


Scenario = Callable[[Ctx], Awaitable[Response]]


@dataclass
class Outcome:
    situation: str
    scenario: Scenario
    status: int
    code: str | None  # None: a success, no error body


# --- One scenario per row ---------------------------------------------------------------------
# Each sets the situation up, makes the request the row is about, asserts the side effects
# the row promises ("nothing held", "no booking created", ...) and returns the response.


async def seat_already_held(c: Ctx) -> Response:
    a, b, *_ = c.show["seat_ids"]
    await c.hold(c.alice, [a])
    resp = await c.post(f"/shows/{c.show['id']}/holds", c.bob, {"seat_ids": [a, b]})
    assert await c.seat(b) == ("AVAILABLE", None)  # nothing held, not even the free seat
    assert await c.count(Hold) == 1
    return resp


async def seat_already_booked(c: Ctx) -> Response:
    a, *_ = c.show["seat_ids"]
    await c.booked(c.alice, [a])
    return await c.post(f"/shows/{c.show['id']}/holds", c.bob, {"seat_ids": [a]})


async def hold_exists(c: Ctx) -> Response:
    a, b, *_ = c.show["seat_ids"]
    await c.hold(c.alice, [a])
    return await c.post(f"/shows/{c.show['id']}/holds", c.alice, {"seat_ids": [b]})


async def hold_expired(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:2])
    await expire_hold(c.db, hold_id)
    resp = await c.confirm(hold_id)
    assert await c.count(Booking) == 0  # no booking created
    return resp


async def seats_taken_after_expiry(c: Ctx) -> Response:
    a, b, *_ = c.show["seat_ids"]
    old = await c.hold(c.alice, [a, b])
    await expire_hold(c.db, old)
    new = await c.hold(c.bob, [a, b])
    resp = await c.confirm(old)
    assert await c.count(Booking) == 0
    assert await c.seat(a) == await c.seat(b) == ("HELD", uuid.UUID(new))  # Bob untouched
    return resp


async def hold_of_another_user(c: Ctx) -> Response:
    hold_id = await c.hold(c.bob, c.show["seat_ids"][:1])
    return await c.confirm(hold_id)  # Alice tries Bob's hold


async def same_key_same_request(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    first = await c.confirm(hold_id, key="same")
    again = await c.confirm(hold_id, key="same")
    assert again.json() == first.json() and again.headers["Idempotent-Replayed"] == "true"
    assert await c.count(Booking) == 1  # no second booking
    return again


async def same_key_different_request(c: Ctx) -> Response:
    a, b, *_ = c.show["seat_ids"]
    hold_id = await c.hold(c.alice, [a])
    await c.confirm(hold_id, key="reused")
    other = await c.hold(c.alice, [b])  # the first hold is CONFIRMED, so a new one is fine
    return await c.confirm(other, key="reused")


async def same_key_while_running(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    # The first request holds the key (claimed a moment ago) and hasn't finished yet.
    await c.db.execute(
        insert(IdempotencyKey).values(
            user_id=c.alice_id,
            key="running",
            request_hash=request_hash(
                "/bookings", {"hold_id": hold_id, "payment_token": "tok_success"}
            ),
            status="IN_PROGRESS",
            lease_id=uuid.uuid4(),
            locked_at=func.clock_timestamp(),
        )
    )
    await c.db.commit()
    resp = await c.confirm(hold_id, key="running")
    assert await c.count(Booking) == 0  # payment never ran for the duplicate
    return resp


def invalid_seats(pick: Callable[[list[int], list[int]], list[int]]) -> Scenario:
    async def scenario(c: Ctx) -> Response:
        other = await make_bookable_show(c.client, c.admin, c.db)  # a different screen
        seats = pick(c.show["seat_ids"], other["seat_ids"])
        resp = await c.post(f"/shows/{c.show['id']}/holds", c.alice, {"seat_ids": seats})
        assert await c.count(Hold) == 0
        return resp

    return scenario


async def show_started_hold(c: Ctx) -> Response:
    await start_show_in(c.db, c.show["id"], -timedelta(minutes=1))
    return await c.post(
        f"/shows/{c.show['id']}/holds", c.alice, {"seat_ids": c.show["seat_ids"][:1]}
    )


async def show_started_booking(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    await start_show_in(c.db, c.show["id"], -timedelta(minutes=1))
    return await c.confirm(hold_id)


async def payment_fails(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    resp = await c.confirm(hold_id, token="tok_fail")
    assert await c.count(Booking, Booking.status == "FAILED") == 1  # booking FAILED
    assert await c.count(Hold, Hold.status == "ACTIVE") == 1  # hold kept
    return resp


async def cancel_too_late(c: Ctx) -> Response:
    booking_id = await c.booked(c.alice, c.show["seat_ids"][:1])
    await start_show_in(c.db, c.show["id"], timedelta(hours=1))
    return await c.cancel(c.alice, booking_id)


async def already_cancelled(c: Ctx) -> Response:
    booking_id = await c.booked(c.alice, c.show["seat_ids"][:1])
    assert (await c.cancel(c.alice, booking_id)).status_code == 200
    return await c.cancel(c.alice, booking_id)


async def not_cancellable(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    failed = await c.confirm(hold_id, token="tok_fail")
    return await c.cancel(c.alice, failed.json()["error"]["details"]["booking_id"])


async def admin_moves_show_with_bookings(c: Ctx) -> Response:
    await c.booked(c.alice, c.show["seat_ids"][:1])
    deleted = await c.client.delete(f"/admin/shows/{c.show['id']}", headers=c.admin)
    assert deleted.status_code == 409 and deleted.json()["error"]["code"] == "SHOW_HAS_BOOKINGS"
    moved = show_body(c.show["movie"]["id"], c.show["screen"]["screen_id"], at(future_day(), 22))
    return await c.client.put(f"/admin/shows/{c.show['id']}", json=moved, headers=c.admin)


async def same_key_after_4xx(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    await expire_hold(c.db, hold_id)
    first = await c.confirm(hold_id, key="gone")
    again = await c.confirm(hold_id, key="gone")
    assert again.json() == first.json() and again.headers["Idempotent-Replayed"] == "true"
    return again


async def deadlock_twice(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])

    async def always_deadlock(*args, **kwargs):
        raise pg_error("40P01")

    c.monkeypatch.setattr(bookings_svc, "confirm", always_deadlock)
    resp = await c.confirm(hold_id, key="busy")
    assert await c.count(Booking) == 0  # no state changed
    assert await c.count(IdempotencyKey) == 0  # key deleted: the same key may be retried
    assert await c.seat(c.show["seat_ids"][0]) == ("HELD", uuid.UUID(hold_id))
    return resp


async def server_crash_mid_confirmation(c: Ctx) -> Response:
    hold_id = await c.hold(c.alice, c.show["seat_ids"][:1])
    # The crashed request's key: IN_PROGRESS, and older than the 60 s takeover window.
    await c.db.execute(
        insert(IdempotencyKey).values(
            user_id=c.alice_id,
            key="crashed",
            request_hash=request_hash(
                "/bookings", {"hold_id": hold_id, "payment_token": "tok_success"}
            ),
            status="IN_PROGRESS",
            lease_id=uuid.uuid4(),
            locked_at=func.clock_timestamp() - timedelta(minutes=2),
        )
    )
    await c.db.commit()
    return await c.confirm(hold_id, key="crashed")  # taken over safely → 201


async def database_unavailable(c: Ctx) -> Response:
    async with dead_database():
        resp = await c.post(
            f"/shows/{c.show['id']}/holds", c.alice, {"seat_ids": c.show["seat_ids"][:1]}
        )
    assert await c.count(Hold) == 0  # no state changed
    return resp


async def redis_unavailable(c: Ctx) -> Response:
    c.monkeypatch.setattr(get_settings(), "redis_url", DEAD_REDIS_URL)
    a, b, *_ = c.show["seat_ids"]
    booking_id = await c.booked(c.alice, [a, b])
    resp = await c.cancel(c.alice, booking_id)
    await c.booked(c.bob, [a, b])  # rebooking the freed seats works too
    assert "redis" not in sys.modules  # nothing on this path even imports a Redis client
    return resp


CASES = [
    Outcome("seat already held", seat_already_held, 409, "SEAT_UNAVAILABLE"),
    Outcome("seat already booked", seat_already_booked, 409, "SEAT_UNAVAILABLE"),
    Outcome("user already has an active hold for this show", hold_exists, 409, "HOLD_EXISTS"),
    Outcome("hold expired before confirmation", hold_expired, 410, "HOLD_EXPIRED"),
    Outcome(
        "hold's seats taken by another hold after expiry",
        seats_taken_after_expiry,
        410,
        "HOLD_EXPIRED",
    ),
    Outcome("hold belongs to another user", hold_of_another_user, 404, "NOT_FOUND"),
    Outcome("same key, same request", same_key_same_request, 201, None),
    Outcome(
        "same key, different request", same_key_different_request, 422, "IDEMPOTENCY_KEY_REUSED"
    ),
    Outcome(
        "same key while the first request is still running",
        same_key_while_running,
        409,
        "REQUEST_IN_PROGRESS",
    ),
    Outcome("invalid seats: empty", invalid_seats(lambda s, o: []), 422, "INVALID_SEATS"),
    Outcome(
        "invalid seats: more than 10",
        invalid_seats(lambda s, o: s + o[:1]),
        422,
        "INVALID_SEATS",
    ),
    Outcome(
        "invalid seats: duplicates", invalid_seats(lambda s, o: [s[0], s[0]]), 422, "INVALID_SEATS"
    ),
    Outcome(
        "invalid seats: not on this screen",
        invalid_seats(lambda s, o: [s[0], o[0]]),
        422,
        "INVALID_SEATS",
    ),
    Outcome("show already started: hold", show_started_hold, 409, "SHOW_STARTED"),
    Outcome("show already started: booking", show_started_booking, 409, "SHOW_STARTED"),
    Outcome("payment fails", payment_fails, 402, "PAYMENT_FAILED"),
    Outcome("cancel too late", cancel_too_late, 409, "CANCEL_WINDOW_CLOSED"),
    Outcome("booking already cancelled", already_cancelled, 409, "ALREADY_CANCELLED"),
    Outcome("cancel a booking that was never paid", not_cancellable, 409, "NOT_CANCELLABLE"),
    Outcome(
        "admin deletes or moves a show with bookings",
        admin_moves_show_with_bookings,
        409,
        "SHOW_HAS_BOOKINGS",
    ),
    Outcome("same key retried after a rolled-back 4xx", same_key_after_4xx, 410, "HOLD_EXPIRED"),
    Outcome("deadlock or lock timeout, twice", deadlock_twice, 503, "TRY_AGAIN"),
    Outcome("server crash mid-confirmation", server_crash_mid_confirmation, 201, None),
    Outcome("database unavailable", database_unavailable, 503, "DB_UNAVAILABLE"),
    Outcome("redis unavailable (phases 1-4)", redis_unavailable, 200, None),
]


# --- Fixtures and helpers ---------------------------------------------------------------------


@pytest.fixture
async def ctx(
    client: AsyncClient,
    admin: dict,
    db_session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> Ctx:
    alice = await make_user()
    return Ctx(
        client=client,
        db=db_session,
        admin=admin,
        show=await make_bookable_show(client, admin, db_session),
        alice=auth_headers(alice),
        alice_id=alice.id,
        bob=auth_headers(await make_user()),
        monkeypatch=monkeypatch,
    )


class dead_database:
    """Point the app's get_db at a database that refuses every connection, then restore."""

    async def __aenter__(self):
        self.engine = make_engine(DEAD_DB_URL)
        dead = async_sessionmaker(self.engine)
        self.saved = app.dependency_overrides[get_db]

        async def dead_get_db() -> AsyncIterator[AsyncSession]:
            async with dead() as session:
                yield session

        app.dependency_overrides[get_db] = dead_get_db

    async def __aexit__(self, *exc):
        app.dependency_overrides[get_db] = self.saved
        await self.engine.dispose()


# --- The table ----------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=[case.situation for case in CASES])
async def test_defined_outcome(ctx: Ctx, case: Outcome):
    resp = await case.scenario(ctx)
    assert resp.status_code == case.status, resp.text
    if case.code is None:
        assert "error" not in resp.json()
    else:
        assert resp.json()["error"]["code"] == case.code
    if resp.status_code == 503:
        assert resp.headers["Retry-After"] == "1"
    await assert_seat_invariants(ctx.db, ctx.show["id"])


def test_every_defined_code_is_covered():
    """Guard against the table drifting from the codes the services actually raise."""
    covered = {case.code for case in CASES}
    assert {
        "SEAT_UNAVAILABLE",
        "HOLD_EXISTS",
        "HOLD_EXPIRED",
        "NOT_FOUND",
        "IDEMPOTENCY_KEY_REUSED",
        "REQUEST_IN_PROGRESS",
        "INVALID_SEATS",
        "SHOW_STARTED",
        "PAYMENT_FAILED",
        "CANCEL_WINDOW_CLOSED",
        "ALREADY_CANCELLED",
        "NOT_CANCELLABLE",
        "SHOW_HAS_BOOKINGS",
        "TRY_AGAIN",
        "DB_UNAVAILABLE",
    } <= covered


# --- Database unavailable on every booking-engine endpoint -----------------------------------


async def test_database_down_is_503_everywhere(ctx: Ctx):
    hold_id = await ctx.hold(ctx.alice, ctx.show["seat_ids"][:1])
    booking_id = await ctx.booked(ctx.bob, ctx.show["seat_ids"][1:2])
    requests = [
        ("GET", f"/shows/{ctx.show['id']}/seats", None, {}),
        (
            "POST",
            f"/shows/{ctx.show['id']}/holds",
            {"seat_ids": ctx.show["seat_ids"][2:3]},
            ctx.bob,
        ),
        ("DELETE", f"/holds/{hold_id}", None, ctx.alice),
        ("POST", "/bookings", {"hold_id": hold_id}, {**ctx.alice, "Idempotency-Key": "down"}),
        ("GET", "/bookings", None, ctx.bob),
        ("POST", f"/bookings/{booking_id}/cancel", None, ctx.bob),
    ]
    async with dead_database():
        for method, path, body, headers in requests:
            resp = await ctx.client.request(method, path, json=body, headers=headers)
            assert resp.status_code == 503, f"{method} {path}: {resp.text}"
            assert resp.json()["error"]["code"] == "DB_UNAVAILABLE"
    # Back up: nothing changed while it was down.
    assert await ctx.seat(ctx.show["seat_ids"][0]) == ("HELD", uuid.UUID(hold_id))
    assert await ctx.count(Booking, Booking.status == "CONFIRMED") == 1
    assert await ctx.count(IdempotencyKey, IdempotencyKey.key == "down") == 0


async def test_connection_lost_mid_confirm_is_503(ctx: Ctx):
    """The connection drops inside the confirm transaction (DB restarted): 503, nothing
    committed, and the key is deleted so the same key can be retried."""
    hold_id = await ctx.hold(ctx.alice, ctx.show["seat_ids"][:1])
    real = bookings_svc.confirm

    async def connection_lost(*args, **kwargs):
        raise DBAPIError("SELECT 1", {}, ConnectionResetError(), connection_invalidated=True)

    ctx.monkeypatch.setattr(bookings_svc, "confirm", connection_lost)
    resp = await ctx.confirm(hold_id, key="lost")
    assert (resp.status_code, resp.json()["error"]["code"]) == (503, "DB_UNAVAILABLE")
    assert await ctx.count(Booking) == 0
    assert await ctx.count(IdempotencyKey) == 0

    ctx.monkeypatch.setattr(bookings_svc, "confirm", real)
    assert (await ctx.confirm(hold_id, key="lost")).status_code == 201


async def test_real_bugs_still_surface_as_500(ctx: Ctx):
    """The 503 handler must not hide bugs: a non-connection database error stays a 500."""
    hold_id = await ctx.hold(ctx.alice, ctx.show["seat_ids"][:1])

    async def bad_sql(*args, **kwargs):
        raise pg_error("42601")  # syntax_error: a bug, not an outage

    ctx.monkeypatch.setattr(bookings_svc, "confirm", bad_sql)
    with pytest.raises(DBAPIError):  # the test client re-raises what would be a 500
        await ctx.confirm(hold_id, key="bug")


# --- Races ------------------------------------------------------------------------------------

ROUNDS = 30


async def test_confirm_races_a_takeover_at_the_deadline(
    client: AsyncClient, admin: dict, db_session: AsyncSession, make_user: MakeUser
):
    """Acceptance: A's confirm and B's takeover of the same seats at the same moment, with
    the hold's deadline falling inside the race. Never a 500; never both; each loser gets
    a defined error; the seat state stays consistent."""
    rows = [{"row": r, "count": ROUNDS, "seat_type": "REGULAR"} for r in "AB"]  # 2 per round
    show = await make_bookable_show(client, admin, db_session, {"REGULAR": "200.00"}, rows=rows)
    seen: Counter[tuple[int, int]] = Counter()

    for n in range(ROUNDS):
        seats = show["seat_ids"][2 * n : 2 * n + 2]
        a = auth_headers(await make_user())
        b = auth_headers(await make_user())
        hold = await place_hold(client, a, show["id"], seats)
        # Move the deadline to "a few ms from now" (0–5.5 ms, varied per round: about the
        # time one request takes), so the two requests land on either side of it.
        deadline = func.clock_timestamp() + timedelta(microseconds=500 * (n % 12))
        await set_hold_deadline(db_session, uuid.UUID(hold["hold_id"]), deadline)

        confirm, takeover = await asyncio.gather(
            client.post(
                "/bookings",
                json={"hold_id": hold["hold_id"]},
                headers={**a, "Idempotency-Key": str(uuid.uuid4())},
            ),
            client.post(f"/shows/{show['id']}/holds", json={"seat_ids": seats}, headers=b),
        )
        outcome = (confirm.status_code, takeover.status_code)
        seen[outcome] += 1
        assert confirm.status_code in {201, 410, 503}, confirm.text
        assert takeover.status_code in {201, 409, 503}, takeover.text
        assert outcome != (201, 201), "both sides won: seats sold and held at once"
        if takeover.status_code == 409:
            assert takeover.json()["error"]["code"] == "SEAT_UNAVAILABLE"
        if confirm.status_code == 410:
            assert confirm.json()["error"]["code"] == "HOLD_EXPIRED"

    await assert_seat_invariants(db_session, show["id"])
    print(f"\nconfirm vs takeover outcomes over {ROUNDS} rounds: {dict(seen)}")


async def test_mixed_load_never_double_sells(
    client: AsyncClient, admin: dict, db_session: AsyncSession, make_user: MakeUser
):
    """Many users at once: overlapping holds, duplicate confirms with the same key,
    cancellations while others try to grab the freed seats. Every response is a defined
    one, and afterwards the seat state is consistent: no seat sold twice."""
    rng = random.Random(2026)  # fixed seed: a failure is reproducible
    allowed = {
        "hold": {201: None, 409: {"SEAT_UNAVAILABLE"}, 503: {"TRY_AGAIN"}},
        "book": {
            201: None,
            409: {"REQUEST_IN_PROGRESS"},
            410: {"HOLD_EXPIRED"},
            503: {"TRY_AGAIN"},
        },
        "cancel": {200: None, 409: {"ALREADY_CANCELLED"}, 503: {"TRY_AGAIN"}},
    }
    tally: Counter[str] = Counter()

    def check(kind: str, resp: Response) -> None:
        assert resp.status_code in allowed[kind], f"{kind}: {resp.status_code} {resp.text}"
        codes = allowed[kind][resp.status_code]
        if codes is not None:
            assert resp.json()["error"]["code"] in codes, f"{kind}: {resp.text}"
        tally[f"{kind} {resp.status_code}"] += 1

    for _ in range(3):  # three rounds, a fresh show each
        show = await make_bookable_show(client, admin, db_session)
        seat_ids = show["seat_ids"]
        users = [auth_headers(await make_user()) for _ in range(40)]

        async def flow(
            headers: dict, then_cancel: bool, seats: list[int], show: dict = show
        ) -> None:
            resp = await client.post(
                f"/shows/{show['id']}/holds", json={"seat_ids": seats}, headers=headers
            )
            check("hold", resp)
            if resp.status_code != 201:
                return
            key = str(uuid.uuid4())
            body = {"hold_id": resp.json()["hold_id"]}
            dupes = await asyncio.gather(  # the same request sent twice at once (a retry)
                *(
                    client.post("/bookings", json=body, headers={**headers, "Idempotency-Key": key})
                    for _ in range(2)
                )
            )
            for d in dupes:
                check("book", d)
            won = [d for d in dupes if d.status_code == 201]
            assert len({d.json()["id"] for d in won}) <= 1  # one booking per key
            if won and then_cancel:
                check(
                    "cancel",
                    await client.post(f"/bookings/{won[0].json()['id']}/cancel", headers=headers),
                )

        await asyncio.gather(
            *(
                flow(h, then_cancel=i % 2 == 0, seats=rng.sample(seat_ids, rng.randint(1, 3)))
                for i, h in enumerate(users)
            )
        )
        await assert_seat_invariants(db_session, show["id"])
        # Every live hold is tied to exactly one CONFIRMED booking at most.
        db_session.expire_all()
        per_hold = await db_session.execute(
            select(Booking.hold_id, func.count())
            .where(Booking.show_id == show["id"], Booking.status.in_(["CONFIRMED", "CANCELLED"]))
            .group_by(Booking.hold_id)
        )
        assert all(n == 1 for _, n in per_hold), "a hold was paid for twice"

    print(f"\nmixed load: {dict(sorted(tally.items()))}")
