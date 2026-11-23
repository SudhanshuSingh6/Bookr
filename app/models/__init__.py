"""SQLAlchemy models. Every model module must be imported here so that
`Base.metadata` knows all tables (Alembic autogenerate and the tests rely on it)."""

from app.models.base import Base

__all__ = ["Base"]
