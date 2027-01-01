"""Organizations and groups: who may see and change what."""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Group, GroupMember, Organization, OrgMember, OrgRole, User
from .auth import Conflict, InvalidInput, mfa_enabled

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class MfaRequired(Forbidden):
    def __init__(self) -> None:
        super().__init__("this organization requires two-factor sign-in: turn it on first")


@dataclass(frozen=True)
class Access:
    """What the current user may do in one organization."""

    org: Organization
    role: OrgRole | None  # None: not a member (a server admin looking in)
    server_admin: bool

    def at_least(self, role: OrgRole) -> bool:
        return self.server_admin or (self.role is not None and self.role.rank >= role.rank)


def normalise_slug(slug: str) -> str:
    value = slug.strip().lower()
    if not SLUG_RE.match(value):
        raise InvalidInput("a slug is 2 to 64 lower-case letters, digits and dashes")
    return value


def normalise_name(name: str, what: str = "name") -> str:
    value = name.strip()
    if not value or len(value) > 128:
        raise InvalidInput(f"the {what} must be 1 to 128 characters")
    return value


async def access(session: AsyncSession, user: User, org_id: uuid.UUID) -> Access:
    """The user's access to an organization. Outsiders get NotFound, so they can't probe for
    organizations. Members of an org that requires MFA get MfaRequired until they turn it on."""
    org = await session.get(Organization, org_id)
    if org is None:
        raise NotFound()
    role = await session.scalar(
        select(OrgMember.role).where(OrgMember.org_id == org_id, OrgMember.user_id == user.id)
    )
    if role is None and not user.is_admin:
        raise NotFound()
    result = Access(org, OrgRole(role) if role else None, user.is_admin)
    if org.require_mfa and result.role is not None and not await mfa_enabled(session, user):
        raise MfaRequired()
    return result


def require(acc: Access, role: OrgRole) -> None:
    if not acc.at_least(role):
        raise Forbidden(f"you need to be an organization {role} to do that")


async def create_org(session: AsyncSession, name: str, slug: str, owner: User) -> Organization:
    value = normalise_slug(slug)
    if await session.scalar(select(Organization.id).where(Organization.slug == value)):
        raise Conflict("that slug is taken")
    org = Organization(name=normalise_name(name), slug=value)
    session.add(org)
    await _flush_unique(session, "that slug is taken")
    session.add(OrgMember(org_id=org.id, user_id=owner.id, role=OrgRole.OWNER))
    await session.flush()
    return org


async def orgs_for(session: AsyncSession, user: User) -> list[tuple[Organization, OrgRole | None]]:
    if user.is_admin:
        rows = await session.execute(
            select(Organization, OrgMember.role)
            .outerjoin(
                OrgMember, (OrgMember.org_id == Organization.id) & (OrgMember.user_id == user.id)
            )
            .order_by(Organization.name)
        )
    else:
        rows = await session.execute(
            select(Organization, OrgMember.role)
            .join(OrgMember, OrgMember.org_id == Organization.id)
            .where(OrgMember.user_id == user.id)
            .order_by(Organization.name)
        )
    return [(org, OrgRole(role) if role else None) for org, role in rows.all()]


async def members(session: AsyncSession, org_id: uuid.UUID) -> list[tuple[User, OrgRole]]:
    rows = await session.execute(
        select(User, OrgMember.role)
        .join(OrgMember, OrgMember.user_id == User.id)
        .where(OrgMember.org_id == org_id)
        .order_by(User.username)
    )
    return [(user, OrgRole(role)) for user, role in rows.all()]


async def _membership(session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID) -> OrgMember:
    member = await session.scalar(
        select(OrgMember).where(OrgMember.org_id == org_id, OrgMember.user_id == user_id)
    )
    if member is None:
        raise NotFound()
    return member


async def _lock_owners(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Lock the owners' rows (PostgreSQL, MariaDB) before a change that could remove one."""
    await session.execute(
        select(OrgMember.id)
        .where(OrgMember.org_id == org_id, OrgMember.role == OrgRole.OWNER)
        .with_for_update()
    )


async def _ensure_an_owner_remains(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Re-checked after the change, in the same transaction (see auth.ensure_an_admin_remains)."""
    await session.flush()
    count = await session.scalar(
        select(func.count())
        .select_from(OrgMember)
        .where(OrgMember.org_id == org_id, OrgMember.role == OrgRole.OWNER)
    )
    if not count:
        raise Conflict("an organization needs at least one owner")


async def _flush_unique(session: AsyncSession, message: str) -> None:
    """Flush, turning a unique-constraint race with a concurrent request into a Conflict."""
    try:
        await session.flush()
    except IntegrityError:
        raise Conflict(message) from None


def _check_can_assign(acc: Access, current: OrgRole | None, new: OrgRole | None) -> None:
    """Admins manage members and admins; only owners (or server admins) touch owners."""
    touches_owner = OrgRole.OWNER in (current, new)
    require(acc, OrgRole.OWNER if touches_owner else OrgRole.ADMIN)


async def add_member(
    session: AsyncSession, acc: Access, username: str, role: OrgRole
) -> tuple[User, OrgRole]:
    _check_can_assign(acc, None, role)
    user = await session.scalar(select(User).where(User.username == username.strip().lower()))
    if user is None or not user.is_active:
        raise NotFound()
    if await session.scalar(
        select(OrgMember.id).where(OrgMember.org_id == acc.org.id, OrgMember.user_id == user.id)
    ):
        raise Conflict("that user is already a member")
    session.add(OrgMember(org_id=acc.org.id, user_id=user.id, role=role))
    await _flush_unique(session, "that user is already a member")
    return user, role


async def set_role(
    session: AsyncSession, acc: Access, user_id: uuid.UUID, role: OrgRole
) -> OrgMember:
    member = await _membership(session, acc.org.id, user_id)
    current = OrgRole(member.role)
    _check_can_assign(acc, current, role)
    demoting_owner = current == OrgRole.OWNER and role != OrgRole.OWNER
    if demoting_owner:
        await _lock_owners(session, acc.org.id)
    member.role = role
    if demoting_owner:
        await _ensure_an_owner_remains(session, acc.org.id)
    return member


async def remove_member(
    session: AsyncSession, acc: Access, user_id: uuid.UUID, acting: User
) -> None:
    """Remove a member (or leave, when it's yourself). They leave the org's groups too."""
    member = await _membership(session, acc.org.id, user_id)
    current = OrgRole(member.role)
    if user_id != acting.id:
        _check_can_assign(acc, current, None)
    if current == OrgRole.OWNER:
        await _lock_owners(session, acc.org.id)
    group_ids = select(Group.id).where(Group.org_id == acc.org.id)
    await session.execute(
        delete(GroupMember).where(
            GroupMember.user_id == user_id, GroupMember.group_id.in_(group_ids)
        )
    )
    await session.delete(member)
    if current == OrgRole.OWNER:
        await _ensure_an_owner_remains(session, acc.org.id)


# -- groups ------------------------------------------------------------------------------------


async def groups(session: AsyncSession, org_id: uuid.UUID) -> list[tuple[Group, int]]:
    counts = (
        select(GroupMember.group_id, func.count().label("n"))
        .group_by(GroupMember.group_id)
        .subquery()
    )
    rows = await session.execute(
        select(Group, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.group_id == Group.id)
        .where(Group.org_id == org_id)
        .order_by(Group.name)
    )
    return [(group, int(n)) for group, n in rows.all()]


async def get_group(session: AsyncSession, org_id: uuid.UUID, group_id: uuid.UUID) -> Group:
    group = await session.get(Group, group_id)
    if group is None or group.org_id != org_id:
        raise NotFound()
    return group


async def create_group(session: AsyncSession, acc: Access, name: str) -> Group:
    require(acc, OrgRole.ADMIN)
    value = normalise_name(name, "group name")
    if await session.scalar(
        select(Group.id).where(Group.org_id == acc.org.id, Group.name == value)
    ):
        raise Conflict("there is already a group with that name")
    group = Group(org_id=acc.org.id, name=value)
    session.add(group)
    await _flush_unique(session, "there is already a group with that name")
    return group


async def rename_group(session: AsyncSession, acc: Access, group: Group, name: str) -> None:
    require(acc, OrgRole.ADMIN)
    value = normalise_name(name, "group name")
    if value != group.name and await session.scalar(
        select(Group.id).where(Group.org_id == acc.org.id, Group.name == value)
    ):
        raise Conflict("there is already a group with that name")
    group.name = value
    await _flush_unique(session, "there is already a group with that name")


async def group_members(session: AsyncSession, group_id: uuid.UUID) -> list[User]:
    rows = await session.scalars(
        select(User)
        .join(GroupMember, GroupMember.user_id == User.id)
        .where(GroupMember.group_id == group_id)
        .order_by(User.username)
    )
    return list(rows.all())


async def add_to_group(
    session: AsyncSession, acc: Access, group: Group, user_id: uuid.UUID
) -> None:
    """Only members of the organization can join its groups. Adding twice is harmless."""
    require(acc, OrgRole.ADMIN)
    await _membership(session, acc.org.id, user_id)
    if not await session.scalar(
        select(GroupMember.id).where(
            GroupMember.group_id == group.id, GroupMember.user_id == user_id
        )
    ):
        session.add(GroupMember(group_id=group.id, user_id=user_id))
        try:
            await session.flush()
        except IntegrityError:  # added by a concurrent request: that's the same outcome
            await session.rollback()


async def remove_from_group(
    session: AsyncSession, acc: Access, group: Group, user_id: uuid.UUID
) -> None:
    require(acc, OrgRole.ADMIN)
    result = await session.execute(
        delete(GroupMember).where(GroupMember.group_id == group.id, GroupMember.user_id == user_id)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        raise NotFound()
