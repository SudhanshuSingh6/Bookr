"""Refresh-token rotation, reuse detection and logout (FR1). No HTTP here.

The rules (BUILD_PLAN "Security"):
  - login starts a new FAMILY of refresh tokens;
  - every refresh REPLACES the presented token with a new one in the same family;
  - presenting an already-replaced token again means a copy of it exists (stolen, or
    replayed), so the WHOLE family is revoked: the newest token stops working too;
  - logout revokes the family of the token it is given.

Two refreshes with the same token at the same time: the row lock makes them run one
after the other. The first rotates; the second then sees the token already replaced and
is treated as reuse, so the family is revoked and the client logs in again. That is
deliberate (the strict rule of the OAuth 2.0 Security BCP): a concurrent duplicate looks
exactly like a thief racing the owner, and a "grace window" that let it through would
reopen the replay gap. Exactly one of the two ever gets a token, so the chain never forks.

Access tokens stay stateless: after logout, one already issued keeps working until it
expires (30 min at most). Logout ends the ability to get new ones.
"""

import uuid
from datetime import timedelta

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    invalid_token,
)
from app.core.tx import run_tx
from app.models.auth import RefreshToken
from app.schemas.auth import TokenOut


async def issue(
    session: AsyncSession,
    user_id: int,
    family_id: uuid.UUID | None = None,
    jti: uuid.UUID | None = None,
) -> TokenOut:
    """Create an access token and a new refresh token (a new family unless one is given).
    The caller commits. The refresh deadline is set on the database clock (ADR 003)."""
    jti = jti or uuid.uuid4()
    ttl = timedelta(days=get_settings().refresh_token_expire_days)
    expires_at = await session.scalar(
        insert(RefreshToken)
        .values(
            jti=jti,
            user_id=user_id,
            family_id=family_id or uuid.uuid4(),
            expires_at=func.clock_timestamp() + ttl,
        )
        .returning(RefreshToken.expires_at)
    )
    access, expires_in = create_access_token(user_id)
    return TokenOut(
        access_token=access,
        expires_in=expires_in,
        refresh_token=create_refresh_token(user_id, jti, expires_at),
    )


async def login(session: AsyncSession, user_id: int) -> TokenOut:
    return await run_tx(session, lambda: issue(session, user_id))


async def _lock(session: AsyncSession, token: str):
    """Verify the JWT, then lock its row. Returns (row, still_in_date) or raises 401.
    A token whose row is missing, or names a different user, is simply invalid."""
    user_id, jti = decode_refresh_token(token)
    found = (
        await session.execute(
            select(RefreshToken, RefreshToken.expires_at > func.clock_timestamp())
            .where(RefreshToken.jti == jti)
            .with_for_update()
        )
    ).first()
    if found is None or found[0].user_id != user_id:
        raise invalid_token()
    return found


async def _revoke_family(session: AsyncSession, family_id: uuid.UUID) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=func.clock_timestamp())
    )


async def refresh(session: AsyncSession, token: str) -> TokenOut:
    async def tx() -> TokenOut | None:
        row, in_date = await _lock(session, token)
        if row.revoked_at is not None or not in_date:
            raise invalid_token()
        if row.replaced_by is not None:
            # Reuse. Revoke the family and COMMIT that (return, don't raise: raising here
            # would roll the revocation back). The 401 is raised after the commit.
            await _revoke_family(session, row.family_id)
            return None
        # Rotate: the next token in the same family, and mark this one used.
        next_jti = uuid.uuid4()
        out = await issue(session, row.user_id, row.family_id, next_jti)
        row.replaced_by = next_jti
        return out

    out = await run_tx(session, tx)
    if out is None:
        raise invalid_token()
    return out


async def logout(session: AsyncSession, user_id: int, token: str) -> None:
    """Revoke the family of `token`. Idempotent: an already-revoked family is fine.
    Another user's refresh token is rejected like an invalid one (no hint it exists)."""

    async def tx() -> None:
        row, _ = await _lock(session, token)
        if row.user_id != user_id:
            raise invalid_token()
        await _revoke_family(session, row.family_id)

    await run_tx(session, tx)
