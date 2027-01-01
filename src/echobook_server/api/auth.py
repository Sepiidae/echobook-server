"""/api/v1/setup and /api/v1/auth: first-run setup, sign-in, token refresh, sign-out."""

from fastapi import APIRouter, Request, status

from ..config import Settings
from ..security.tokens import InvalidToken
from ..services import auth, storage
from .deps import Box, Issuer, Session, http_error, unauthorized, user_out
from .schemas import (
    LoginRequest,
    LoginResult,
    MfaRequest,
    NewUser,
    RefreshRequest,
    SetupStatus,
    Tokens,
    UserOut,
)

router = APIRouter(prefix="/api/v1", tags=["auth"])


def _tokens(pair: auth.TokenPair) -> Tokens:
    return Tokens(
        access_token=pair.access_token, refresh_token=pair.refresh_token, expires_in=pair.expires_in
    )


@router.get("/setup")
async def setup_status(session: Session) -> SetupStatus:
    """Whether this server still needs its first administrator."""
    return SetupStatus(needs_setup=await auth.setup_needed(session))


@router.post("/setup", status_code=status.HTTP_201_CREATED)
async def setup(body: NewUser, session: Session, box: Box, request: Request) -> UserOut:
    """Create the first administrator. Works once, only on a server with no users. It also adds
    a "Server library" location in the data directory and gives the administrator space on it."""
    try:
        user = await auth.create_first_admin(session, body.username, body.password, body.email)
    except auth.AuthError as exc:
        await session.rollback()
        raise http_error(exc) from None
    user.display_name = body.display_name.strip()
    settings: Settings = request.app.state.settings
    await storage.add_default_library(session, box, settings.data_dir / "library", user)
    await session.commit()
    return await user_out(session, user)


@router.post("/auth/login")
async def login(body: LoginRequest, session: Session, issuer: Issuer) -> LoginResult:
    """Sign in with a username and password. If two-factor sign-in is on, the answer is a
    short-lived `mfa_token` to send with a code to /auth/login/mfa."""
    try:
        user = await auth.authenticate_password(session, body.username, body.password)
    except auth.AuthError as exc:
        await session.commit()  # keep the failure count
        raise http_error(exc) from None
    if await auth.mfa_enabled(session, user):
        await session.commit()
        # Tied to the password it followed: if the password changes, the ticket stops working.
        pwd = str(await auth.password_credential_id(session, user))
        ticket, _ = issuer.issue(user.id, "mfa", {"pwd": pwd})
        return LoginResult(mfa_required=True, mfa_token=ticket)
    pair = await auth.issue_session(session, issuer, user, body.device_name)
    await session.commit()
    return LoginResult(tokens=_tokens(pair))


@router.post("/auth/login/mfa")
async def login_mfa(body: MfaRequest, session: Session, issuer: Issuer, box: Box) -> Tokens:
    """Finish signing in with a code from the authenticator app, or a recovery code."""
    try:
        claims = issuer.verify(body.mfa_token, "mfa")
    except InvalidToken:
        raise unauthorized("sign in again") from None
    try:
        user = await auth.checked_user(session, claims.user_id)
    except auth.LockedOut as exc:
        await session.commit()
        raise http_error(exc) from None
    except auth.AuthError:
        raise unauthorized("sign in again") from None
    if claims.extra.get("pwd") != str(await auth.password_credential_id(session, user)):
        await session.commit()
        raise unauthorized("sign in again")
    if not await auth.verify_second_factor(session, box, user, body.code):
        await session.commit()  # keep the failure count
        raise unauthorized("that code isn't right")
    pair = await auth.issue_session(session, issuer, user, body.device_name)
    await session.commit()
    return _tokens(pair)


@router.post("/auth/refresh")
async def refresh(body: RefreshRequest, session: Session, issuer: Issuer) -> Tokens:
    """Swap a refresh token for a new access and refresh token. Each refresh token works once."""
    try:
        pair = await auth.rotate_refresh(session, issuer, body.refresh_token)
    except auth.AuthError as exc:
        await session.commit()  # keep a revoked family revoked
        raise http_error(exc) from None
    await session.commit()
    return _tokens(pair)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshRequest, session: Session) -> None:
    """Sign this device out: its refresh token stops working."""
    await auth.revoke_refresh(session, body.refresh_token)
    await session.commit()
