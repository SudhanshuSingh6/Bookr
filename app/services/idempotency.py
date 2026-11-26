"""Idempotency keys for POST /bookings (ADR 004).

A client sends `Idempotency-Key: <unique id>` with each booking attempt and reuses it on
retries. The server guarantees:
  - the same key + same request runs at most once; a retry gets the stored response;
  - a duplicate arriving WHILE the first is running gets 409 REQUEST_IN_PROGRESS
    (so the payment can never run twice);
  - a key left IN_PROGRESS by a crashed request is taken over after 60 s;
  - a taken-over request can never commit: its final write is FENCED by `lease_id`.

The key is CLAIMED in its own committed transaction before any work starts. That is
deliberate: the claim must be visible to a concurrent duplicate at once, not only when
the booking transaction commits.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.booking import IdempotencyKey as Key

KEY_REUSED = AppError(
    422,
    "IDEMPOTENCY_KEY_REUSED",
    "This Idempotency-Key was already used for a different request",
)
REQUEST_IN_PROGRESS = AppError(
    409, "REQUEST_IN_PROGRESS", "A request with this Idempotency-Key is still being processed"
)
# Our lease was taken over: another request now owns the key, so we must not write.
LEASE_LOST = AppError(
    409, "REQUEST_IN_PROGRESS", "This request was taken over by a retry with the same key"
)


@dataclass(frozen=True)
class Lease:
    """Permission to do the work for one key. `lease_id` is the fencing token."""

    user_id: int
    key: str
    lease_id: uuid.UUID


@dataclass(frozen=True)
class Replay:
    """The stored response of a key that is already DONE."""

    status: int
    body: dict


def request_hash(path: str, body: dict) -> str:
    """SHA-256 of the request in a canonical form (sorted keys, no spaces), so the same
    request always hashes the same and any change to it gives a different hash."""
    canonical = json.dumps({"path": path, "body": body}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _is(lease: Lease):
    return (Key.user_id == lease.user_id, Key.key == lease.key, Key.lease_id == lease.lease_id)


async def claim(session: AsyncSession, user_id: int, key: str, req_hash: str) -> Lease | Replay:
    """Claim `key` before doing any work. Returns a Lease (go ahead) or a Replay (answer
    with the stored response); raises 409 REQUEST_IN_PROGRESS or 422 KEY_REUSED."""
    takeover_after = timedelta(seconds=get_settings().idempotency_takeover_seconds)
    for _ in range(2):  # a second pass only if the row vanished between our two statements
        new_lease = uuid.uuid4()
        # 1. Try to insert the key. ON CONFLICT DO NOTHING: if it exists, nothing happens
        #    and RETURNING gives no row. Committed at once so duplicates see it.
        inserted = await session.scalar(
            insert(Key)
            .values(
                user_id=user_id,
                key=key,
                request_hash=req_hash,
                status="IN_PROGRESS",
                lease_id=new_lease,
                locked_at=func.clock_timestamp(),
            )
            .on_conflict_do_nothing()
            .returning(Key.lease_id)
        )
        await session.commit()
        if inserted is not None:
            return Lease(user_id, key, new_lease)

        # 2. The key exists. Lock its row: if its request is just finishing, we wait and
        #    then see DONE (and replay) instead of answering IN_PROGRESS.
        try:
            row = (
                await session.execute(
                    select(Key, Key.locked_at <= func.clock_timestamp() - takeover_after)
                    .where(Key.user_id == user_id, Key.key == key)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).first()
            if row is None:  # deleted after a retryable failure: claim afresh
                continue
            existing, stale = row
            if existing.request_hash != req_hash:
                raise KEY_REUSED
            if existing.status == "DONE":
                return Replay(existing.response_code, existing.response_body)
            if not stale:
                raise REQUEST_IN_PROGRESS
            # 3. IN_PROGRESS for longer than any live request can run: its request crashed.
            #    Take the key over with a NEW lease. The WHERE on the old lease makes this a
            #    compare-and-swap: two retries racing for the takeover can't both win.
            taken = await session.execute(
                update(Key)
                .where(Key.user_id == user_id, Key.key == key, Key.lease_id == existing.lease_id)
                .values(lease_id=new_lease, locked_at=func.clock_timestamp())
            )
            if taken.rowcount != 1:
                raise REQUEST_IN_PROGRESS
            return Lease(user_id, key, new_lease)
        finally:
            await session.commit()  # ends the short transaction, releasing the row lock
    raise REQUEST_IN_PROGRESS


async def finish_done(session: AsyncSession, lease: Lease, status: int, body: dict) -> None:
    """Store the final response, FENCED by the lease: only the current owner of the key
    may write it. Runs inside the caller's transaction; 0 rows means our lease was taken
    over, so the caller must roll back everything it did (raising does that)."""
    result = await session.execute(
        update(Key)
        .where(*_is(lease))
        .values(status="DONE", response_code=status, response_body=body)
    )
    if result.rowcount != 1:
        raise LEASE_LOST


async def forget(session: AsyncSession, lease: Lease) -> None:
    """Delete the key after a failure that may succeed on retry (503, crash-like errors),
    so the client can retry cleanly with the SAME key. Fenced: a key that has a new
    owner is left alone."""
    await session.execute(delete(Key).where(*_is(lease)))
    await session.commit()
