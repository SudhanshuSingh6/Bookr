"""Sub-phase 3.1: refresh tokens (rotation, reuse detection) and logout (FR1)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.auth import RefreshToken
from tests.conftest import MakeUser

PASSWORD = "password123"


async def login(client: AsyncClient, email: str) -> dict:
    resp = await client.post("/auth/login", data={"username": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def refresh(client: AsyncClient, token: str):
    return await client.post("/auth/refresh", json={"refresh_token": token})


async def logout(client: AsyncClient, access: str, token: str):
    return await client.post(
        "/auth/logout",
        json={"refresh_token": token},
        headers={"Authorization": f"Bearer {access}"},
    )


def jti_of(token: str) -> uuid.UUID:
    return uuid.UUID(jwt.decode(token, options={"verify_signature": False})["jti"])


def assert_401(resp) -> None:
    assert resp.status_code == 401, resp.text
    assert resp.json()["error"]["code"] == "INVALID_TOKEN"


async def test_refresh_rotates(client: AsyncClient, make_user: MakeUser, db_session: AsyncSession):
    user = await make_user()
    first = await login(client, user.email)

    resp = await refresh(client, first["refresh_token"])
    assert resp.status_code == 200
    second = resp.json()
    assert second["refresh_token"] != first["refresh_token"]

    me = await client.get("/me", headers={"Authorization": f"Bearer {second['access_token']}"})
    assert me.json()["id"] == user.id

    # The old row now points at its replacement, in the same family.
    old = await db_session.get(RefreshToken, jti_of(first["refresh_token"]))
    new = await db_session.get(RefreshToken, jti_of(second["refresh_token"]))
    assert old.replaced_by == new.jti
    assert old.family_id == new.family_id
    assert new.replaced_by is None and new.revoked_at is None


async def test_reuse_revokes_the_whole_family(client: AsyncClient, make_user: MakeUser):
    user = await make_user()
    a = (await login(client, user.email))["refresh_token"]
    other_device = (await login(client, user.email))["refresh_token"]  # a separate family
    b = (await refresh(client, a)).json()["refresh_token"]
    c = (await refresh(client, b)).json()["refresh_token"]

    assert_401(await refresh(client, a))  # a was already used: reuse detected
    assert_401(await refresh(client, c))  # ...so even the newest token is now dead

    # Only that family: the user's other login keeps working.
    assert (await refresh(client, other_device)).status_code == 200


async def test_concurrent_refreshes_exactly_one_wins(
    client: AsyncClient, make_user: MakeUser, db_session: AsyncSession
):
    user = await make_user()
    for _ in range(5):
        token = (await login(client, user.email))["refresh_token"]
        results = await asyncio.gather(refresh(client, token), refresh(client, token))
        assert sorted(r.status_code for r in results) == [200, 401]

        # The chain never forked: the token was replaced once, by one new row, and the
        # loser's reuse detection then revoked the family (the strict rule, see tokens.py).
        family = jti_of(token)
        fam_id = (await db_session.get(RefreshToken, family)).family_id
        db_session.expire_all()
        rows = (
            await db_session.scalars(select(RefreshToken).where(RefreshToken.family_id == fam_id))
        ).all()
        assert len(rows) == 2
        assert all(r.revoked_at is not None for r in rows)
        winner = next(r for r in results if r.status_code == 200).json()["refresh_token"]
        assert_401(await refresh(client, winner))


async def test_expired_refresh_token_is_401(
    client: AsyncClient, make_user: MakeUser, db_session: AsyncSession
):
    user = await make_user()
    token = (await login(client, user.email))["refresh_token"]
    # The database row is what decides: move its deadline into the past (DB clock).
    await db_session.execute(
        update(RefreshToken)
        .where(RefreshToken.jti == jti_of(token))
        .values(expires_at=func.clock_timestamp() - timedelta(seconds=1))
    )
    await db_session.commit()
    assert_401(await refresh(client, token))


def _refresh_jwt(user_id: int, jti: str, *, key=None, alg="HS256", **claims) -> str:
    now = datetime.now(UTC)
    payload = {"sub": str(user_id), "jti": jti, "type": "refresh", "iat": now}
    payload["exp"] = now + timedelta(days=1)
    payload.update(claims)
    return jwt.encode(payload, key if key is not None else get_settings().jwt_secret, alg)


@pytest.mark.parametrize(
    "forge",
    [
        pytest.param(
            lambda uid, jti: _refresh_jwt(uid, jti, exp=datetime.now(UTC) - timedelta(seconds=1)),
            id="expired-exp-claim",
        ),
        pytest.param(lambda uid, jti: _refresh_jwt(uid, jti)[:-2] + "xx", id="tampered"),
        pytest.param(lambda uid, jti: _refresh_jwt(uid, jti, key="x" * 40), id="wrong-secret"),
        pytest.param(lambda uid, jti: _refresh_jwt(uid, jti, key="", alg="none"), id="alg-none"),
        pytest.param(lambda uid, jti: _refresh_jwt(uid + 1, jti), id="other-user-in-sub"),
        pytest.param(lambda uid, jti: _refresh_jwt(uid, "not-a-uuid"), id="bad-jti"),
        pytest.param(lambda uid, jti: _refresh_jwt(uid, str(uuid.uuid4())), id="unknown-jti"),
    ],
)
async def test_bad_refresh_tokens_are_401(client: AsyncClient, make_user: MakeUser, forge):
    user = await make_user()
    real = (await login(client, user.email))["refresh_token"]
    assert_401(await refresh(client, forge(user.id, str(jti_of(real)))))
    # None of these attempts used up the real token.
    assert (await refresh(client, real)).status_code == 200


async def test_access_token_is_not_a_refresh_token(client: AsyncClient, make_user: MakeUser):
    user = await make_user()
    tokens = await login(client, user.email)
    assert_401(await refresh(client, tokens["access_token"]))
    assert_401(await logout(client, tokens["access_token"], tokens["access_token"]))


async def test_logout_revokes(client: AsyncClient, make_user: MakeUser):
    user = await make_user()
    tokens = await login(client, user.email)
    other_device = (await login(client, user.email))["refresh_token"]

    assert (
        await logout(client, tokens["access_token"], tokens["refresh_token"])
    ).status_code == 204
    assert_401(await refresh(client, tokens["refresh_token"]))
    # Idempotent: logging out again is fine.
    assert (
        await logout(client, tokens["access_token"], tokens["refresh_token"])
    ).status_code == 204
    # Other sessions are unaffected.
    assert (await refresh(client, other_device)).status_code == 200


async def test_logout_revokes_tokens_issued_after_rotation(
    client: AsyncClient, make_user: MakeUser
):
    user = await make_user()
    first = await login(client, user.email)
    second = (await refresh(client, first["refresh_token"])).json()
    # Logging out with the newest token kills the family; logging out with an old one
    # (already replaced) does too: either way the session is over.
    assert (await logout(client, second["access_token"], first["refresh_token"])).status_code == 204
    assert_401(await refresh(client, second["refresh_token"]))


async def test_logout_needs_an_access_token(client: AsyncClient, make_user: MakeUser):
    user = await make_user()
    tokens = await login(client, user.email)
    resp = await client.post("/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert resp.status_code == 401
    assert (await refresh(client, tokens["refresh_token"])).status_code == 200


async def test_cannot_log_out_another_users_session(client: AsyncClient, make_user: MakeUser):
    alice, bob = await make_user(), await make_user()
    a = await login(client, alice.email)
    b = await login(client, bob.email)
    assert_401(await logout(client, a["access_token"], b["refresh_token"]))
    assert (await refresh(client, b["refresh_token"])).status_code == 200
