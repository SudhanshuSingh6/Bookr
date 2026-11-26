"""One error format for the whole API: {"error": {"code": "...", "message": "..."}}.

Services raise AppError with a stable, machine-readable `code` (the codes in
BUILD_PLAN.md "Defined outcomes"); handlers here turn every error, including
FastAPI's own validation and HTTP errors, into the same JSON shape.
"""

from http import HTTPStatus
from typing import Any

import asyncpg
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

# PostgreSQL SQLSTATE codes we translate (https://www.postgresql.org/docs/16/errcodes-appendix.html)
UNIQUE_VIOLATION = "23505"
FOREIGN_KEY_VIOLATION = "23503"
CHECK_VIOLATION = "23514"
EXCLUSION_VIOLATION = "23P01"


class AppError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers
        self.details = details


# Shared by holds and bookings ("Defined outcomes" in BUILD_PLAN.md).
SHOW_STARTED = AppError(409, "SHOW_STARTED", "This show has already started")


# "Database unavailable" in Defined outcomes: 503, no state changed (a transaction that
# never reached the database, or lost its connection, commits nothing).
DB_UNAVAILABLE = AppError(
    503, "DB_UNAVAILABLE", "The database is unavailable; please try again", {"Retry-After": "1"}
)

# What "can't reach PostgreSQL" looks like, as measured against this stack:
#   - connect refused / host down / connect timeout: a bare OSError (ConnectionRefusedError,
#     TimeoutError) from asyncpg, NOT wrapped by SQLAlchemy
#   - PostgreSQL starting up or shutting down: asyncpg CannotConnectNowError (57P03)
#   - a connection lost mid-request: asyncpg's connection errors (SQLSTATE class 08),
#     or SQLAlchemy's DBAPIError with connection_invalidated=True
CONNECTION_ERRORS = (
    OSError,
    asyncpg.CannotConnectNowError,
    asyncpg.PostgresConnectionError,  # includes ConnectionDoesNotExistError
)
# Not asyncpg.InterfaceError: that also means driver misuse (a bug), which must stay a 500.


def is_db_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, DBAPIError):
        return (
            exc.connection_invalidated
            or isinstance(exc.orig, CONNECTION_ERRORS)
            or isinstance(exc.orig.__cause__, CONNECTION_ERRORS)
        )
    return isinstance(exc, CONNECTION_ERRORS)


def not_found(what: str) -> AppError:
    return AppError(404, "NOT_FOUND", f"{what} not found")


def integrity_error(
    exc: IntegrityError,
    *,
    deleting: bool = False,
    overrides: dict[str, AppError] | None = None,
) -> AppError:
    """Translate a database constraint violation into an API error.

    The database constraint is the real guarantee (it also holds under concurrency,
    where an app-level "check then insert" would race); this only picks the message.
    Constraint names are predictable thanks to the naming convention in models/base.py,
    so callers can map a specific constraint to a specific code via `overrides`.
    """
    sqlstate = getattr(exc.orig, "sqlstate", None)
    constraint = getattr(getattr(exc.orig, "__cause__", None), "constraint_name", None)

    if overrides and constraint in overrides:
        return overrides[constraint]
    if sqlstate == UNIQUE_VIOLATION:
        return AppError(409, "ALREADY_EXISTS", "A record with these values already exists")
    if sqlstate == FOREIGN_KEY_VIOLATION:
        if deleting:
            # RESTRICT foreign keys: something still refers to this row.
            return AppError(409, "IN_USE", "This record is still referenced by other records")
        return AppError(422, "REFERENCE_NOT_FOUND", "A referenced record does not exist")
    if sqlstate == CHECK_VIOLATION:
        return AppError(422, "CONSTRAINT_FAILED", "A value is outside its allowed range")
    raise exc  # unknown: let it surface as a 500 rather than hide a bug


def error_body(code: str, message: str, details: Any = None) -> dict:
    """The JSON body of every error response (also stored for idempotent replays)."""
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"error": error}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            error_body(exc.code, exc.message, exc.details), exc.status, headers=exc.headers
        )

    async def _db_error(request: Request, exc: Exception) -> JSONResponse:
        if not is_db_unavailable(exc):
            raise exc  # a real bug or an untranslated constraint: stays a 500
        return await _app_error(request, DB_UNAVAILABLE)

    for kind in (DBAPIError, *CONNECTION_ERRORS):
        app.add_exception_handler(kind, _db_error)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return JSONResponse(
            jsonable_encoder(error_body("VALIDATION_ERROR", "Request validation failed", details)),
            422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # e.g. FastAPI's own 401 "Not authenticated" or 404 for an unknown route
        code = HTTPStatus(exc.status_code).name  # 401 -> "UNAUTHORIZED"
        return JSONResponse(
            error_body(code, str(exc.detail)),
            exc.status_code,
            headers=getattr(exc, "headers", None),
        )
