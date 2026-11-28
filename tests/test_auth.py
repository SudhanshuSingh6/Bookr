"""Sub-phase 1.3: registration, login, tokens and roles (FR1 without refresh, FR2)."""

from datetime import UTC, datetime, timedelta

import jwt
import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.core.deps import require_admin
from app.core.errors import AppError
from tests.conftest import MakeUser, auth_headers

REGISTER = {"name": "Asha", "email": "Asha@Example.com", "password": "correct-horse"}


async def register(client: AsyncClient, **overrides) -> dict:
    resp = await client.post("/auth/register", json={**REGISTER, **overrides})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def login(client: AsyncClient, email: str, password: str):
    # OAuth2 password form: the email goes in the `username` field.
    return await client.post("/auth/login", data={"username": email, "password": password})


async def test_register_login_me_flow(client: AsyncClient):
    user = await register(client)
    assert user["email"] == "asha@example.com"  # stored lowercased
    assert user["role"] == "user"

    resp = await login(client, "ASHA@example.com", "correct-horse")  # any case works
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 30 * 60
    assert body["refresh_token"]  # rotation and logout are tested in test_refresh.py

    me = await client.get("/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200
    assert me.json()["id"] == user["id"]


async def test_duplicate_email_is_409_even_with_different_case(client: AsyncClient):
    await register(client)
    resp = await client.post("/auth/register", json={**REGISTER, "email": "ASHA@example.COM"})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_wrong_password_and_unknown_email_look_identical(client: AsyncClient):
    await register(client)
    wrong_password = await login(client, "asha@example.com", "not-the-password")
    unknown_email = await login(client, "nobody@example.com", "correct-horse")

    # Same status and body: the response must not reveal which emails are registered.
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert wrong_password.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_role_in_register_body_is_ignored(client: AsyncClient):
    user = await register(client, role="admin")
    assert user["role"] == "user"


async def test_password_hash_never_returned(client: AsyncClient):
    reg = await client.post("/auth/register", json=REGISTER)
    token = (await login(client, REGISTER["email"], REGISTER["password"])).json()["access_token"]
    me = await client.get("/me", headers={"Authorization": f"Bearer {token}"})

    for resp in (reg, me):
        assert "hashed_password" not in resp.text
        assert "$2b$" not in resp.text  # bcrypt hash prefix


@pytest.mark.parametrize(
    ("password", "ok"),
    [("short", False), ("x" * 72, True), ("x" * 73, False), ("é" * 37, False)],  # é = 2 bytes
)
async def test_password_length_limits(client: AsyncClient, password: str, ok: bool):
    resp = await client.post("/auth/register", json={**REGISTER, "password": password})
    assert resp.status_code == (201 if ok else 422)
    if not ok:
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def _token(sub: str = "1", key: str | None = None, alg: str = "HS256", **claims) -> str:
    now = datetime.now(UTC)
    payload = {"sub": sub, "type": "access", "iat": now, "exp": now + timedelta(minutes=5)}
    payload.update(claims)
    return jwt.encode(payload, key if key is not None else get_settings().jwt_secret, algorithm=alg)


async def test_me_requires_a_token(client: AsyncClient):
    resp = await client.get("/me")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(
            lambda uid: _token(uid, exp=datetime.now(UTC) - timedelta(seconds=1)), id="expired"
        ),
        pytest.param(lambda uid: _token(uid)[:-2] + "xx", id="tampered-signature"),
        pytest.param(lambda uid: _token(uid, key="another-secret-" * 3), id="wrong-secret"),
        pytest.param(lambda uid: _token(uid, key="", alg="none"), id="alg-none"),
        pytest.param(
            lambda uid: _token(uid, key=get_settings().jwt_secret, alg="HS512"), id="other-alg"
        ),
        pytest.param(lambda uid: _token(uid, type="refresh"), id="not-an-access-token"),
        pytest.param(lambda uid: "not.a.jwt", id="garbage"),
    ],
)
async def test_bad_tokens_are_rejected(client: AsyncClient, make_user: MakeUser, make_token):
    user = await make_user()
    resp = await client.get("/me", headers={"Authorization": f"Bearer {make_token(str(user.id))}"})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_TOKEN"
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_token_of_deleted_user_is_rejected(client: AsyncClient):
    resp = await client.get("/me", headers={"Authorization": f"Bearer {_token('999999')}"})
    assert resp.status_code == 401


async def test_require_admin(make_user: MakeUser):
    # Unit test of the dependency itself; 1.4 checks it over HTTP on every /admin route.
    admin = await make_user(role="admin")
    assert await require_admin(admin) is admin

    with pytest.raises(AppError) as exc:
        await require_admin(await make_user())
    assert exc.value.status == 403
    assert exc.value.code == "FORBIDDEN"


async def test_auth_headers_helper_works(client: AsyncClient, make_user: MakeUser):
    user = await make_user()
    me = await client.get("/me", headers=auth_headers(user))
    assert me.status_code == 200
    assert me.json()["email"] == user.email
