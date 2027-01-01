"""/api/v1/orgs: organizations, their members and groups."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, HTTPException, status

from ..models import Group, OrgRole
from ..services import auth, orgs
from .deps import AdminUser, CurrentUser, Session, http_error
from .schemas import (
    GroupIn,
    GroupMemberOut,
    GroupOut,
    MemberOut,
    NewMember,
    NewOrg,
    OrgOut,
    OrgPatch,
    RoleChange,
)

router = APIRouter(prefix="/api/v1/orgs", tags=["organizations"])


@asynccontextmanager
async def _errors(session: Session) -> AsyncIterator[None]:
    """Turn service errors into HTTP errors, undoing the request's changes."""
    try:
        yield
    except orgs.NotFound:
        await session.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found") from None
    except orgs.Forbidden as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    except auth.AuthError as exc:
        await session.rollback()
        raise http_error(exc) from None


def _org_out(acc: orgs.Access) -> OrgOut:
    org = acc.org
    return OrgOut(
        id=org.id,
        slug=org.slug,
        name=org.name,
        require_mfa=org.require_mfa,
        my_role=acc.role,
        created_at=org.created_at,
    )


async def _access(session: Session, user: CurrentUser, org_id: uuid.UUID) -> orgs.Access:
    async with _errors(session):
        return await orgs.access(session, user, org_id)


@router.get("")
async def list_orgs(user: CurrentUser, session: Session) -> list[OrgOut]:
    """Organizations you belong to (administrators see all of them)."""
    return [
        _org_out(orgs.Access(org, role, user.is_admin))
        for org, role in await orgs.orgs_for(session, user)
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_org(body: NewOrg, admin: AdminUser, session: Session) -> OrgOut:
    """Create an organization (administrators only). You become its owner."""
    async with _errors(session):
        org = await orgs.create_org(session, body.name, body.slug, admin)
    await session.commit()
    return _org_out(orgs.Access(org, OrgRole.OWNER, True))


@router.get("/{org_id}")
async def get_org(org_id: uuid.UUID, user: CurrentUser, session: Session) -> OrgOut:
    return _org_out(await _access(session, user, org_id))


@router.patch("/{org_id}")
async def update_org(
    org_id: uuid.UUID, body: OrgPatch, user: CurrentUser, session: Session
) -> OrgOut:
    """Rename (organization admins) or require two-factor sign-in for members (owners)."""
    acc = await _access(session, user, org_id)
    async with _errors(session):
        if body.name is not None:
            orgs.require(acc, OrgRole.ADMIN)
            acc.org.name = orgs.normalise_name(body.name)
        if body.require_mfa is not None:
            orgs.require(acc, OrgRole.OWNER)
            acc.org.require_mfa = body.require_mfa
    await session.commit()
    return _org_out(acc)


@router.delete("/{org_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_org(org_id: uuid.UUID, user: CurrentUser, session: Session) -> None:
    """Delete an organization, its memberships and groups (owners)."""
    acc = await _access(session, user, org_id)
    async with _errors(session):
        orgs.require(acc, OrgRole.OWNER)
    await session.delete(acc.org)
    await session.commit()


# -- members -----------------------------------------------------------------------------------


@router.get("/{org_id}/members")
async def list_members(org_id: uuid.UUID, user: CurrentUser, session: Session) -> list[MemberOut]:
    await _access(session, user, org_id)
    return [
        MemberOut(user_id=u.id, username=u.username, display_name=u.display_name, role=role)
        for u, role in await orgs.members(session, org_id)
    ]


@router.post("/{org_id}/members", status_code=status.HTTP_201_CREATED)
async def add_member(
    org_id: uuid.UUID, body: NewMember, user: CurrentUser, session: Session
) -> MemberOut:
    """Add a user by username (organization admins; only owners can add owners)."""
    acc = await _access(session, user, org_id)
    async with _errors(session):
        member, role = await orgs.add_member(session, acc, body.username, OrgRole(body.role))
    await session.commit()
    return MemberOut(
        user_id=member.id, username=member.username, display_name=member.display_name, role=role
    )


@router.patch("/{org_id}/members/{user_id}")
async def change_role(
    org_id: uuid.UUID, user_id: uuid.UUID, body: RoleChange, user: CurrentUser, session: Session
) -> MemberOut:
    acc = await _access(session, user, org_id)
    async with _errors(session):
        member = await orgs.set_role(session, acc, user_id, OrgRole(body.role))
    await session.commit()
    target = next(u for u, _ in await orgs.members(session, org_id) if u.id == member.user_id)
    return MemberOut(
        user_id=target.id,
        username=target.username,
        display_name=target.display_name,
        role=member.role,
    )


@router.delete("/{org_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    org_id: uuid.UUID, user_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    """Remove a member, or leave the organization (your own user id)."""
    acc = await _access(session, user, org_id)
    async with _errors(session):
        await orgs.remove_member(session, acc, user_id, user)
    await session.commit()


# -- groups ------------------------------------------------------------------------------------


@router.get("/{org_id}/groups")
async def list_groups(org_id: uuid.UUID, user: CurrentUser, session: Session) -> list[GroupOut]:
    await _access(session, user, org_id)
    return [
        GroupOut(id=g.id, name=g.name, member_count=n)
        for g, n in await orgs.groups(session, org_id)
    ]


@router.post("/{org_id}/groups", status_code=status.HTTP_201_CREATED)
async def create_group(
    org_id: uuid.UUID, body: GroupIn, user: CurrentUser, session: Session
) -> GroupOut:
    acc = await _access(session, user, org_id)
    async with _errors(session):
        group = await orgs.create_group(session, acc, body.name)
    await session.commit()
    return GroupOut(id=group.id, name=group.name, member_count=0)


async def _group_action(
    session: Session,
    user: CurrentUser,
    org_id: uuid.UUID,
    group_id: uuid.UUID,
    action: Callable[[orgs.Access, Group], Awaitable[None]],
) -> None:
    acc = await _access(session, user, org_id)
    async with _errors(session):
        group = await orgs.get_group(session, org_id, group_id)
        await action(acc, group)
    await session.commit()


@router.patch("/{org_id}/groups/{group_id}")
async def rename_group(
    org_id: uuid.UUID, group_id: uuid.UUID, body: GroupIn, user: CurrentUser, session: Session
) -> GroupOut:
    async def rename(acc: orgs.Access, group: Group) -> None:
        await orgs.rename_group(session, acc, group, body.name)

    await _group_action(session, user, org_id, group_id, rename)
    for group, n in await orgs.groups(session, org_id):
        if group.id == group_id:
            return GroupOut(id=group.id, name=group.name, member_count=n)
    raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")


@router.delete("/{org_id}/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group(
    org_id: uuid.UUID, group_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    async def remove(acc: orgs.Access, group: Group) -> None:
        orgs.require(acc, OrgRole.ADMIN)
        await session.delete(group)

    await _group_action(session, user, org_id, group_id, remove)


@router.get("/{org_id}/groups/{group_id}/members")
async def list_group_members(
    org_id: uuid.UUID, group_id: uuid.UUID, user: CurrentUser, session: Session
) -> list[GroupMemberOut]:
    await _access(session, user, org_id)
    async with _errors(session):
        await orgs.get_group(session, org_id, group_id)
    return [
        GroupMemberOut(user_id=u.id, username=u.username, display_name=u.display_name)
        for u in await orgs.group_members(session, group_id)
    ]


@router.put("/{org_id}/groups/{group_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def add_group_member(
    org_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    """Put an organization member in a group (organization admins)."""

    async def add(acc: orgs.Access, group: Group) -> None:
        await orgs.add_to_group(session, acc, group, user_id)

    await _group_action(session, user, org_id, group_id, add)


@router.delete(
    "/{org_id}/groups/{group_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_group_member(
    org_id: uuid.UUID, group_id: uuid.UUID, user_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    async def remove(acc: orgs.Access, group: Group) -> None:
        await orgs.remove_from_group(session, acc, group, user_id)

    await _group_action(session, user, org_id, group_id, remove)
