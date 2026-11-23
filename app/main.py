"""FastAPI application entry point: creates the app and mounts the routers."""

from fastapi import FastAPI

from app.core.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()  # fail fast at startup if config is missing or invalid
    app = FastAPI(
        title="Bookr",
        description="Ticket booking backend: browse shows, hold seats, book them. "
        "A seat is never sold twice.",
        version="0.1.0",
    )
    app.state.settings = settings
    # Routers are added sub-phase by sub-phase (auth in 1.3, admin in 1.4, ...).
    return app


app = create_app()
