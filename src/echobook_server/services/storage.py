"""Storage locations and grants: who may keep books where, and how much."""

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..models import (
    Group,
    GroupMember,
    Organization,
    OrgMember,
    StorageGrant,
    StorageKind,
    StorageLocation,
    User,
)
from ..security.crypto import SecretBox
from ..storage import backends
from .auth import Conflict, InvalidInput, mfa_enabled
from .orgs import Forbidden, NotFound


@dataclass(frozen=True)
class Principal:
    """Exactly one of these is set."""

    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None
    org_id: uuid.UUID | None = None


def _check_quota(quota: int | None) -> int | None:
    if quota is not None and quota < 0:
        raise InvalidInput("a quota can't be negative")
    return quota


async def check(session: AsyncSession, box: SecretBox, location: StorageLocation) -> None:
    """Probe the location and record the result."""
    try:
        error = await backends.probe(backends.operator(location, box))
    except backends.StorageConfigError as exc:
        error = str(exc)
    location.healthy = error is None
    location.last_error = error or ""
    location.last_checked_at = utcnow()


async def create_server_location(
    session: AsyncSession,
    box: SecretBox,
    name: str,
    kind: str,
    config: dict[str, Any],
    quota_bytes: int | None,
) -> StorageLocation:
    """A server location (admins only, checked by the caller). It must pass the probe."""
    try:
        clean = backends.validate_config(kind, config)
    except backends.StorageConfigError as exc:
        raise InvalidInput(str(exc)) from None
    value = name.strip()
    if not value or len(value) > 128:
        raise InvalidInput("the name must be 1 to 128 characters")
    location = StorageLocation(
        name=value, kind=StorageKind(kind), config=clean, quota_bytes=_check_quota(quota_bytes)
    )
    await check(session, box, location)
    if not location.healthy:
        raise InvalidInput(f"the server can't use that location: {location.last_error}")
    session.add(location)
    await session.flush()
    return location


async def get_location(session: AsyncSession, location_id: uuid.UUID) -> StorageLocation:
    location = await session.get(StorageLocation, location_id)
    if location is None:
        raise NotFound()
    return location


async def _my_groups_and_orgs(session: AsyncSession, user: User) -> tuple[Any, Any]:
    """Subqueries for the user's groups and organizations. An organization that requires
    two-factor sign-in (and its groups) counts only once the user has turned it on."""
    my_groups = (
        select(GroupMember.group_id)
        .join(Group, Group.id == GroupMember.group_id)
        .where(GroupMember.user_id == user.id)
    )
    my_orgs = select(OrgMember.org_id).where(OrgMember.user_id == user.id)
    if not await mfa_enabled(session, user):
        strict = select(Organization.id).where(Organization.require_mfa)
        my_groups = my_groups.where(Group.org_id.not_in(strict))
        my_orgs = my_orgs.where(OrgMember.org_id.not_in(strict))
    return my_groups, my_orgs


async def _principal_filter(session: AsyncSession, user: User) -> Any:
    """Grants that apply to a user: to them, to a group they're in, to an org they're in."""
    my_groups, my_orgs = await _my_groups_and_orgs(session, user)
    return or_(
        StorageGrant.user_id == user.id,
        StorageGrant.group_id.in_(my_groups),
        StorageGrant.org_id.in_(my_orgs),
    )


async def visible_locations(session: AsyncSession, user: User) -> list[StorageLocation]:
    """Admins see every location; others see what they own or have been granted."""
    query = select(StorageLocation).order_by(StorageLocation.name)
    if not user.is_admin:
        granted = select(StorageGrant.location_id).where(await _principal_filter(session, user))
        query = query.where(
            or_(StorageLocation.owner_user_id == user.id, StorageLocation.id.in_(granted))
        )
    return list((await session.scalars(query)).all())


async def visible_location(
    session: AsyncSession, user: User, location_id: uuid.UUID
) -> StorageLocation:
    for location in await visible_locations(session, user):
        if location.id == location_id:
            return location
    raise NotFound()


async def grants(session: AsyncSession, location_id: uuid.UUID) -> list[StorageGrant]:
    rows = await session.scalars(
        select(StorageGrant)
        .where(StorageGrant.location_id == location_id)
        .order_by(StorageGrant.created_at)
    )
    return list(rows.all())


async def grant(
    session: AsyncSession,
    location: StorageLocation,
    principal: Principal,
    quota_bytes: int | None,
    granted_by: User,
) -> StorageGrant:
    if location.owner_user_id or location.owner_org_id:
        raise Conflict("only server locations are granted; an owned location is its owner's")
    chosen = [p for p in (principal.user_id, principal.group_id, principal.org_id) if p]
    if len(chosen) != 1:
        raise InvalidInput("grant to exactly one of a user, a group or an organization")
    if principal.user_id and await session.get(User, principal.user_id) is None:
        raise NotFound()
    if principal.group_id and await session.get(Group, principal.group_id) is None:
        raise NotFound()
    if principal.org_id and await session.get(Organization, principal.org_id) is None:
        raise NotFound()
    row = StorageGrant(
        location_id=location.id,
        user_id=principal.user_id,
        group_id=principal.group_id,
        org_id=principal.org_id,
        quota_bytes=_check_quota(quota_bytes),
        granted_by=granted_by.id,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        raise Conflict("that already has a grant on this location: change its quota") from None
    return row


async def get_grant(
    session: AsyncSession, location_id: uuid.UUID, grant_id: uuid.UUID
) -> StorageGrant:
    row = await session.get(StorageGrant, grant_id)
    if row is None or row.location_id != location_id:
        raise NotFound()
    return row


def set_grant_quota(row: StorageGrant, quota_bytes: int | None) -> None:
    row.quota_bytes = _check_quota(quota_bytes)


async def grant_for_repo(
    session: AsyncSession,
    user: User,
    location: StorageLocation,
    org_id: uuid.UUID | None = None,
) -> StorageGrant | None:
    """The grant that pays for a repo on a location, or Forbidden if there is none.

    A personal repo (org_id None) may use a location the user owns (no grant needed, None is
    returned), or one granted to the user or to a group they're in. An organization's repo may
    use one the organization owns, or one granted to the organization or to one of its groups.
    Server admins are not exempt: they grant themselves storage like anyone else."""
    if org_id is None:
        if location.owner_user_id == user.id:
            return None
        my_groups, _ = await _my_groups_and_orgs(session, user)
        where = or_(StorageGrant.user_id == user.id, StorageGrant.group_id.in_(my_groups))
    else:
        if location.owner_org_id == org_id:
            return None
        where = or_(
            StorageGrant.org_id == org_id,
            StorageGrant.group_id.in_(select(Group.id).where(Group.org_id == org_id)),
        )
    rows = await session.scalars(
        select(StorageGrant)
        .where(StorageGrant.location_id == location.id, where)
        .order_by(StorageGrant.user_id.is_(None), StorageGrant.created_at)
    )
    first = rows.first()
    if first is None:
        raise Forbidden("you haven't been given space on that storage location")
    return first


def has_room(location: StorageLocation, row: StorageGrant | None, extra_bytes: int) -> bool:
    """Whether `extra_bytes` more fit within the location's and the grant's quotas."""
    if (
        location.quota_bytes is not None
        and location.used_bytes + extra_bytes > location.quota_bytes
    ):
        return False
    return not (
        row is not None
        and row.quota_bytes is not None
        and row.used_bytes + extra_bytes > row.quota_bytes
    )


async def add_default_library(
    session: AsyncSession, box: SecretBox, root: Path, admin: User
) -> StorageLocation:
    """The "Server library" made at first setup, granted to the first administrator without a
    quota. It is recorded even if the probe fails (for example a read-only disk), so the admin
    sees the error and can fix it."""
    location = StorageLocation(
        name="Server library", kind=StorageKind.FS, config={"root": str(root)}
    )
    await check(session, box, location)
    session.add(location)
    await session.flush()
    session.add(StorageGrant(location_id=location.id, user_id=admin.id, granted_by=admin.id))
    await session.flush()
    return location
