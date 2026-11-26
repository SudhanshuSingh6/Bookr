"""FastAPI application entry point: creates the app and mounts the routers."""

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.routers import admin_catalog, admin_shows, auth, bookings, catalog, holds, shows


def create_app() -> FastAPI:
    settings = get_settings()  # fail fast at startup if config is missing or invalid
    app = FastAPI(
        title="Bookr",
        description="Ticket booking backend: browse shows, hold seats, book them. "
        "A seat is never sold twice.",
        version="0.1.0",
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.include_router(auth.router)
    app.include_router(admin_catalog.router)
    app.include_router(admin_shows.router)
    app.include_router(catalog.router)
    app.include_router(shows.router)
    app.include_router(holds.router)
    app.include_router(bookings.router)
    return app


app = create_app()
