"""Ingest as users drive it: upload a book in chunks, then review what the identify job proposes
and approve or reject it (ARCHITECTURE.md §2.4). The jobs are in `echobook_server.ingest.jobs`.

Every change of an item's status is a conditional `UPDATE ... WHERE status = ...` with a rowcount
check, so two reviewers (or a reviewer and a job) can't both act on one item."""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select, update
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
    IngestSource,
    IngestStatus,
    Job,
    JobStatus,
    Permission,
    Repo,
    StorageGrant,
    StorageLocation,
    User,
)
from ..security.crypto import SecretBox
from . import jobs, library, repos
from .auth import AuthError, Conflict, InvalidInput
from .orgs import Forbidden, NotFound

log = logging.getLogger(__name__)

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


class EmptyChunk(Exception):
    """A chunk with no bytes for a file that still has bytes to receive: it can't move the upload
    on, so a client that sends it in a loop would never finish."""


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def allowed_formats(settings: Settings) -> set[str]:
    known = {f.value for f in Format if f != Format.UNKNOWN}
    chosen = {f.lower() for f in settings.ingest_formats}
    return (chosen & known) if chosen else known


# -- space -------------------------------------------------------------------------------------


def _holds_staging() -> Any:
    """Items whose staged bytes are kept: active ones, and failed ones that may be retried."""
    return or_(
        IngestItem.status.in_(ACTIVE),
        and_(IngestItem.status == IngestStatus.FAILED, IngestItem.retryable),
    )


async def _pending(session: AsyncSession, where: Any, exclude: uuid.UUID | None) -> int:
    """Bytes staged but not yet organised, on repos matching `where`."""
    stmt = (
        select(func.coalesce(func.sum(IngestItem.total_size), 0))
        .join(Repo, Repo.id == IngestItem.repo_id)
        .where(where, _holds_staging())
    )
    if exclude is not None:
        stmt = stmt.where(IngestItem.id != exclude)
    return int(await session.scalar(stmt) or 0)


async def room_left(
    session: AsyncSession, repo: Repo, exclude: uuid.UUID | None = None, lock: bool = False
) -> int | None:
    """Bytes that still fit for the repo (None: no limit), counting what other items have
    staged. Forbidden if the repo's grant was withdrawn. With `lock`, the location's row is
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
    left: int | None = None
    if location.quota_bytes is not None:
        pending = await _pending(session, Repo.location_id == location.id, exclude)
        left = location.quota_bytes - location.used_bytes - pending
    if grant is not None and grant.quota_bytes is not None:
        pending = await _pending(session, Repo.grant_id == grant.id, exclude)
        mine = grant.quota_bytes - grant.used_bytes - pending
        left = mine if left is None else min(left, mine)
    return left  # negative when already over


async def check_room(
    session: AsyncSession,
    repo: Repo,
    size: int,
    exclude: uuid.UUID | None = None,
    lock: bool = False,
) -> None:
    """NoRoom unless `size` more bytes fit on the repo's location and within its grant."""
    left = await room_left(session, repo, exclude, lock)
    if left is not None and (size > left or left < 0):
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
    # Catalog items get their bytes from a job, never from chunks.
    if item.uploader_id != user.id or item.source != IngestSource.UPLOAD:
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
    if not data:
        row = await session.scalar(
            select(IngestFile).where(IngestFile.item_id == item_id, IngestFile.position == position)
        )
        if row is None:
            raise NotFound()
        if row.received != offset:
            raise OffsetMismatch(row.received)
        if row.received < row.size:
            raise EmptyChunk(
                f"the chunk is empty but the file still has {row.size - row.received} bytes to "
                f"send: send the next bytes from offset {row.received}"
            )
        return row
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

# Orders for the review list. Items without a confidence (not identified yet) come last either
# way, on every database; ties go oldest first, then by id, so pages are stable.
_NO_CONFIDENCE = IngestItem.confidence.is_(None)
_STABLE = (IngestItem.created_at, IngestItem.id)
_ORDER: dict[str, tuple[Any, ...]] = {
    "created": _STABLE,
    "-created": (IngestItem.created_at.desc(), IngestItem.id.desc()),
    "confidence": (_NO_CONFIDENCE, IngestItem.confidence, *_STABLE),
    "-confidence": (_NO_CONFIDENCE, IngestItem.confidence.desc(), *_STABLE),
    "name": (IngestItem.name, *_STABLE),
    "-name": (IngestItem.name.desc(), *_STABLE),
}
SORTS = tuple(_ORDER)


async def list_items(
    session: AsyncSession,
    user: User,
    repo_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
    sort: str = "created",
) -> tuple[list[IngestItem], int]:
    """Items in repos the user may write to, in `sort` order (see SORTS), oldest first by
    default."""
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
    rows = await session.scalars(stmt.order_by(*_ORDER[sort]).limit(limit).offset(offset))
    return list(rows.all()), int(total or 0)


async def formats_of(
    session: AsyncSession, item_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """The formats of each item's book files (known once identify has run), sorted."""
    if not item_ids:
        return {}
    rows = await session.execute(
        select(IngestFile.item_id, IngestFile.format)
        .where(
            IngestFile.item_id.in_(item_ids),
            IngestFile.role == "book",
            IngestFile.format.is_not(None),
        )
        .distinct()
    )
    out: dict[uuid.UUID, set[str]] = {}
    for item_id, fmt in rows.all():
        if fmt:
            out.setdefault(item_id, set()).add(fmt)
    return {item_id: sorted(found) for item_id, found in out.items()}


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
    # The approver owns the organise job, so they can follow (and retry) it; the uploader sees
    # its progress on the item.
    job = await jobs.enqueue(
        session,
        ORGANIZE,
        user.id,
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


BULK_LIMIT = 500


@dataclass
class BulkResult:
    """What happened to one item of a bulk approval or rejection. `outcome` is ok, conflict
    (already handled, or its status changed), not_found (or not yours to review: the two aren't
    told apart), skipped (possible duplicates, not included) or error."""

    id: uuid.UUID
    outcome: str
    detail: str = ""
    status: str | None = None
    job_id: uuid.UUID | None = None


def _unique(ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    if len(ids) > BULK_LIMIT:
        raise InvalidInput(f"at most {BULK_LIMIT} items at a time")
    return list(dict.fromkeys(ids))


async def _bulk_one(session: AsyncSession, user: User, item_id: uuid.UUID, act: Any) -> BulkResult:
    """Run one item's action in its own transaction, so one failure doesn't undo the others."""
    try:
        result: BulkResult = await act()
        await session.commit()
    except NotFound:
        await session.rollback()
        result = BulkResult(item_id, "not_found")
    except Conflict as exc:
        await session.rollback()
        result = BulkResult(item_id, "conflict", str(exc))
    except (AuthError, Forbidden, NoRoom) as exc:
        await session.rollback()
        result = BulkResult(item_id, "error", str(exc))
    except Exception:
        await session.rollback()
        log.exception("bulk review of an ingest item failed")
        result = BulkResult(item_id, "error", "an unexpected error: try this item on its own")
    await session.refresh(user)  # the commit or rollback expired it; the next item needs it
    return result


async def bulk_approve(
    session: AsyncSession,
    user: User,
    ids: Sequence[uuid.UUID],
    include_duplicates: bool = False,
) -> list[BulkResult]:
    """Approve each item with its current proposal, one by one with the same conditional update
    as `approve`, committing each. Items with possible duplicates are skipped unless
    `include_duplicates`. Their organise jobs queue as usual; the worker's per-kind limit decides
    how many run at once."""
    results: list[BulkResult] = []
    for item_id in _unique(ids):

        async def act(item_id: uuid.UUID = item_id) -> BulkResult:
            item, _ = await _writable_item(session, user, item_id)
            if item.status != IngestStatus.NEEDS_REVIEW:
                raise Conflict(f"the item is {item.status}, not waiting for review")
            if item.duplicates and not include_duplicates:
                return BulkResult(item_id, "skipped", "it may be a duplicate", item.status)
            done, job = await approve(session, user, item_id)
            return BulkResult(item_id, "ok", "", done.status, job.id)

        results.append(await _bulk_one(session, user, item_id, act))
    return results


async def bulk_reject(
    session: AsyncSession,
    settings: Settings,
    box: SecretBox,
    user: User,
    ids: Sequence[uuid.UUID],
) -> list[BulkResult]:
    """Reject each item as `reject` does, one by one."""
    results: list[BulkResult] = []
    for item_id in _unique(ids):

        async def act(item_id: uuid.UUID = item_id) -> BulkResult:
            item = await reject(session, settings, box, user, item_id)
            return BulkResult(item_id, "ok", "", item.status)

        results.append(await _bulk_one(session, user, item_id, act))
    return results


REJECTABLE = (IngestStatus.UPLOADING, IngestStatus.NEEDS_REVIEW, IngestStatus.FAILED)
# Also rejectable once their job has stopped (failed or cancelled) and won't go on by itself.
STALLED = (IngestStatus.IDENTIFYING, IngestStatus.APPROVED, IngestStatus.ORGANIZING)


async def reject(
    session: AsyncSession, settings: Settings, box: SecretBox, user: User, item_id: uuid.UUID
) -> IngestItem:
    """Reject an item waiting for review, or give up an upload, a failed item, or one whose job
    was cancelled. The status changes first, so the job can't be retried from then on; then
    whatever its organise job had added to the library is taken back and its staged files are
    removed. Commits."""
    item, _ = await _writable_item(session, user, item_id)
    stopped = select(Job.id).where(Job.status.in_((JobStatus.FAILED, JobStatus.CANCELLED)))
    done = await session.execute(
        update(IngestItem)
        .where(
            IngestItem.id == item_id,
            or_(
                IngestItem.status.in_(REJECTABLE),
                and_(IngestItem.status.in_(STALLED), IngestItem.job_id.in_(stopped)),
            ),
        )
        .values(
            status=IngestStatus.REJECTED,
            reviewed_by=user.id,
            reviewed_at=utcnow(),
            expires_at=None,
            retryable=False,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(item)
    if _rowcount(done) != 1:
        raise Conflict(f"the item is {item.status}")
    await session.commit()
    await release(session, settings, box, item)
    return item


async def release(
    session: AsyncSession, settings: Settings, box: SecretBox, item: IngestItem
) -> None:
    """Take back what an item that will never finish left behind: the half-made book its
    organise job created (files, rows and quota), or the files it added to an existing book,
    and its staged files. The item must already be out of reach of its job (rejected, or
    failed for good). Commits."""
    if item.book_id is not None:
        book = await session.get(Book, item.book_id, populate_existing=True)
        if book is not None:
            repo = await session.get(Repo, book.repo_id)
            assert repo is not None
            where = await library.place(session, box, repo)
            if book.status == BookStatus.ORGANIZING:
                if await library.mark_deleting(session, book.id):
                    await session.commit()
                    await library.purge(session, where, book.id)
            elif book.status == BookStatus.READY and await library.purge(
                session, where, book.id, item.id
            ):
                # It had added files to an existing book: they're gone again, so is their
                # mention in the sidecar.
                if await library.lock_book(session, book.id, BookStatus.READY):
                    fresh = await session.get(Book, book.id, populate_existing=True)
                    assert fresh is not None
                    await library.write_sidecar(session, where, fresh)
                await session.commit()
    await asyncio.to_thread(staging.remove, settings.resolved_staging_dir(), item.staging_path)


def cover_path(settings: Settings, item: IngestItem) -> Path | None:
    if not item.cover_file:
        return None
    return staging.item_dir(settings.resolved_staging_dir(), item.staging_path) / item.cover_file
