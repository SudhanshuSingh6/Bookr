"""Auth endpoints. Thin: parse input, call the service, shape the response."""

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.security import OAuth2PasswordRequestForm

from app.core.deps import CurrentUser, DbSession
from app.core.security import create_access_token
from app.models.user import User
from app.schemas.auth import RegisterIn, TokenOut, UserOut
from app.services import auth as auth_service

router = APIRouter(tags=["auth"])


@router.post("/auth/register", response_model=UserOut, status_code=201)
async def register(data: RegisterIn, db: DbSession) -> User:
    return await auth_service.register(db, data)


@router.post("/auth/login", response_model=TokenOut)
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()], db: DbSession) -> TokenOut:
    # Standard OAuth2 password form (so Swagger's Authorize button works):
    # the `username` field carries the email.
    user = await auth_service.authenticate(db, form.username, form.password)
    token, expires_in = create_access_token(user.id)
    return TokenOut(access_token=token, expires_in=expires_in)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user
