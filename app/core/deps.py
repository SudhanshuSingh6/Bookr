"""FastAPI dependencies shared by routers.

get_current_user and require_admin are added in sub-phase 1.3.
"""

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal


async def get_db() -> AsyncIterator[AsyncSession]:
    """One session per request, always closed afterwards.

    The session does not commit by itself: each service function owns its
    transaction (`async with session.begin(): ...`), so the all-or-nothing rules
    live next to the business logic, not hidden in a dependency.
    Tests override this dependency to point at the test database.
    """
    async with SessionLocal() as session:
        yield session
