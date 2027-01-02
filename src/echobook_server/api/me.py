"""/api/v1/me: the signed-in user's own account, two-factor sign-in and devices."""

import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..models import User
from ..security.crypto import SecretBox
from ..services import auth
from .deps import (
    AccessClaims,
    Box,
    CurrentUser,
    Issuer,
    Session,
    http_error,
    unauthorized,
    user_out,
)
from .schemas import (
    CodeRequest,
    PasswordChange,
    ProfilePatch,
    RecoveryCodes,
    SessionOut,
    Tokens,
    TotpDisable,
    TotpSetup,
    UserOut,
)

router = APIRouter(prefix="/api/v1/me", tags=["me"])


@router.get("")
async def me(user: CurrentUser, session: Session) -> UserOut:
    return await user_out(session, user)


@router.patch("")
async def update_me(body: ProfilePatch, user: CurrentUser, session: Session) -> UserOut:
    try:
        await apply_profile(session, user, body.display_name, body.email)
    except auth.AuthError as exc:
        raise http_error(exc) from None
    await session.commit()
    return await user_out(session, user)


async def guard(
    session: Session,
    box: SecretBox,
    user: User,
    *,
    password: str | None = None,
    code: str | None = None,
) -> None:
    """Check the user's password and/or second factor. Counts toward the sign-in lockout, so a
    stolen access token can't be used to guess either."""
    try:
        await auth.checked_user(session, user.id)
    except auth.AuthError as exc:
        await session.commit()
        raise http_error(exc) from None
    if password is not None and not await auth.check_password(session, user, password):
        await session.commit()
        raise unauthorized("the password isn't right")
    if code is not None and not await auth.verify_second_factor(session, box, user, code):
        await session.commit()
        raise unauthorized("that code isn't right")
    auth.record_success(user)


async def apply_profile(
    session: Session, user: User, display_name: str | None, email: str | None
) -> None:
    if display_name is not None:
        user.display_name = display_name.strip()
    if email is not None:
        mail = auth.normalise_email(email)
        if mail and mail != user.email:
            taken = await session.scalar(select(User.id).where(User.email == mail))
            if taken:
                raise auth.Conflict("that email address is already used")
        user.email = mail
        try:
            await session.flush()
        except IntegrityError:  # claimed by a concurrent request
            raise auth.Conflict("that email address is already used") from None


@router.post("/password")
async def change_password(
    body: PasswordChange, user: CurrentUser, session: Session, issuer: Issuer, box: Box
) -> Tokens:
    """Change the password. Every device is signed out; the answer signs this one back in."""
    await guard(session, box, user, password=body.current_password)
    try:
        await auth.set_password(session, user, body.new_password)
    except auth.AuthError as exc:
        raise http_error(exc) from None
    pair = await auth.issue_session(session, issuer, user, body.device_name)
    await session.commit()
    return Tokens(
        access_token=pair.access_token, refresh_token=pair.refresh_token, expires_in=pair.expires_in
    )


@router.post("/totp")
async def start_totp(user: CurrentUser, session: Session, box: Box) -> TotpSetup:
    """Start turning on two-factor sign-in: show the URI as a QR code, then confirm a code."""
    try:
        secret, uri = await auth.start_totp(session, box, user)
    except auth.AuthError as exc:
        raise http_error(exc) from None
    await session.commit()
    return TotpSetup(secret=secret, otpauth_uri=uri)


@router.post("/totp/confirm")
async def confirm_totp(
    body: CodeRequest, user: CurrentUser, session: Session, box: Box
) -> RecoveryCodes:
    """Turn two-factor sign-in on. The recovery codes are shown only this once."""
    try:
        codes = await auth.confirm_totp(session, box, user, body.code)
    except auth.AuthError as exc:
        raise http_error(exc) from None
    await session.commit()
    return RecoveryCodes(codes=codes)


@router.delete("/totp", status_code=status.HTTP_204_NO_CONTENT)
async def disable_totp(body: TotpDisable, user: CurrentUser, session: Session, box: Box) -> None:
    """Turn two-factor sign-in off. Needs the password and a current code or recovery code."""
    await guard(session, box, user, password=body.password, code=body.code)
    await auth.disable_totp(session, user)
    await session.commit()


@router.post("/recovery-codes")
async def regenerate_recovery_codes(
    body: CodeRequest, user: CurrentUser, session: Session, box: Box
) -> RecoveryCodes:
    """Replace all recovery codes. Needs a current code."""
    if not await auth.mfa_enabled(session, user):
        raise HTTPException(status.HTTP_409_CONFLICT, "two-factor sign-in is off")
    await guard(session, box, user, code=body.code)
    codes = await auth.new_recovery_codes(session, user)
    await session.commit()
    return RecoveryCodes(codes=codes)


@router.get("/sessions")
async def list_sessions(
    user: CurrentUser, claims: AccessClaims, session: Session
) -> list[SessionOut]:
    """Devices that are signed in. `current` marks the one making this request."""
    current = claims.extra.get(auth.SESSION_CLAIM)
    return [
        SessionOut(
            id=row.family_id,
            device_name=row.device_name,
            last_refreshed_at=row.created_at,
            expires_at=row.expires_at,
            current=str(row.family_id) == current,
        )
        for row in await auth.active_sessions(session, user.id)
    ]


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(session_id: uuid.UUID, user: CurrentUser, session: Session) -> None:
    """Sign one device out."""
    if not await auth.revoke_session(session, user.id, session_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such session")
    await session.commit()
