"""Application settings, loaded from environment variables / `.env` (pydantic-settings).

Every setting has one source: the environment. Nothing secret is hard-coded.
"""

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"

    # --- Auth ---
    # min_length stops the app from starting with a weak or placeholder secret.
    jwt_secret: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"  # pinned: tokens with any other `alg` are rejected
    access_token_expire_minutes: int = 30
    # Refresh tokens live longer; each use replaces it with a new one (rotation).
    refresh_token_expire_days: int = Field(default=7, ge=1)
    # bcrypt cost factor: each +1 doubles hashing time. 12 ≈ 0.2 s per hash in production;
    # the test suite lowers it (tests/conftest.py) so it stays fast.
    bcrypt_rounds: int = Field(default=12, ge=4, le=16)

    # --- PostgreSQL ---
    postgres_user: str = "bookr"
    postgres_password: str = "bookr"
    postgres_host: str = "localhost"
    postgres_host_port: int = 5434
    postgres_db: str = "bookr"
    postgres_test_db: str = "bookr_test"

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"

    # --- Shows ---
    show_cleaning_buffer_minutes: int = 15

    # --- Holds ---
    hold_ttl_seconds: int = Field(default=300, ge=1)  # how long held seats stay reserved
    # The database also enforces 1..10 (ck_holds_seat_count_valid), so raising this
    # needs a migration too.
    max_seats_per_hold: int = Field(default=10, ge=1, le=10)

    # --- Bookings / idempotency ---
    # A whole POST /bookings must finish within this time (asyncio.timeout)...
    booking_deadline_seconds: float = Field(default=30, gt=0)
    # ...so a key still IN_PROGRESS after this long belongs to a crashed request and may
    # be taken over. Must stay well above the deadline (checked below).
    idempotency_takeover_seconds: int = Field(default=60, gt=0)

    # --- Cancellation ---
    # A booking may be cancelled while now <= show start - this many minutes (FR12).
    cancel_cutoff_minutes: int = Field(default=120, ge=0)

    @model_validator(mode="after")
    def _takeover_after_deadline(self) -> "Settings":
        if self.idempotency_takeover_seconds <= self.booking_deadline_seconds:
            raise ValueError("IDEMPOTENCY_TAKEOVER_SECONDS must exceed BOOKING_DEADLINE_SECONDS")
        return self

    def database_url(self, db_name: str | None = None) -> str:
        """Async SQLAlchemy URL (asyncpg driver). `db_name` lets tests target the test DB."""
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_host_port}/{db_name or self.postgres_db}"
        )


@lru_cache
def get_settings() -> Settings:
    # Cached so .env is read once; tests can call get_settings.cache_clear() to reload.
    return Settings()
