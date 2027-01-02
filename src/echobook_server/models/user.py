"""Users, their sign-in credentials and refresh tokens."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base, IdMixin, TimestampMixin


class User(IdMixin, TimestampMixin, Base):
    __tablename__ = "user_account"

    username: Mapped[str] = mapped_column(String(64), unique=True)  # stored lower case
    email: Mapped[str | None] = mapped_column(String(320), unique=True)  # stored lower case
    display_name: Mapped[str] = mapped_column(String(128), default="")
    is_admin: Mapped[bool] = mapped_column(default=False)  # server administrator
    is_active: Mapped[bool] = mapped_column(default=True)
    failed_logins: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None]
    # App passwords (OPDS readers) have their own count and lock, so reader traffic never resets
    # or spends the sign-in count, and a reader with a stale password can't lock out sign-in.
    app_failed_logins: Mapped[int] = mapped_column(default=0, server_default="0")
    app_locked_until: Mapped[datetime | None]

    credentials: Mapped[list["Credential"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class CredentialKind(StrEnum):
    PASSWORD = "password"  # secret: argon2id hash
    TOTP = "totp"  # secret: sealed base32 seed; data: {"confirmed": bool, "last_step": int}
    RECOVERY = "recovery"  # secret: sha256 of a one-time code; used_at once spent
    # secret: sha256 of a random app password; data: {"name": str, "scopes": ["opds"]};
    # used_at: last use. Read-only access for apps that only speak HTTP Basic (OPDS).
    APP_PASSWORD = "app_password"
    # Later: passkey (M3), oidc:<provider> (M3)


class Credential(IdMixin, TimestampMixin, Base):
    __tablename__ = "credential"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    secret: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    used_at: Mapped[datetime | None]

    user: Mapped[User] = relationship(back_populates="credentials")


class RefreshToken(IdMixin, Base):
    """One row per issued refresh token. Tokens rotate: each use marks the row used and issues a
    new one in the same family. Presenting a used token again revokes the whole family."""

    __tablename__ = "refresh_token"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    device_name: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
