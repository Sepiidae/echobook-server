"""Where book files live (storage locations) and who may use them (grants)."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class StorageKind(StrEnum):
    FS = "fs"  # a directory on the server; only server admins may create these
    # Later (M3): sftp, s3, gcs, gdrive, azblob


class StorageLocation(IdMixin, TimestampMixin, Base):
    """An OpenDAL operator. `config` holds the non-secret settings (root path, bucket, region);
    credentials are sealed in `secrets_sealed`. With no owner it is a *server* location, which
    only admins create and grant."""

    __tablename__ = "storage_location"
    __table_args__ = (
        CheckConstraint("owner_user_id IS NULL OR owner_org_id IS NULL", name="one_owner_at_most"),
    )

    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    config: Mapped[dict[str, Any]]
    secrets_sealed: Mapped[str | None] = mapped_column(Text)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    owner_org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    quota_bytes: Mapped[int | None] = mapped_column(BigInteger)  # whole location; None: no limit
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    healthy: Mapped[bool] = mapped_column(default=False)
    last_checked_at: Mapped[datetime | None]
    last_error: Mapped[str] = mapped_column(Text, default="")


class StorageGrant(IdMixin, TimestampMixin, Base):
    """Lets a user, a group or a whole organization keep repos on a server location, up to a
    quota. Exactly one of the principal columns is set."""

    __tablename__ = "storage_grant"
    __table_args__ = (
        CheckConstraint(
            "(CASE WHEN user_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN group_id IS NULL THEN 0 ELSE 1 END)"
            " + (CASE WHEN org_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="one_principal",
        ),
        # One grant per principal and location. (NULLs never collide, so each works alone.)
        UniqueConstraint("location_id", "user_id"),
        UniqueConstraint("location_id", "group_id"),
        UniqueConstraint("location_id", "org_id"),
    )

    location_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("storage_location.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_group.id", ondelete="CASCADE"), index=True
    )
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    quota_bytes: Mapped[int | None] = mapped_column(BigInteger)  # None: up to the location's
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL")
    )
