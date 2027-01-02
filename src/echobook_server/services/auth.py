"""Accounts and sign-in: the rules live here, the HTTP routes only translate."""

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow, uuid7
from ..models import Credential, CredentialKind, RefreshToken, ServerSetting, User
from ..security import passwords, totp
from ..security.crypto import SecretBox
from ..security.tokens import TokenIssuer

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_FAILURES = 10
LOCKOUT = timedelta(minutes=15)
REFRESH_TTL = timedelta(days=30)
SIGNING_KEY_SETTING = "jwt_signing_key"
SETUP_SETTING = "setup"
TOTP_PURPOSE = "totp-seed"
SIGNING_PURPOSE = "jwt-signing-key"


class AuthError(Exception):
    """A request the rules refuse. The message is safe to show to the user."""


class InvalidInput(AuthError):
    pass


class Conflict(AuthError):
    pass


class LoginFailed(AuthError):
    def __init__(self) -> None:
        super().__init__("wrong username or password")


class LockedOut(AuthError):
    def __init__(self, until: datetime) -> None:
        super().__init__("too many failed sign-ins: try again later")
        self.until = until


class InvalidRefreshToken(AuthError):
    def __init__(self) -> None:
        super().__init__("sign in again")


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    family_id: uuid.UUID


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


# -- users -------------------------------------------------------------------------------------


def normalise_username(username: str) -> str:
    name = username.strip().lower()
    if not USERNAME_RE.match(name):
        raise InvalidInput(
            "usernames are 3 to 64 characters: letters, digits, dot, dash and underscore, "
            "starting with a letter or digit"
        )
    return name


def normalise_email(email: str | None) -> str | None:
    if email is None or not email.strip():
        return None
    value = email.strip().lower()
    if len(value) > 320 or not EMAIL_RE.match(value):
        raise InvalidInput("that doesn't look like an email address")
    return value


async def create_user(
    session: AsyncSession,
    username: str,
    password: str,
    *,
    email: str | None = None,
    display_name: str = "",
    is_admin: bool = False,
) -> User:
    name = normalise_username(username)
    mail = normalise_email(email)
    try:
        passwords.check_strength(password, name)
    except passwords.WeakPassword as exc:
        raise InvalidInput(str(exc)) from None
    if await session.scalar(select(User.id).where(User.username == name)):
        raise Conflict("that username is taken")
    if mail and await session.scalar(select(User.id).where(User.email == mail)):
        raise Conflict("that email address is already used")
    user = User(
        username=name, email=mail, display_name=display_name.strip()[:128], is_admin=is_admin
    )
    user.credentials.append(
        Credential(kind=CredentialKind.PASSWORD, secret=passwords.hash_password(password))
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError:
        raise Conflict("that username or email is taken") from None
    return user


async def setup_needed(session: AsyncSession) -> bool:
    return await session.get(ServerSetting, SETUP_SETTING) is None


async def create_first_admin(
    session: AsyncSession, username: str, password: str, email: str | None
) -> User:
    """Creates the first administrator, once. The `setup` row is the lock: a second attempt,
    even a concurrent one, fails on its primary key."""
    if not await setup_needed(session) or await session.scalar(select(User.id).limit(1)):
        raise Conflict("this server is already set up")
    session.add(ServerSetting(key=SETUP_SETTING, value={"done": True}))
    try:
        await session.flush()
    except IntegrityError:
        raise Conflict("this server is already set up") from None
    return await create_user(session, username, password, email=email, is_admin=True)


async def lock_active_admins(session: AsyncSession) -> int:
    """Lock the active administrators' rows (PostgreSQL, MariaDB) and count them. Call before a
    change that could remove one, then `ensure_an_admin_remains` after it."""
    rows = await session.scalars(
        select(User.id).where(User.is_admin, User.is_active).with_for_update()
    )
    return len(rows.all())


async def ensure_an_admin_remains(session: AsyncSession) -> None:
    """Checked after the change, inside the same transaction. SQLite has no row locks, but it
    lets only one writer in at a time, so this recount sees any concurrent change."""
    await session.flush()
    count = await session.scalar(
        select(func.count()).select_from(User).where(User.is_admin, User.is_active)
    )
    if not count:
        raise Conflict("that would leave the server without an administrator")


# -- credentials -------------------------------------------------------------------------------


async def _credentials(session: AsyncSession, user: User, kind: CredentialKind) -> list[Credential]:
    rows = await session.scalars(
        select(Credential).where(Credential.user_id == user.id, Credential.kind == kind)
    )
    return list(rows.all())


async def _confirmed_totp(session: AsyncSession, user: User) -> Credential | None:
    for cred in await _credentials(session, user, CredentialKind.TOTP):
        if cred.data.get("confirmed"):
            return cred
    return None


async def mfa_enabled(session: AsyncSession, user: User) -> bool:
    return await _confirmed_totp(session, user) is not None


async def set_password(session: AsyncSession, user: User, password: str) -> None:
    try:
        passwords.check_strength(password, user.username)
    except passwords.WeakPassword as exc:
        raise InvalidInput(str(exc)) from None
    for cred in await _credentials(session, user, CredentialKind.PASSWORD):
        await session.delete(cred)
    session.add(
        Credential(
            user_id=user.id, kind=CredentialKind.PASSWORD, secret=passwords.hash_password(password)
        )
    )
    await revoke_all_sessions(session, user.id)


async def check_password(session: AsyncSession, user: User, password: str) -> bool:
    creds = await _credentials(session, user, CredentialKind.PASSWORD)
    return bool(creds) and passwords.verify_password(creds[0].secret, password)


async def start_totp(session: AsyncSession, box: SecretBox, user: User) -> tuple[str, str]:
    """A new, unconfirmed TOTP seed (replacing any unconfirmed one): (secret, otpauth URI)."""
    if await mfa_enabled(session, user):
        raise Conflict("two-factor sign-in is already on: turn it off first")
    for cred in await _credentials(session, user, CredentialKind.TOTP):
        await session.delete(cred)
    seed = totp.new_secret()
    session.add(
        Credential(
            user_id=user.id,
            kind=CredentialKind.TOTP,
            secret=box.seal(seed.encode(), TOTP_PURPOSE),
            data={"confirmed": False},
        )
    )
    return seed, totp.provisioning_uri(seed, user.username)


async def confirm_totp(session: AsyncSession, box: SecretBox, user: User, code: str) -> list[str]:
    """Turns TOTP on once the user proves their app works. Returns fresh recovery codes."""
    pending = [
        c
        for c in await _credentials(session, user, CredentialKind.TOTP)
        if not c.data.get("confirmed")
    ]
    if not pending:
        raise Conflict("start two-factor setup first")
    cred = pending[0]
    step = totp.matching_step(box.open(cred.secret, TOTP_PURPOSE).decode(), code, None)
    if step is None:
        raise InvalidInput("that code isn't right: check the time on your phone")
    cred.data = {"confirmed": True, "last_step": step}
    return await new_recovery_codes(session, user)


async def disable_totp(session: AsyncSession, user: User) -> None:
    for kind in (CredentialKind.TOTP, CredentialKind.RECOVERY):
        for cred in await _credentials(session, user, kind):
            await session.delete(cred)


async def new_recovery_codes(session: AsyncSession, user: User) -> list[str]:
    for cred in await _credentials(session, user, CredentialKind.RECOVERY):
        await session.delete(cred)
    codes = totp.new_recovery_codes()
    for code in codes:
        session.add(
            Credential(
                user_id=user.id, kind=CredentialKind.RECOVERY, secret=totp.hash_recovery_code(code)
            )
        )
    return codes


async def verify_second_factor(
    session: AsyncSession, box: SecretBox, user: User, code: str
) -> bool:
    """A TOTP code (each works once) or an unused recovery code (spent on success)."""
    cred = await _confirmed_totp(session, user)
    if cred is None:
        return False
    seed = box.open(cred.secret, TOTP_PURPOSE).decode()
    step = totp.matching_step(seed, code, cred.data.get("last_step"))
    if step is not None:
        cred.data = {**cred.data, "last_step": step}
        cred.used_at = utcnow()
        return True
    digest = totp.hash_recovery_code(code)
    for rc in await _credentials(session, user, CredentialKind.RECOVERY):
        if rc.used_at is None and secrets.compare_digest(rc.secret, digest):
            rc.used_at = utcnow()
            return True
    return False


# -- sign-in -----------------------------------------------------------------------------------
#
# Every check of a password or code starts with `claim_attempt`: one atomic UPDATE that counts the
# attempt *before* the check and takes the user's row lock until the transaction ends. Concurrent
# attempts for one user therefore queue up, each sees the count including the others, and the
# TOTP and recovery-code bookkeeping that follows can't be raced. A success resets the count.
# Callers commit after a failure too, so the count is kept.


async def find_user(session: AsyncSession, username: str) -> User | None:
    return await session.scalar(select(User).where(User.username == username.strip().lower()))


async def claim_attempt(session: AsyncSession, where: ColumnElement[bool]) -> User | None:
    """Count a sign-in attempt for the active user matching `where`, or None if there is none.
    Raises LockedOut once MAX_FAILURES attempts have failed; attempts while locked don't count."""
    counted = await session.execute(
        update(User)
        .where(where, User.is_active)
        .values(failed_logins=User.failed_logins + 1)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(counted) == 0:
        return None
    user = (
        await session.execute(select(User).where(where).execution_options(populate_existing=True))
    ).scalar_one()
    now = utcnow()
    if user.locked_until is not None and user.locked_until > now:
        user.failed_logins = 0
        raise LockedOut(user.locked_until)
    if user.failed_logins > MAX_FAILURES:
        user.failed_logins = 0
        user.locked_until = now + LOCKOUT
        raise LockedOut(user.locked_until)
    return user


def record_success(user: User) -> None:
    user.failed_logins = 0
    user.locked_until = None


async def authenticate_password(session: AsyncSession, username: str, password: str) -> User:
    """The user, if the password is right and the account may sign in."""
    try:
        user = await claim_attempt(session, User.username == username.strip().lower())
    except LockedOut:
        passwords.verify_password(None, password)  # a locked account answers no faster
        raise
    if user is None:
        passwords.verify_password(None, password)  # same cost as a real check
        raise LoginFailed()
    creds = await _credentials(session, user, CredentialKind.PASSWORD)
    stored = creds[0].secret if creds else None
    if not passwords.verify_password(stored, password):
        raise LoginFailed()
    if stored and passwords.needs_rehash(stored):
        creds[0].secret = passwords.hash_password(password)
    return user


async def password_credential_id(session: AsyncSession, user: User) -> uuid.UUID | None:
    """Changes whenever the password does, so an MFA ticket can be tied to the password it
    followed."""
    creds = await _credentials(session, user, CredentialKind.PASSWORD)
    return creds[0].id if creds else None


async def checked_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    """Claim an attempt for a signed-in user before checking their password or a code."""
    user = await claim_attempt(session, User.id == user_id)
    if user is None:
        raise LoginFailed()
    return user


# -- sessions ----------------------------------------------------------------------------------

SESSION_CLAIM = "sid"  # access tokens carry their session (refresh-token family) id under `ext`


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _new_refresh(user_id: uuid.UUID, family_id: uuid.UUID, device: str) -> tuple[str, RefreshToken]:
    raw = "ebr_" + secrets.token_urlsafe(32)
    now = utcnow()
    row = RefreshToken(
        user_id=user_id,
        family_id=family_id,
        token_hash=_hash_token(raw),
        device_name=device.strip()[:128],
        created_at=now,
        expires_at=now + REFRESH_TTL,
    )
    return raw, row


async def issue_session(
    session: AsyncSession, issuer: TokenIssuer, user: User, device_name: str = ""
) -> TokenPair:
    record_success(user)
    family = uuid7()
    raw, row = _new_refresh(user.id, family, device_name)
    session.add(row)
    access, ttl = issuer.issue(user.id, "access", {SESSION_CLAIM: str(family)})
    return TokenPair(access, raw, ttl, family)


async def rotate_refresh(session: AsyncSession, issuer: TokenIssuer, raw: str) -> TokenPair:
    """Swap a refresh token for a new pair. The token is claimed with one conditional UPDATE, so
    of two concurrent uses only one wins. A token used twice means it was copied: the whole
    family is revoked, and the caller must commit that before refusing."""
    digest = _hash_token(raw)
    now = utcnow()
    claimed = await session.execute(
        update(RefreshToken)
        .where(
            RefreshToken.token_hash == digest,
            RefreshToken.used_at.is_(None),
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > now,
        )
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    row = (
        await session.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == digest)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if _rowcount(claimed) != 1 or row is None:
        if row is not None and (row.used_at is not None or row.revoked_at is not None):
            await _revoke_family(session, row.family_id)
        raise InvalidRefreshToken()
    user = await session.get(User, row.user_id)
    if user is None or not user.is_active:
        raise InvalidRefreshToken()
    new_raw, new_row = _new_refresh(user.id, row.family_id, row.device_name)
    session.add(new_row)
    access, ttl = issuer.issue(user.id, "access", {SESSION_CLAIM: str(row.family_id)})
    return TokenPair(access, new_raw, ttl, row.family_id)


async def _revoke_family(session: AsyncSession, family_id: uuid.UUID) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


async def revoke_refresh(session: AsyncSession, raw: str) -> None:
    row = await session.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == _hash_token(raw))
    )
    if row is not None:
        await _revoke_family(session, row.family_id)


async def revoke_session(session: AsyncSession, user_id: uuid.UUID, family_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(RefreshToken.id).where(
            RefreshToken.user_id == user_id, RefreshToken.family_id == family_id
        )
    )
    if found is None:
        return False
    await _revoke_family(session, family_id)
    return True


async def revoke_all_sessions(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Sign the user out everywhere: every session, and every app password (reading apps), so
    deactivating a user or changing their password leaves nothing to revive later."""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
    await session.execute(
        delete(Credential)
        .where(Credential.user_id == user_id, Credential.kind == CredentialKind.APP_PASSWORD)
        .execution_options(synchronize_session="fetch")
    )


async def active_sessions(session: AsyncSession, user_id: uuid.UUID) -> list[RefreshToken]:
    """The live token of each signed-in device (newest first)."""
    rows = await session.scalars(
        select(RefreshToken)
        .where(
            RefreshToken.user_id == user_id,
            RefreshToken.used_at.is_(None),
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > utcnow(),
        )
        .order_by(RefreshToken.created_at.desc())
    )
    return list(rows.all())


# -- signing key -------------------------------------------------------------------------------


async def load_issuer(session: AsyncSession, box: SecretBox) -> TokenIssuer:
    """The shared signing key, created by whichever replica starts first."""
    row = await session.get(ServerSetting, SIGNING_KEY_SETTING)
    if row is None:
        issuer = TokenIssuer.generate()
        sealed = box.seal(issuer.private_bytes(), SIGNING_PURPOSE)
        session.add(
            ServerSetting(key=SIGNING_KEY_SETTING, value={"kid": issuer.key_id, "sealed": sealed})
        )
        try:
            await session.commit()
            return issuer
        except IntegrityError:
            await session.rollback()
            row = await session.get(ServerSetting, SIGNING_KEY_SETTING)
            assert row is not None
    raw = box.open(row.value["sealed"], SIGNING_PURPOSE)
    return TokenIssuer.from_private_bytes(raw, row.value["kid"])
