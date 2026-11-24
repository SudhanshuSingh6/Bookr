"""FastAPI dependencies shared by routers."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal
from app.core.errors import AppError
from app.core.security import decode_access_token, invalid_token
from app.models.user import User


async def get_db() -> AsyncIterator[AsyncSession]:
    """One session per request, always closed afterwards.

    The session does not commit by itself: each service function commits (or rolls
    back) its own transaction, so the all-or-nothing rules live next to the business
    logic, not hidden in a dependency. Tests override this to use the test database.
    """
    async with SessionLocal() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db)]

# tokenUrl points Swagger's "Authorize" button at our login endpoint.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)], db: DbSession) -> User:
    user = await db.get(User, decode_access_token(token))
    if user is None:  # valid token, but the account no longer exists
        raise invalid_token()
    return user


async def require_admin(user: Annotated[User, Depends(get_current_user)]) -> User:
    # The role comes from the database row, never from the token or the request.
    if user.role != "admin":
        raise AppError(403, "FORBIDDEN", "Admin access required")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
AdminUser = Annotated[User, Depends(require_admin)]
