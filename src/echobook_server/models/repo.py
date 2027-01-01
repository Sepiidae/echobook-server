"""Repos (libraries) and who they're shared with."""

import uuid
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin

DEFAULT_PATH_TEMPLATE = "{author_sort}/{series}/{series_index:02} - {title}"


class Permission(StrEnum):
    READ = "read"  # browse, read, listen, download
    WRITE = "write"  # also upload and edit metadata (through the web client)
    MANAGE = "manage"  # also settings, sharing and deleting

    @property
    def rank(self) -> int:
        return {Permission.READ: 0, Permission.WRITE: 1, Permission.MANAGE: 2}[self]


class Repo(IdMixin, TimestampMixin, Base):
    """A library belonging to one user or one organization, kept in a folder on a storage
    location: `users/<user id>/<slug>-<8 hex>` or `orgs/<org id>/<slug>-<8 hex>`. Ids, not names:
    a deleted user's folder must never be handed to a new user with the same name."""

    __tablename__ = "repo"
    __table_args__ = (
        CheckConstraint(
            "(owner_user_id IS NULL) <> (owner_org_id IS NULL)", name="exactly_one_owner"
        ),
        UniqueConstraint("owner_user_id", "slug"),
        UniqueConstraint("owner_org_id", "slug"),
    )

    name: Mapped[str] = mapped_column(String(128))
    slug: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    owner_org_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organization.id", ondelete="CASCADE"), index=True
    )
    # A location that holds repos can't be deleted (RESTRICT).
    location_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("storage_location.id", ondelete="RESTRICT"), index=True
    )
    # The grant that pays for the repo's space (None when the owner owns the location, or once
    # the grant has been withdrawn: then nothing more can be added until there's a new one).
    grant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("storage_grant.id", ondelete="SET NULL"), index=True
    )
    path: Mapped[str] = mapped_column(String(255), unique=True)  # folder within the location
    path_template: Mapped[str] = mapped_column(String(255), default=DEFAULT_PATH_TEMPLATE)
    # Shared over DLNA only when the server allows it too (config.dlna_shares_repo).
    dlna_enabled: Mapped[bool] = mapped_column(default=False)
    # Approve uploads without review when their metadata is confident and they duplicate nothing.
    auto_approve: Mapped[bool] = mapped_column(default=False, server_default=false())


class RepoShare(IdMixin, TimestampMixin, Base):
    __tablename__ = "repo_share"
    __table_args__ = (
        CheckConstraint("(user_id IS NULL) <> (group_id IS NULL)", name="one_principal"),
        UniqueConstraint("repo_id", "user_id"),
        UniqueConstraint("repo_id", "group_id"),
    )

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repo.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    group_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_group.id", ondelete="CASCADE"), index=True
    )
    permission: Mapped[str] = mapped_column(String(16), default=Permission.READ)
