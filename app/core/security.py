"""Password hashing (bcrypt) and tokens (JWT, HS256): access and refresh."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import bcrypt
import jwt

from app.core.config import get_settings
from app.core.errors import AppError

# bcrypt only looks at the first 72 bytes of a password; bcrypt 5 raises on longer
# input. The register schema rejects longer passwords instead of silently truncating.
BCRYPT_MAX_BYTES = 72


def _hash_sync(password: str) -> str:
    salt = bcrypt.gensalt(rounds=get_settings().bcrypt_rounds)
    return bcrypt.hashpw(password.encode(), salt).decode()


async def hash_password(password: str) -> str:
    # bcrypt is slow on purpose (~0.2 s). Running it in a worker thread keeps the
    # event loop free to serve other requests meanwhile.
    return await asyncio.to_thread(_hash_sync, password)


async def verify_password(password: str, hashed: str) -> bool:
    # checkpw compares in constant time, so timing doesn't leak how much matched.
    return await asyncio.to_thread(bcrypt.checkpw, password.encode(), hashed.encode())


@lru_cache
def dummy_hash() -> str:
    """A real hash of a random value, checked when the email is unknown.

    Without it, "unknown email" would return instantly while "wrong password" takes
    0.2 s, and an attacker could time responses to discover which emails are registered.
    """
    return _hash_sync("dummy-password-for-timing-only")


def create_access_token(user_id: int) -> tuple[str, int]:
    """Return (token, lifetime in seconds). Only the user id goes in the token:
    the role is read from the database on each request, so a demotion takes effect at once."""
    settings = get_settings()
    now = datetime.now(UTC)
    lifetime = timedelta(minutes=settings.access_token_expire_minutes)
    payload = {"sub": str(user_id), "type": "access", "iat": now, "exp": now + lifetime}
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, int(lifetime.total_seconds())


def invalid_token() -> AppError:
    return AppError(
        401,
        "INVALID_TOKEN",
        "Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _decode(token: str, expected_type: str) -> dict:
    """Verify a token and return its claims, or raise 401.

    `algorithms` is pinned to the one algorithm we issue. That blocks the classic
    attacks where a token claims `alg: none` or a different algorithm. The `type` claim
    keeps the two kinds apart: an access token is never accepted as a refresh token,
    and the other way round.
    """
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:  # expired, bad signature, wrong alg, malformed...
        raise invalid_token() from exc
    if payload.get("type") != expected_type or not str(payload["sub"]).isdigit():
        raise invalid_token()
    return payload


def decode_access_token(token: str) -> int:
    """Return the user id, or raise 401."""
    return int(_decode(token, "access")["sub"])


def create_refresh_token(user_id: int, jti: uuid.UUID, expires_at: datetime) -> str:
    """The token only names its database row (`jti`); the row decides whether it is still
    valid (not replaced, not revoked). `expires_at` comes from the database clock."""
    settings = get_settings()
    payload = {
        "sub": str(user_id),
        "jti": str(jti),
        "type": "refresh",
        "iat": datetime.now(UTC),
        "exp": expires_at,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_refresh_token(token: str) -> tuple[int, uuid.UUID]:
    """Return (user id, jti), or raise 401."""
    payload = _decode(token, "refresh")
    try:
        jti = uuid.UUID(str(payload.get("jti")))
    except ValueError as exc:
        raise invalid_token() from exc
    return int(payload["sub"]), jti
