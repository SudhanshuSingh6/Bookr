"""Sub-phase 1.1 smoke tests: the app starts, serves its OpenAPI docs, and rejects a weak secret."""

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import app


async def test_docs_and_openapi_are_served():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        docs = await client.get("/docs")
        schema = await client.get("/openapi.json")

    assert docs.status_code == 200
    assert schema.status_code == 200
    assert schema.json()["info"]["title"] == "Bookr"


def test_weak_jwt_secret_is_rejected():
    # A placeholder secret like the one in .env.example must stop the app from starting.
    with pytest.raises(ValidationError):
        Settings(jwt_secret="change-me", _env_file=None)
