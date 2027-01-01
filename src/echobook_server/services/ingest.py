"""Ingest as users drive it: upload a book in chunks, then review what the identify job proposes
and approve or reject it (ARCHITECTURE.md §2.4). The jobs are in `echobook_server.ingest.jobs`.

Every change of an item's status is a conditional `UPDATE ... WHERE status = ...` with a rowcount
check, so two reviewers (or a reviewer and a job) can't both act on one item."""

import asyncio
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import utcnow
from ..ingest import staging
from ..ingest.paths import safe_name, safe_relpath
from ..library.metadata import BookMetadata
from ..metadata import Format
from ..models import (
    ACTIVE,
    Book,
    BookStatus,
    IngestFile,
    IngestItem,
    IngestStatus,
    Job,
    Permission,
    Repo,
    StorageGrant,
    StorageLocation,
    User,
)
from . import jobs, repos
from .auth import Conflict, InvalidInput
from .orgs import Forbidden, NotFound

IDENTIFY = "ingest.identify"
ORGANIZE = "ingest.organize"
CLEANUP = "ingest.cleanup"
MOVE = "library.move"


class NoRoom(Exception):
    """Too big for the upload limit or for the space left. The message is safe to show."""


class OffsetMismatch(Exception):
    """A chunk that doesn't start where the file's received bytes end."""

    def __init__(self, received: int) -> None:
        super().__init__(f"the upload continues at byte {received}")
        self.received = received


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def allowed_formats(settings: Settings) -> set[str]:
    known = {f.value for f in Format if f != Format.UNKNOWN}
    chosen = {f.lower() for f in settings.ingest_formats}
    return (chosen & known) if chosen else known


# -- space -------------------------------------------------------------------------------------


async def _pending(session: AsyncSession, where: Any, exclude: uuid.UUID | None) -> int:
    """Bytes staged but not yet organised, on repos matching `where`."""
    stmt = (
        select(func.coalesce(func.sum(IngestItem.total_size), 0))
        .join(Repo, Repo.id == IngestItem.repo_id)
        .where(where, IngestItem.status.in_(ACTIVE))
    )
    if exclude is not None:
        stmt = stmt.where(IngestItem.id != exclude)
    return int(await session.scalar(stmt) or 0)


async def check_room(
    session: AsyncSession,
    repo: Repo,
    size: int,
    exclude: uuid.UUID | None = None,
    lock: bool = False,
) -> None:
    """NoRoom unless `size` more bytes fit on the repo's location and within its grant, counting
    what other uploads have staged but not yet organised. With `lock`, the location's row is
    locked first, so completions on one location are checked one at a time."""
    query = select(StorageLocation).where(StorageLocation.id == repo.location_id)
    if lock:
        query = query.with_for_update()
    location = await session.scalar(query.execution_options(populate_existing=True))
    if location is None:
        raise NotFound()
    grant = None
    if repo.grant_id is not None:
        grant = await session.get(StorageGrant, repo.grant_id, populate_existing=True)
    owns = (repo.owner_user_id and location.owner_user_id == repo.owner_user_id) or (
        repo.owner_org_id and location.owner_org_id == repo.owner_org_id
    )
    if grant is None and not owns:
        raise Forbidden("this repo's storage grant was withdrawn: ask an administrator for space")
    if location.quota_bytes is not None:
        pending = await _pending(session, Repo.location_id == location.id, exclude)
        if location.used_bytes + pending + size > location.quota_bytes:
            raise NoRoom("there isn't enough space left on the repo's storage location")
    if grant is not None and grant.quota_bytes is not None:
        pending = await _pending(session, Repo.grant_id == grant.id, exclude)
        if grant.used_bytes + pending + size > grant.quota_bytes:
            raise NoRoom("there isn't enough space left in your storage quota")


# -- uploads -----------------------------------------------------------------------------------


async def create_upload(
    session: AsyncSession,
    settings: Settings,
    user: User,
    repo_id: uuid.UUID,
    name: str,
    files: list[tuple[str, int]],
) -> IngestItem:
    """Start an upload of one book: a single file, or several (a folder of MP3s), each with its
    declared size. A zip of audio files is one file here; the identify job unpacks it."""
    acc = await repos.access(session, user, repo_id, Permission.WRITE)
    if not files:
        raise InvalidInput("an upload needs at least one file")
    if len(files) > settings.max_upload_files:
        raise InvalidInput(f"a book can have at most {settings.max_upload_files} files")
    total = 0
    paths: list[str] = []
    seen: set[str] = set()
    for raw_path, size in files:
        if size < 1:
            raise InvalidInput("empty files can't be uploaded")
        path = safe_relpath(raw_path)
        if path.casefold() in seen:
            raise InvalidInput(f"two files are both called {path!r}")
        seen.add(path.casefold())
        paths.append(path)
        total += size
    if total > settings.max_upload_bytes:
        raise NoRoom(f"a book can be at most {settings.max_upload_bytes} bytes")
    await check_room(session, acc.repo, total)
    item = IngestItem(
        repo_id=acc.repo.id,
        uploader_id=user.id,
        status=IngestStatus.UPLOADING,
        name=safe_name(name.strip() or paths[0], "upload")[:255],
        staging_path="",
        total_size=total,
        expires_at=utcnow() + timedelta(hours=settings.upload_expiry_hours),
    )
    session.add(item)
    await session.flush()
    item.staging_path = item.id.hex
    for position, (path, (_, size)) in enumerate(zip(paths, files, strict=True)):
        session.add(IngestFile(item_id=item.id, position=position, path=path, size=size))
    await session.flush()
    return item


async def _writable_item(
    session: AsyncSession, user: User, item_id: uuid.UUID, needed: Permission = Permission.WRITE
) -> tuple[IngestItem, repos.RepoAccess]:
    """An item in a repo the user may write to; NotFound otherwise."""
    item = await session.get(IngestItem, item_id, populate_existing=True)
    if item is None:
        raise NotFound()
    try:
        acc = await repos.access(session, user, item.repo_id, needed)
    except Forbidden:
        raise NotFound() from None
    return item, acc


async def _own_upload(session: AsyncSession, user: User, item_id: uuid.UUID) -> IngestItem:
    item, _ = await _writable_item(session, user, item_id)
    if item.uploader_id != user.id:
        raise NotFound()
    return item


async def files_of(session: AsyncSession, item_id: uuid.UUID) -> list[IngestFile]:
    rows = await session.scalars(
        select(IngestFile)
        .where(IngestFile.item_id == item_id)
        .order_by(IngestFile.position)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def write_chunk(
    session: AsyncSession,
    settings: Settings,
    user: User,
    item_id: uuid.UUID,
    position: int,
    offset: int,
    data: bytes,
) -> IngestFile:
    """Append a chunk to one file of an upload. The item and file rows are updated first,
    conditionally, which locks them until the commit: a second request for the same bytes waits,
    then finds the offset moved and gets OffsetMismatch. The caller commits."""
    item = await _own_upload(session, user, item_id)
    now = utcnow()
    touched = await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.UPLOADING)
        .values(expires_at=now + timedelta(hours=settings.upload_expiry_hours), updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(touched) != 1:
        await session.refresh(item)
        raise Conflict(f"the upload is {item.status}")
    end = offset + len(data)
    moved = await session.execute(
        update(IngestFile)
        .where(
            IngestFile.item_id == item_id,
            IngestFile.position == position,
            IngestFile.received == offset,
            IngestFile.size >= end,
        )
        .values(received=end)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(moved) != 1:
        row = await session.scalar(
            select(IngestFile)
            .where(IngestFile.item_id == item_id, IngestFile.position == position)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise NotFound()
        if row.received != offset:
            raise OffsetMismatch(row.received)
        raise InvalidInput(f"that chunk runs past the file's declared size ({row.size} bytes)")
    target = staging.file_path(settings.resolved_staging_dir(), item.staging_path, position)
    await asyncio.to_thread(staging.write_at, target, offset, data)
    row = await session.scalar(
        select(IngestFile)
        .where(IngestFile.item_id == item_id, IngestFile.position == position)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def complete(
    session: AsyncSession, user: User, item_id: uuid.UUID
) -> tuple[IngestItem, Job | None]:
    """Finish an upload: every file must be whole and the space still there. Queues the identify
    job. Completing twice is harmless. The caller commits."""
    item = await _own_upload(session, user, item_id)
    moved = await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.UPLOADING)
        .values(status=IngestStatus.IDENTIFYING, expires_at=None, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    if _rowcount(moved) != 1:
        await session.refresh(item)
        if item.status == IngestStatus.UPLOADING:  # pragma: no cover - the update just missed
            raise Conflict("try again")
        if item.status in (IngestStatus.FAILED, IngestStatus.REJECTED):
            raise Conflict(f"the upload is {item.status}")
        return item, None
    for row in await files_of(session, item_id):
        if row.received != row.size:
            raise Conflict(f"{row.path!r} has {row.received} of its {row.size} bytes")
    repo = await session.get(Repo, item.repo_id)
    assert repo is not None
    await check_room(session, repo, 0, lock=True)  # this item's bytes are already pending
    job = await jobs.enqueue(
        session,
        IDENTIFY,
        item.uploader_id,
        {"item_id": str(item.id)},
        repo_id=item.repo_id,
        message=f"Identify {item.name}",
    )
    item.job_id = job.id
    await session.flush()
    await session.refresh(item)
    return item, job


# -- review ------------------------------------------------------------------------------------


async def list_items(
    session: AsyncSession,
    user: User,
    repo_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[IngestItem], int]:
    """Items in repos the user may write to, oldest first."""
    if repo_id is not None:
        repo_ids = [(await repos.access(session, user, repo_id, Permission.WRITE)).repo.id]
    else:
        repo_ids = [
            acc.repo.id
            for acc in await repos.visible_repos(session, user)
            if acc.at_least(Permission.WRITE)
        ]
    if not repo_ids:
        return [], 0
    stmt = select(IngestItem).where(IngestItem.repo_id.in_(repo_ids))
    if status is not None:
        stmt = stmt.where(IngestItem.status == status)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await session.scalars(
        stmt.order_by(IngestItem.created_at, IngestItem.id).limit(limit).offset(offset)
    )
    return list(rows.all()), int(total or 0)


async def get_item(session: AsyncSession, user: User, item_id: uuid.UUID) -> IngestItem:
    item, _ = await _writable_item(session, user, item_id)
    return item


async def edit(
    session: AsyncSession, user: User, item_id: uuid.UUID, proposed: BookMetadata
) -> IngestItem:
    """Replace the proposal of an item waiting for review."""
    item, _ = await _writable_item(session, user, item_id)
    done = await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.NEEDS_REVIEW)
        .values(proposed=proposed.model_dump(mode="json"), updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    await session.refresh(item)
    if _rowcount(done) != 1:
        raise Conflict(f"the item is {item.status}, not waiting for review")
    return item


async def approve(
    session: AsyncSession,
    user: User,
    item_id: uuid.UUID,
    proposed: BookMetadata | None = None,
    book_id: uuid.UUID | None = None,
    *,
    auto: bool = False,
) -> tuple[IngestItem, Job]:
    """Approve an item (with a last edit to its proposal, or onto an existing book of the same
    repo) and queue the organise job. Only one approval can win: the status moves from
    needs_review to approved in one conditional UPDATE. The caller commits."""
    item, _ = await _writable_item(session, user, item_id)
    if book_id is not None:
        book = await session.get(Book, book_id)
        if book is None or book.repo_id != item.repo_id or book.status != BookStatus.READY:
            raise InvalidInput("add files only to a book of the same repo")
    values: dict[str, Any] = {
        "status": IngestStatus.APPROVED,
        "reviewed_by": None if auto else user.id,
        "reviewed_at": utcnow(),
        "updated_at": utcnow(),
    }
    if proposed is not None:
        values["proposed"] = proposed.model_dump(mode="json")
    if book_id is not None:
        values["book_id"] = book_id
    done = await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.NEEDS_REVIEW)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(done) != 1:
        await session.refresh(item)
        raise Conflict(f"the item is {item.status}, not waiting for review")
    job = await jobs.enqueue(
        session,
        ORGANIZE,
        item.uploader_id,
        {"item_id": str(item.id)},
        repo_id=item.repo_id,
        message=f"Organise {item.name}",
    )
    await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id)
        .values(job_id=job.id)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(item)
    return item, job


REJECTABLE = (IngestStatus.UPLOADING, IngestStatus.NEEDS_REVIEW, IngestStatus.FAILED)


async def reject(
    session: AsyncSession, settings: Settings, user: User, item_id: uuid.UUID
) -> IngestItem:
    """Reject an item waiting for review, or give up an upload or a failed item. Its staged
    files are removed. Commits."""
    item, _ = await _writable_item(session, user, item_id)
    done = await session.execute(
        update(IngestItem)
        .where(IngestItem.id == item_id, IngestItem.status.in_(REJECTABLE))
        .values(
            status=IngestStatus.REJECTED,
            reviewed_by=user.id,
            reviewed_at=utcnow(),
            expires_at=None,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(item)
    if _rowcount(done) != 1:
        raise Conflict(f"the item is {item.status}")
    await session.commit()
    await asyncio.to_thread(staging.remove, settings.resolved_staging_dir(), item.staging_path)
    return item


def cover_path(settings: Settings, item: IngestItem) -> Path | None:
    if not item.cover_file:
        return None
    return staging.item_dir(settings.resolved_staging_dir(), item.staging_path) / item.cover_file
