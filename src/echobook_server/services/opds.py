"""OPDS: the server-wide switch and the app passwords that reading apps sign in with.

Reading apps (KOReader, Thorium, Moon+ Reader, Panels, Chunky) only speak HTTP Basic, so they
never get the user's own password. Each user makes app passwords instead: random, shown once,
kept as a sha256 digest (like refresh tokens and recovery codes: they are long and random, so a
slow hash adds nothing, and apps send one with every request). They open only the read-only
feeds and downloads under /opds. Every check starts with `_claim`, which works like
`auth.claim_attempt` but on the user's own app-password count and lock (user.app_failed_logins,
app_locked_until): reader traffic never resets or spends the sign-in count, and a reader with a
stale password locks out only app passwords, never signing in.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..models import Credential, CredentialKind, ServerSetting, User
from . import auth

SETTING = "opds"
SCOPE = "opds"  # read the feeds and download what they list
MAX_APP_PASSWORDS = 50
MAX_NAME = 64
# No 0/o, 1/l/i: people type these into e-readers. 24 of 31 symbols is about 119 bits.
_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
_GROUPS, _GROUP_LENGTH = 6, 4


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


# -- the switch --------------------------------------------------------------------------------


async def enabled(session: AsyncSession) -> bool:
    """Off unless an admin turned it on. Kept in the database, so every replica agrees."""
    row = await session.get(ServerSetting, SETTING, populate_existing=True)
    return bool(row is not None and row.value.get("enabled"))


async def set_enabled(session: AsyncSession, value: bool) -> None:
    row = await session.get(ServerSetting, SETTING)
    if row is not None:
        row.value = {**row.value, "enabled": value}
        return
    session.add(ServerSetting(key=SETTING, value={"enabled": value}))
    try:
        await session.flush()
    except IntegrityError:  # another admin created it at the same moment: last write wins
        await session.rollback()
        row = await session.get(ServerSetting, SETTING)
        assert row is not None
        row.value = {**row.value, "enabled": value}


# -- app passwords -----------------------------------------------------------------------------


@dataclass(frozen=True)
class AppPassword:
    id: uuid.UUID
    name: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None


def _normalise(raw: str) -> str:
    """Apps and people add spaces, dashes or capitals; none of them count."""
    return "".join(ch for ch in raw.lower() if ch.isalnum())


def _digest(raw: str) -> str:
    return hashlib.sha256(_normalise(raw).encode()).hexdigest()


def _new_secret() -> str:
    symbols = "".join(secrets.choice(_ALPHABET) for _ in range(_GROUPS * _GROUP_LENGTH))
    return "-".join(symbols[i : i + _GROUP_LENGTH] for i in range(0, len(symbols), _GROUP_LENGTH))


def _view(cred: Credential) -> AppPassword:
    return AppPassword(
        id=cred.id,
        name=str(cred.data.get("name", "")),
        scopes=list(cred.data.get("scopes", [SCOPE])),
        created_at=cred.created_at,
        last_used_at=cred.used_at,
    )


async def _rows(session: AsyncSession, user_id: uuid.UUID) -> list[Credential]:
    rows = await session.scalars(
        select(Credential)
        .where(Credential.user_id == user_id, Credential.kind == CredentialKind.APP_PASSWORD)
        .order_by(Credential.created_at.desc(), Credential.id)
    )
    return list(rows.all())


async def list_app_passwords(session: AsyncSession, user: User) -> list[AppPassword]:
    return [_view(cred) for cred in await _rows(session, user.id)]


async def create_app_password(
    session: AsyncSession, user: User, name: str
) -> tuple[AppPassword, str]:
    """A new app password and its value, which is never shown again."""
    label = " ".join(name.split())
    if not label or len(label) > MAX_NAME:
        raise auth.InvalidInput(f"name the app password (1 to {MAX_NAME} characters)")
    await _lock_user(session, user.id)  # concurrent creations count one at a time
    count = await session.scalar(
        select(func.count())
        .select_from(Credential)
        .where(Credential.user_id == user.id, Credential.kind == CredentialKind.APP_PASSWORD)
    )
    if (count or 0) >= MAX_APP_PASSWORDS:
        raise auth.Conflict(f"you have {MAX_APP_PASSWORDS} app passwords: revoke one first")
    raw = _new_secret()
    cred = Credential(
        user_id=user.id,
        kind=CredentialKind.APP_PASSWORD,
        secret=_digest(raw),
        data={"name": label, "scopes": [SCOPE]},
    )
    session.add(cred)
    await session.flush()
    return _view(cred), raw


async def revoke_app_password(session: AsyncSession, user: User, app_id: uuid.UUID) -> bool:
    cred = await session.scalar(
        select(Credential).where(
            Credential.id == app_id,
            Credential.user_id == user.id,
            Credential.kind == CredentialKind.APP_PASSWORD,
        )
    )
    if cred is None:
        return False
    await session.delete(cred)
    return True


async def _lock_user(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Take the user's row lock (PostgreSQL, MariaDB) or SQLite's write lock until commit."""
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(app_failed_logins=User.app_failed_logins)
        .execution_options(synchronize_session=False)
    )


async def _claim(session: AsyncSession, name: str) -> User | None:
    """`auth.claim_attempt` for app passwords, on their own count and lock: count the attempt
    before the check, holding the user's row lock, and refuse while locked."""
    where = User.username == name
    counted = await session.execute(
        update(User)
        .where(where, User.is_active)
        .values(app_failed_logins=User.app_failed_logins + 1)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(counted) == 0:
        return None
    user = (
        await session.execute(select(User).where(where).execution_options(populate_existing=True))
    ).scalar_one()
    now = utcnow()
    if user.app_locked_until is not None and user.app_locked_until > now:
        user.app_failed_logins = 0
        raise auth.LockedOut(user.app_locked_until)
    if user.app_failed_logins > auth.MAX_FAILURES:
        user.app_failed_logins = 0
        user.app_locked_until = now + auth.LOCKOUT
        raise auth.LockedOut(user.app_locked_until)
    return user


async def authenticate(session: AsyncSession, username: str, raw: str, scope: str) -> User:
    """The active user whose app password this is, for `scope`. The caller commits, on failure
    too, so the attempt is counted. The user's own password is never accepted here.

    Attempts count on the user's app-password count, never the sign-in one. A success takes back
    only its own attempt: it doesn't wipe failures, so a reader's steady traffic can't cover for
    someone guessing alongside it."""
    user = await _claim(session, username.strip().lower())  # raises LockedOut
    if user is None:
        raise auth.LoginFailed()
    digest = _digest(raw)
    for cred in await _rows(session, user.id):
        if secrets.compare_digest(cred.secret, digest) and scope in cred.data.get("scopes", []):
            user.app_failed_logins = max(0, user.app_failed_logins - 1)
            cred.used_at = utcnow()
            return user
    raise auth.LoginFailed()
