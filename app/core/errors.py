"""One error format for the whole API: {"error": {"code": "...", "message": "..."}}.

Services raise AppError with a stable, machine-readable `code` (the codes in
BUILD_PLAN.md "Defined outcomes"); handlers here turn every error, including
FastAPI's own validation and HTTP errors, into the same JSON shape.
"""

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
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


def _body(code: str, message: str, details: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"error": error}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            _body(exc.code, exc.message, exc.details), exc.status, headers=exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return JSONResponse(
            jsonable_encoder(_body("VALIDATION_ERROR", "Request validation failed", details)),
            422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        # e.g. FastAPI's own 401 "Not authenticated" or 404 for an unknown route
        code = HTTPStatus(exc.status_code).name  # 401 -> "UNAUTHORIZED"
        return JSONResponse(
            _body(code, str(exc.detail)), exc.status_code, headers=getattr(exc, "headers", None)
        )
