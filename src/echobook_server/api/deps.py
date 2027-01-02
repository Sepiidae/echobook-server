"""Shared route dependencies: database session, current user, errors."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import utcnow
from ..models import User
from ..security.crypto import SecretBox
from ..security.tokens import Claims, InvalidToken, TokenIssuer
from ..services import auth
from .schemas import UserOut


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        yield session


async def get_issuer(request: Request) -> TokenIssuer:
    issuer: TokenIssuer | None = request.app.state.issuer
    if issuer is None:  # started before `echobook migrate` finished: load the key once it has
        from .. import migrate

        engine = request.app.state.engine
        if await migrate.current_revision(engine) != migrate.head_revision():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the server isn't ready yet")
        async with request.app.state.sessionmaker() as session:
            issuer = await auth.load_issuer(session, request.app.state.box)
        request.app.state.issuer = issuer
    return issuer


def get_box(request: Request) -> SecretBox:
    box: SecretBox = request.app.state.box
    return box


Session = Annotated[AsyncSession, Depends(get_session)]
Issuer = Annotated[TokenIssuer, Depends(get_issuer)]
Box = Annotated[SecretBox, Depends(get_box)]

_bearer = HTTPBearer(auto_error=False)


def unauthorized(detail: str = "sign in first") -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"}
    )


async def access_claims(
    issuer: Issuer,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Claims:
    if credentials is None:
        raise unauthorized()
    try:
        return issuer.verify(credentials.credentials, "access")
    except InvalidToken:
        raise unauthorized("your sign-in has expired") from None


async def current_user(session: Session, claims: Annotated[Claims, Depends(access_claims)]) -> User:
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active:
        raise unauthorized()
    return user


async def admin_user(user: Annotated[User, Depends(current_user)]) -> User:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only administrators can do that")
    return user


CurrentUser = Annotated[User, Depends(current_user)]
AccessClaims = Annotated[Claims, Depends(access_claims)]
AdminUser = Annotated[User, Depends(admin_user)]


def http_error(exc: auth.AuthError) -> HTTPException:
    if isinstance(exc, auth.Conflict):
        return HTTPException(status.HTTP_409_CONFLICT, str(exc))
    if isinstance(exc, auth.InvalidInput):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    if isinstance(exc, auth.LockedOut):
        wait = max(1, int((exc.until - utcnow()).total_seconds()))
        return HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, str(exc), headers={"Retry-After": str(wait)}
        )
    return unauthorized(str(exc))


async def user_out(session: AsyncSession, user: User) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        is_admin=user.is_admin,
        is_active=user.is_active,
        mfa_enabled=await auth.mfa_enabled(session, user),
        created_at=user.created_at,
    )
