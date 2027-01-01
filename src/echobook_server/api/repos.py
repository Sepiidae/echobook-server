"""/api/v1/repos: libraries and who they're shared with."""

import uuid

from fastapi import APIRouter, Request, status

from ..config import Settings, dlna_shares_repo
from ..models import Permission, RepoShare, StorageLocation
from ..services import repos
from .deps import Box, CurrentUser, Session
from .errors import service_errors
from .schemas import NewRepo, NewShare, RepoOut, RepoPatch, ShareOut, SharePatch

router = APIRouter(prefix="/api/v1/repos", tags=["repos"])


def _out(request: Request, acc: repos.RepoAccess) -> RepoOut:
    settings: Settings = request.app.state.settings
    repo = acc.repo
    return RepoOut(
        id=repo.id,
        name=repo.name,
        slug=repo.slug,
        description=repo.description,
        owner_user_id=repo.owner_user_id,
        owner_org_id=repo.owner_org_id,
        location_id=repo.location_id,
        path=repo.path,
        path_template=repo.path_template,
        dlna_enabled=repo.dlna_enabled,
        dlna_active=dlna_shares_repo(settings, repo.dlna_enabled),
        my_permission=acc.permission.value,
        created_at=repo.created_at,
        auto_approve=repo.auto_approve,
    )


def _share_out(row: RepoShare, label: str) -> ShareOut:
    return ShareOut(
        id=row.id,
        user_id=row.user_id,
        group_id=row.group_id,
        label=label,
        permission=Permission(row.permission).value,
    )


@router.get("")
async def list_repos(request: Request, user: CurrentUser, session: Session) -> list[RepoOut]:
    """Repos you own, your organizations' repos, and repos shared with you."""
    return [_out(request, acc) for acc in await repos.visible_repos(session, user)]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_repo(
    body: NewRepo, request: Request, user: CurrentUser, session: Session, box: Box
) -> RepoOut:
    """Add a repo on a storage location you've been given space on. For an organization's repo,
    set org_id (organization admins)."""
    async with service_errors(session):
        repo = await repos.create_repo(
            session,
            box,
            user,
            body.name,
            body.location_id,
            body.org_id,
            body.description,
            body.path_template,
        )
    await session.commit()
    location = await session.get(StorageLocation, repo.location_id)
    if location is not None:
        await repos.make_folder(box, location, repo)
    return _out(request, repos.RepoAccess(repo, Permission.MANAGE))


@router.get("/{repo_id}")
async def get_repo(
    repo_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> RepoOut:
    async with service_errors(session):
        return _out(request, await repos.access(session, user, repo_id))


@router.patch("/{repo_id}")
async def update_repo(
    repo_id: uuid.UUID, body: RepoPatch, request: Request, user: CurrentUser, session: Session
) -> RepoOut:
    """Change a repo's settings (manage permission). Its folder and slug stay the same."""
    async with service_errors(session):
        acc = await repos.access(session, user, repo_id, Permission.MANAGE)
        if body.name is not None:
            acc.repo.name = repos.check_name(body.name)
        if body.description is not None:
            acc.repo.description = body.description.strip()
        if body.path_template is not None:
            acc.repo.path_template = repos.check_path_template(body.path_template)
        if body.dlna_enabled is not None:
            acc.repo.dlna_enabled = body.dlna_enabled
        if body.auto_approve is not None:
            acc.repo.auto_approve = body.auto_approve
    await session.commit()
    return _out(request, acc)


@router.delete("/{repo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_repo(repo_id: uuid.UUID, user: CurrentUser, session: Session) -> None:
    """Forget a repo (manage permission). Its files are left on the storage location."""
    async with service_errors(session):
        acc = await repos.access(session, user, repo_id, Permission.MANAGE)
    await session.delete(acc.repo)
    await session.commit()


@router.get("/{repo_id}/shares")
async def list_shares(repo_id: uuid.UUID, user: CurrentUser, session: Session) -> list[ShareOut]:
    async with service_errors(session):
        await repos.access(session, user, repo_id, Permission.MANAGE)
    return [_share_out(row, label) for row, label in await repos.shares(session, repo_id)]


@router.post("/{repo_id}/shares", status_code=status.HTTP_201_CREATED)
async def add_share(
    repo_id: uuid.UUID, body: NewShare, user: CurrentUser, session: Session
) -> ShareOut:
    """Share with a user (by username) or with a group of an organization you're in."""
    async with service_errors(session):
        acc = await repos.access(session, user, repo_id, Permission.MANAGE)
        row = await repos.share(
            session, user, acc.repo, Permission(body.permission), body.username, body.group_id
        )
    await session.commit()
    label = next(lbl for r, lbl in await repos.shares(session, repo_id) if r.id == row.id)
    return _share_out(row, label)


@router.patch("/{repo_id}/shares/{share_id}")
async def update_share(
    repo_id: uuid.UUID, share_id: uuid.UUID, body: SharePatch, user: CurrentUser, session: Session
) -> ShareOut:
    async with service_errors(session):
        await repos.access(session, user, repo_id, Permission.MANAGE)
        row = await repos.get_share(session, repo_id, share_id)
        row.permission = Permission(body.permission)
    await session.commit()
    label = next(lbl for r, lbl in await repos.shares(session, repo_id) if r.id == row.id)
    return _share_out(row, label)


@router.delete("/{repo_id}/shares/{share_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_share(
    repo_id: uuid.UUID, share_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    async with service_errors(session):
        await repos.access(session, user, repo_id, Permission.MANAGE)
        row = await repos.get_share(session, repo_id, share_id)
    await session.delete(row)
    await session.commit()
