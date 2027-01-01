"""Organizations (families, clubs, teams), their members and groups."""

import uuid
from enum import StrEnum

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class OrgRole(StrEnum):
    OWNER = "owner"  # everything, including roles and deleting the organization
    ADMIN = "admin"  # members (except owners) and groups
    MEMBER = "member"

    @property
    def rank(self) -> int:
        return {OrgRole.MEMBER: 0, OrgRole.ADMIN: 1, OrgRole.OWNER: 2}[self]


class Organization(IdMixin, TimestampMixin, Base):
    __tablename__ = "organization"

    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    require_mfa: Mapped[bool] = mapped_column(default=False)


class OrgMember(IdMixin, TimestampMixin, Base):
    __tablename__ = "org_member"
    __table_args__ = (UniqueConstraint("org_id", "user_id"),)

    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organization.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default=OrgRole.MEMBER)


class Group(IdMixin, TimestampMixin, Base):
    """A named set of an organization's members, to share repos and storage with at once.
    (The table isn't called `group`: that is an SQL keyword.)"""

    __tablename__ = "user_group"
    __table_args__ = (UniqueConstraint("org_id", "name"),)

    org_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organization.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))


class GroupMember(IdMixin, Base):
    __tablename__ = "group_member"
    __table_args__ = (UniqueConstraint("group_id", "user_id"),)

    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_group.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
