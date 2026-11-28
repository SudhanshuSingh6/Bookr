"""Refresh tokens (FR1, Phase 3).

Each refresh token is a signed JWT that carries only its id (`jti`); this row decides
whether it is still valid. Tokens issued from one login form a FAMILY: every refresh
replaces the current token with the next one in the same family (rotation). If an
already-replaced token is presented again, someone has a copy of an old token (a thief,
or a replay), so the whole family is revoked. Rows are never deleted: they are the audit
trail of the chain.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    jti: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))  # DB clock
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The jti of the token that replaced this one. Set = this token was already used.
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
