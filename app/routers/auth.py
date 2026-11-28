"""Auth endpoints. Thin: parse input, call the service, shape the response."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.security import OAuth2PasswordRequestForm

from app.core.deps import CurrentUser, DbSession
from app.models.user import User
from app.schemas.auth import RefreshIn, RegisterIn, TokenOut, UserOut
from app.services import auth as auth_service
from app.services import tokens

router = APIRouter(tags=["auth"])


@router.post("/auth/register", response_model=UserOut, status_code=201)
async def register(data: RegisterIn, db: DbSession) -> User:
    return await auth_service.register(db, data)


@router.post("/auth/login", response_model=TokenOut)
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], db: DbSession) -> TokenOut:
    # Standard OAuth2 password form (so Swagger's Authorize button works):
    # the `username` field carries the email.
    user = await auth_service.authenticate(db, form.username, form.password)
    return await tokens.login(db, user.id)


@router.post("/auth/refresh", response_model=TokenOut)
async def refresh(data: RefreshIn, db: DbSession) -> TokenOut:
    # Public: the refresh token itself is the credential (the access token may have expired).
    return await tokens.refresh(db, data.refresh_token)


@router.post("/auth/logout", status_code=204)
async def logout(data: RefreshIn, user: CurrentUser, db: DbSession) -> Response:
    await tokens.logout(db, user.id, data.refresh_token)
    return Response(status_code=204)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user
