"""Sub-phase 2.4: Idempotency-Key on POST /bookings (ADR 004)."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.booking import Booking, Hold, IdempotencyKey
from app.models.show import Show, ShowSeat
from app.services import bookings as bookings_svc
from app.services import payments
from app.services.idempotency import request_hash
from tests.conftest import MakeUser, auth_headers
from tests.factories import book, expire_hold, make_bookable_show, place_hold
from tests.test_holds import pg_error


@pytest.fixture
async def show(client: AsyncClient, admin: dict, db_session: AsyncSession) -> dict:
    return await make_bookable_show(client, admin, db_session)


@pytest.fixture
async def alice(make_user: MakeUser) -> dict:
    user = await make_user()
    return {"headers": auth_headers(user), "id": user.id}


class PaymentRecorder(list):
    """Records each real payment attempt; `delay` slows payments down (seconds)."""

    delay: float = 0


@pytest.fixture
def payment_calls(monkeypatch: pytest.MonkeyPatch) -> PaymentRecorder:
    calls = PaymentRecorder()
    real = payments.charge

    async def counted(amount, token):
        calls.append(token)
        if calls.delay:
            await asyncio.sleep(calls.delay)
        return await real(amount, token)

    monkeypatch.setattr(payments, "charge", counted)
    return calls


def code(resp) -> str:
    return resp.json()["error"]["code"]


def replayed(resp) -> bool:
    return resp.headers.get("Idempotent-Replayed") == "true"


async def bookings(db: AsyncSession, *where) -> list[Booking]:
    db.expire_all()
    return list(await db.scalars(select(Booking).where(*where).order_by(Booking.id)))


async def key_row(db: AsyncSession, user_id: int, key: str) -> IdempotencyKey | None:
    db.expire_all()
    return await db.scalar(
        select(IdempotencyKey).where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
    )


def body_hash(hold_id: str, token: str = "tok_success") -> str:
    return request_hash("/bookings", {"hold_id": hold_id, "payment_token": token})


# --- Replays --------------------------------------------------------------------------------


async def test_same_key_replays_the_booking(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    payment_calls: PaymentRecorder,
):
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:2])
    first = await book(client, alice["headers"], hold["hold_id"], key="k-1")
    again = await book(client, alice["headers"], hold["hold_id"], key="k-1")  # 201, not 409

    assert again.json() == first.json()
    assert not replayed(first) and replayed(again)
    assert len(payment_calls) == 1  # paid once
    assert len(await bookings(db_session)) == 1


async def test_payment_failure_replay_then_new_key(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    payment_calls: PaymentRecorder,
):
    """Acceptance: 402 → replaying the same key returns the stored 402 → a retry with a
    new key on the same hold succeeds."""
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:1])
    h = hold["hold_id"]
    first = await book(client, alice["headers"], h, key="pay-1", token="tok_fail", status=402)
    again = await book(client, alice["headers"], h, key="pay-1", token="tok_fail", status=402)
    assert again.json() == first.json() and replayed(again)
    assert len(payment_calls) == 1  # the replay did not try to charge again

    ok = await book(client, alice["headers"], h, key="pay-2")  # new key = new attempt
    assert ok.json()["status"] == "CONFIRMED"
    assert [b.status for b in await bookings(db_session)] == ["FAILED", "CONFIRMED"]


async def test_final_errors_replay_at_once(
    client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession
):
    """Acceptance: a 410 or 409, retried with the same key, replays the same error at
    once (never REQUEST_IN_PROGRESS)."""
    a, b, *_ = show["seat_ids"]
    expired = await place_hold(client, alice["headers"], show["id"], [a])
    await expire_hold(db_session, expired["hold_id"])
    for _ in range(2):
        resp = await book(client, alice["headers"], expired["hold_id"], key="gone", status=410)
        assert code(resp) == "HOLD_EXPIRED"
    assert replayed(resp)

    live = await place_hold(client, alice["headers"], show["id"], [b])  # cleans up the old one
    await db_session.execute(
        update(Show)
        .where(Show.id == show["id"])
        .values(
            start_time=func.now() - timedelta(minutes=1), end_time=func.now() + timedelta(hours=2)
        )
    )
    await db_session.commit()
    for _ in range(2):
        resp = await book(client, alice["headers"], live["hold_id"], key="late", status=409)
        assert code(resp) == "SHOW_STARTED"
    assert replayed(resp)


async def test_key_reused_for_a_different_request(client: AsyncClient, show: dict, alice: dict):
    a, *_ = show["seat_ids"]
    hold = await place_hold(client, alice["headers"], show["id"], [a])
    await book(client, alice["headers"], hold["hold_id"], key="same")
    resp = await book(client, alice["headers"], str(uuid.uuid4()), key="same", status=422)
    assert code(resp) == "IDEMPOTENCY_KEY_REUSED"


async def test_keys_are_per_user(client: AsyncClient, show: dict, alice: dict, make_user: MakeUser):
    """The same key string from two users is two different keys."""
    bob = auth_headers(await make_user())
    a, b, *_ = show["seat_ids"]
    h1 = await place_hold(client, alice["headers"], show["id"], [a])
    h2 = await place_hold(client, bob, show["id"], [b])
    await book(client, alice["headers"], h1["hold_id"], key="shared")
    resp = await book(client, bob, h2["hold_id"], key="shared")
    assert not replayed(resp)


async def test_key_header_is_required(client: AsyncClient, show: dict, alice: dict):
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:1])
    resp = await client.post(
        "/bookings", json={"hold_id": hold["hold_id"]}, headers=alice["headers"]
    )
    assert resp.status_code == 422


# --- Concurrency, crashes and fencing --------------------------------------------------------


async def test_concurrent_duplicates_pay_once(
    client: AsyncClient,
    admin: dict,
    alice: dict,
    db_session: AsyncSession,
    payment_calls: PaymentRecorder,
):
    """Acceptance: two concurrent POST /bookings with the same key → exactly one booking
    and one payment; the other gets the replayed response or 409 REQUEST_IN_PROGRESS."""
    payment_calls.delay = 0.2  # keep the first request busy while the second lands
    for round_no in range(5):
        show = await make_bookable_show(client, admin, db_session)
        hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:2])
        key = f"race-{round_no}"
        payment_calls.clear()

        async def attempt(hold_id: str = hold["hold_id"], key: str = key):
            return await client.post(
                "/bookings",
                json={"hold_id": hold_id},
                headers={**alice["headers"], "Idempotency-Key": key},
            )

        r1, r2 = await asyncio.gather(attempt(), attempt())
        winners = [r for r in (r1, r2) if r.status_code == 201 and not replayed(r)]
        assert len(winners) == 1, (r1.text, r2.text)
        other = r2 if winners[0] is r1 else r1
        assert (other.status_code == 409 and code(other) == "REQUEST_IN_PROGRESS") or (
            other.status_code == 201 and replayed(other) and other.json() == winners[0].json()
        )
        assert len(payment_calls) == 1
        live = await bookings(db_session, Booking.show_id == show["id"])
        assert [b.status for b in live] == ["CONFIRMED"]


async def test_crashed_request_is_taken_over_after_the_window(
    client: AsyncClient, show: dict, alice: dict, db_session: AsyncSession
):
    """A key left IN_PROGRESS by a crashed process: a retry waits out the window, then
    takes the key over with a new lease and does the work."""
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:1])
    crashed_lease = uuid.uuid4()

    async def leave_key(age: timedelta):
        await db_session.execute(
            insert(IdempotencyKey).values(
                user_id=alice["id"],
                key="crash",
                request_hash=body_hash(hold["hold_id"]),
                status="IN_PROGRESS",
                lease_id=crashed_lease,
                locked_at=func.clock_timestamp() - age,
            )
        )
        await db_session.commit()

    await leave_key(timedelta(seconds=10))  # recent: its request might still be running
    resp = await book(client, alice["headers"], hold["hold_id"], key="crash", status=409)
    assert code(resp) == "REQUEST_IN_PROGRESS"

    await db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == "crash")
        .values(locked_at=func.clock_timestamp() - timedelta(minutes=2))
    )
    await db_session.commit()
    await book(client, alice["headers"], hold["hold_id"], key="crash")  # 201: taken over
    row = await key_row(db_session, alice["id"], "crash")
    assert row.status == "DONE" and row.lease_id != crashed_lease


async def test_lease_fencing(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    """Acceptance: a takeover (new lease_id) while the original request is mid-transaction
    → the original rolls back; exactly one booking exists."""
    a, b, *_ = show["seat_ids"]
    hold = await place_hold(client, alice["headers"], show["id"], [a, b])
    real = payments.charge
    taken_over = False

    async def charge_then_lose_lease(amount, token):
        # While the original request is inside its confirm transaction, simulate another
        # request taking the key over (as if this one had been presumed crashed).
        nonlocal taken_over
        if not taken_over:
            taken_over = True
            async with session_factory() as other:
                await other.execute(
                    update(IdempotencyKey)
                    .where(IdempotencyKey.key == "fenced")
                    .values(lease_id=uuid.uuid4())
                )
                await other.commit()
        return await real(amount, token)

    monkeypatch.setattr(payments, "charge", charge_then_lose_lease)
    resp = await book(client, alice["headers"], hold["hold_id"], key="fenced", status=409)
    assert code(resp) == "REQUEST_IN_PROGRESS"

    # The original's booking was rolled back entirely by the fenced write.
    assert await bookings(db_session) == []
    db_session.expire_all()
    assert await db_session.scalar(select(Hold.status)) == "ACTIVE"
    statuses = await db_session.scalars(select(ShowSeat.status).where(ShowSeat.seat_id.in_([a, b])))
    assert set(statuses) == {"HELD"}

    # The key's new owner "crashes" too; once the window passes, a retry completes it.
    await db_session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == "fenced")
        .values(locked_at=func.clock_timestamp() - timedelta(minutes=2))
    )
    await db_session.commit()
    await book(client, alice["headers"], hold["hold_id"], key="fenced")
    assert [b.status for b in await bookings(db_session)] == ["CONFIRMED"]


async def test_retryable_error_frees_the_key(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """Deadlock on both attempts → 503 TRY_AGAIN and the key is deleted, so the client
    can simply retry with the same key."""
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:1])
    real = bookings_svc.confirm

    async def always_deadlock(*args, **kwargs):
        raise pg_error("40P01")

    monkeypatch.setattr(bookings_svc, "confirm", always_deadlock)
    resp = await book(client, alice["headers"], hold["hold_id"], key="busy", status=503)
    assert code(resp) == "TRY_AGAIN"
    assert await key_row(db_session, alice["id"], "busy") is None
    assert await bookings(db_session) == []

    monkeypatch.setattr(bookings_svc, "confirm", real)
    await book(client, alice["headers"], hold["hold_id"], key="busy")  # same key works now


async def test_deadline_frees_the_key(
    client: AsyncClient,
    show: dict,
    alice: dict,
    db_session: AsyncSession,
    payment_calls: PaymentRecorder,
    monkeypatch: pytest.MonkeyPatch,
):
    """A request that overruns its deadline is abandoned (rolled back), answers 503 and
    frees the key, well before anyone could take the key over."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "booking_deadline_seconds", 0.1)
    payment_calls.delay = 1.0
    hold = await place_hold(client, alice["headers"], show["id"], show["seat_ids"][:1])
    resp = await book(client, alice["headers"], hold["hold_id"], key="slow", status=503)
    assert code(resp) == "TRY_AGAIN"
    assert await key_row(db_session, alice["id"], "slow") is None
    assert await bookings(db_session) == []
