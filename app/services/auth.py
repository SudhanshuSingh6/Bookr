"""Registration and login. No HTTP here, so it can be tested directly."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, integrity_error
from app.core.security import dummy_hash, hash_password, verify_password
from app.models.user import User
from app.schemas.auth import RegisterIn

INVALID_CREDENTIALS = AppError(401, "INVALID_CREDENTIALS", "Incorrect email or password")


async def register(session: AsyncSession, data: RegisterIn) -> User:
    user = User(
        name=data.name,
        email=data.email,  # already lowercased by the schema
        hashed_password=await hash_password(data.password),
        role="user",  # always: admins are only made by scripts/create_admin.py
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        # No "SELECT first, then INSERT": two concurrent registrations would both pass
        # the SELECT. The unique constraint decides; we only translate its error.
        await session.rollback()
        raise integrity_error(
            exc,
            overrides={"uq_users_email": AppError(409, "EMAIL_TAKEN", "Email already registered")},
        ) from exc
    return user


async def authenticate(session: AsyncSession, email: str, password: str) -> User:
    user = await session.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        await verify_password(password, dummy_hash())  # same cost as a real check (timing)
        raise INVALID_CREDENTIALS
    if not await verify_password(password, user.hashed_password):
        raise INVALID_CREDENTIALS
    return user
