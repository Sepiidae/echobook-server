"""/api/v1/storage: storage locations and grants."""

import uuid
from typing import Literal

from fastapi import APIRouter, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..models import Repo, StorageGrant, StorageLocation
from ..services import auth, storage
from .deps import AdminUser, Box, CurrentUser, Session
from .errors import service_errors
from .schemas import GrantOut, GrantPatch, NewGrant, NewStorage, StorageOut, StoragePatch

router = APIRouter(prefix="/api/v1/storage", tags=["storage"])


def _out(location: StorageLocation, admin: bool) -> StorageOut:
    """Only administrators see server paths and error details."""
    scope: Literal["server", "user", "org"] = "server"
    if location.owner_user_id:
        scope = "user"
    elif location.owner_org_id:
        scope = "org"
    return StorageOut(
        id=location.id,
        name=location.name,
        kind=location.kind,
        config=location.config if admin else None,
        scope=scope,
        quota_bytes=location.quota_bytes,
        used_bytes=location.used_bytes,
        healthy=location.healthy,
        last_checked_at=location.last_checked_at,
        last_error=location.last_error if admin else None,
    )


def _grant_out(row: StorageGrant) -> GrantOut:
    return GrantOut(
        id=row.id,
        user_id=row.user_id,
        group_id=row.group_id,
        org_id=row.org_id,
        quota_bytes=row.quota_bytes,
        used_bytes=row.used_bytes,
        created_at=row.created_at,
    )


@router.get("")
async def list_storage(user: CurrentUser, session: Session) -> list[StorageOut]:
    """Locations you can keep repos on (administrators see all of them)."""
    return [_out(loc, user.is_admin) for loc in await storage.visible_locations(session, user)]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_storage(
    body: NewStorage, _admin: AdminUser, session: Session, box: Box
) -> StorageOut:
    """Add a server location (administrators). It is checked by writing, reading and deleting a
    small file, and refused if that fails."""
    async with service_errors(session):
        location = await storage.create_server_location(
            session, box, body.name, body.kind, body.config, body.quota_bytes
        )
    await session.commit()
    return _out(location, True)


@router.get("/{location_id}")
async def get_storage(location_id: uuid.UUID, user: CurrentUser, session: Session) -> StorageOut:
    async with service_errors(session):
        return _out(await storage.visible_location(session, user, location_id), user.is_admin)


@router.patch("/{location_id}")
async def update_storage(
    location_id: uuid.UUID, body: StoragePatch, _admin: AdminUser, session: Session
) -> StorageOut:
    async with service_errors(session):
        location = await storage.get_location(session, location_id)
        if body.name is not None:
            name = body.name.strip()
            if not name:
                raise auth.InvalidInput("the name can't be empty")
            location.name = name
        if body.clear_quota:
            location.quota_bytes = None
        elif body.quota_bytes is not None:
            location.quota_bytes = body.quota_bytes
    await session.commit()
    return _out(location, True)


@router.post("/{location_id}/check")
async def check_storage(
    location_id: uuid.UUID, _admin: AdminUser, session: Session, box: Box
) -> StorageOut:
    """Probe the location again and record whether it works."""
    async with service_errors(session):
        location = await storage.get_location(session, location_id)
    await storage.check(session, box, location)
    await session.commit()
    return _out(location, True)


@router.delete("/{location_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_storage(location_id: uuid.UUID, _admin: AdminUser, session: Session) -> None:
    """Forget a location and its grants. The files in it are left alone. A location that still
    holds repos can't be deleted: move or delete the repos first."""
    in_use = auth.Conflict("repos are kept on that location: move or delete them first")
    async with service_errors(session):
        location = await storage.get_location(session, location_id)
        if await session.scalar(select(Repo.id).where(Repo.location_id == location.id).limit(1)):
            raise in_use
        await session.delete(location)
        try:
            await session.flush()
        except IntegrityError:  # a repo was added meanwhile
            raise in_use from None
    await session.commit()


@router.get("/{location_id}/grants")
async def list_grants(
    location_id: uuid.UUID, _admin: AdminUser, session: Session
) -> list[GrantOut]:
    async with service_errors(session):
        await storage.get_location(session, location_id)
    return [_grant_out(row) for row in await storage.grants(session, location_id)]


@router.post("/{location_id}/grants", status_code=status.HTTP_201_CREATED)
async def add_grant(
    location_id: uuid.UUID, body: NewGrant, admin: AdminUser, session: Session
) -> GrantOut:
    """Give a user, a group or an organization space on a server location."""
    async with service_errors(session):
        location = await storage.get_location(session, location_id)
        principal = storage.Principal(body.user_id, body.group_id, body.org_id)
        row = await storage.grant(session, location, principal, body.quota_bytes, admin)
    await session.commit()
    return _grant_out(row)


@router.patch("/{location_id}/grants/{grant_id}")
async def update_grant(
    location_id: uuid.UUID,
    grant_id: uuid.UUID,
    body: GrantPatch,
    _admin: AdminUser,
    session: Session,
) -> GrantOut:
    async with service_errors(session):
        row = await storage.get_grant(session, location_id, grant_id)
        if body.clear_quota:
            storage.set_grant_quota(row, None)
        elif body.quota_bytes is not None:
            storage.set_grant_quota(row, body.quota_bytes)
    await session.commit()
    return _grant_out(row)


@router.delete("/{location_id}/grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_grant(
    location_id: uuid.UUID, grant_id: uuid.UUID, _admin: AdminUser, session: Session
) -> None:
    async with service_errors(session):
        row = await storage.get_grant(session, location_id, grant_id)
    await session.delete(row)
    await session.commit()
