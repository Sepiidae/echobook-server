"""/api/v1/ingest: upload books, then review what the server found and approve or reject it.

Uploading is resumable and chunked, simple enough for any HTTP client:

1. `POST /api/v1/ingest` with the repo, a name and each file's path and size. The answer lists
   the files with their `position` and `received` bytes (0), and `chunk_bytes`, the largest
   chunk accepted.
2. `PUT /api/v1/ingest/{id}/files/{position}?offset=<received>` with the next bytes as the raw
   body (`application/octet-stream`), up to `chunk_bytes` at a time. The answer says how much
   has arrived. A chunk at the wrong offset gets 409 with the right one in `Upload-Offset`; an
   empty chunk for a file with bytes still to send gets 400.
3. To resume after a break, `GET /api/v1/ingest/{id}` and carry on from each file's `received`.
4. `POST /api/v1/ingest/{id}/complete`. The identify job reads the book (follow `job_id` on
   /api/v1/jobs) and the item moves to `needs_review`.
5. Review: `PUT .../proposal` to edit, `POST .../approve` (optionally onto an existing book) or
   `POST .../reject`. Approving queues the organise job, which files the book into the library.
   `POST /api/v1/ingest/approve` and `/reject` with `{"ids": [...]}` review many at once.

Items are visible to everyone who may write to their repo; only the uploader sends the bytes.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from sqlalchemy import func, select

from ..config import Settings
from ..ingest import staging
from ..library.metadata import BookMetadata
from ..models import IngestFile, IngestItem
from ..services import ingest
from .deps import Box, CurrentUser, Session
from .errors import service_errors
from .files import base_headers, not_modified
from .schemas import (
    Approval,
    BulkApproval,
    BulkItemResult,
    BulkOutcome,
    BulkRejection,
    DuplicateOut,
    IngestFileOut,
    IngestItemDetail,
    IngestItemOut,
    IngestPage,
    IngestSort,
    IngestStatusName,
    NewUpload,
)

router = APIRouter(prefix="/api/v1/ingest", tags=["ingest"])

CHUNK_BODY = {
    "requestBody": {
        "required": True,
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    }
}


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _wake(request: Request) -> None:
    worker = request.app.state.worker
    if worker is not None:
        worker.wake()


def _file_out(row: IngestFile) -> IngestFileOut:
    return IngestFileOut(
        position=row.position,
        path=row.path,
        size=row.size,
        received=row.received,
        format=row.format,
        role=row.role,  # type: ignore[arg-type]
    )


def _item_out(item: IngestItem, received: int, formats: list[str] | None = None) -> IngestItemOut:
    return IngestItemOut(
        id=item.id,
        repo_id=item.repo_id,
        uploader_id=item.uploader_id,
        source=item.source,
        status=item.status,  # type: ignore[arg-type]
        name=item.name,
        total_size=item.total_size,
        received=received,
        expires_at=item.expires_at,
        job_id=item.job_id,
        book_id=item.book_id,
        proposed=BookMetadata.model_validate(item.proposed) if item.proposed else None,
        confidence=item.confidence,
        duplicates=[DuplicateOut.model_validate(d) for d in item.duplicates or []],
        has_cover=bool(item.cover_file),
        error=item.error,
        created_at=item.created_at,
        updated_at=item.updated_at,
        formats=formats or [],
        has_duplicates=bool(item.duplicates),
    )


async def _received(session: Session, item_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not item_ids:
        return {}
    rows = await session.execute(
        select(IngestFile.item_id, func.coalesce(func.sum(IngestFile.received), 0))
        .where(IngestFile.item_id.in_(item_ids), IngestFile.role.is_distinct_from("archive"))
        .group_by(IngestFile.item_id)
    )
    return {row[0]: int(row[1]) for row in rows.all()}


async def _detail(request: Request, session: Session, item: IngestItem) -> IngestItemDetail:
    files = await ingest.files_of(session, item.id)
    shown = [f for f in files if f.role != "archive"] or files
    formats = sorted({f.format for f in files if f.role == "book" and f.format})
    base = _item_out(item, sum(f.received for f in shown), formats)
    return IngestItemDetail(
        **base.model_dump(),
        files=[_file_out(f) for f in files],
        detected=item.detected,
        chunk_bytes=_settings(request).upload_chunk_bytes,
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_upload(
    body: NewUpload, request: Request, user: CurrentUser, session: Session
) -> IngestItemDetail:
    """Start uploading a book to a repo you may write to. Refused with 413 if it is larger than
    the server accepts or than the space left for the repo."""
    async with service_errors(session):
        item = await ingest.create_upload(
            session,
            _settings(request),
            user,
            body.repo_id,
            body.name,
            [(f.path, f.size) for f in body.files],
        )
    await session.commit()
    return await _detail(request, session, item)


@router.get("")
async def list_items(
    user: CurrentUser,
    session: Session,
    repo_id: uuid.UUID | None = None,
    status_: Annotated[IngestStatusName | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: IngestSort = "created",
) -> IngestPage:
    """Items in repos you may write to, oldest first unless `sort` says otherwise (`-` for
    descending; items not yet identified come last when sorting by `confidence`).
    `status=needs_review` is the review queue; page with `limit` and `offset`."""
    async with service_errors(session):
        items, total = await ingest.list_items(session, user, repo_id, status_, limit, offset, sort)
    ids = [i.id for i in items]
    received = await _received(session, ids)
    formats = await ingest.formats_of(session, ids)
    return IngestPage(
        items=[_item_out(i, received.get(i.id, 0), formats.get(i.id)) for i in items],
        total=total,
    )


def _bulk_out(results: list[ingest.BulkResult]) -> BulkOutcome:
    counts = {"ok": 0, "conflict": 0, "not_found": 0, "skipped": 0, "error": 0}
    for r in results:
        counts[r.outcome] += 1
    return BulkOutcome(
        results=[
            BulkItemResult(
                id=r.id,
                outcome=r.outcome,  # type: ignore[arg-type]
                detail=r.detail,
                status=r.status,  # type: ignore[arg-type]
                job_id=r.job_id,
            )
            for r in results
        ],
        **counts,
    )


@router.post("/approve")
async def bulk_approve(
    body: BulkApproval, request: Request, user: CurrentUser, session: Session
) -> BulkOutcome:
    """Approve up to 500 items waiting for review, each with its current proposal. Each item is
    handled on its own, as `POST /{id}/approve` would (one approval wins a race), and reported in
    `results`. Items with possible duplicates are skipped unless `include_duplicates`. Their
    organise jobs queue as usual and run a few at a time."""
    async with service_errors(session):
        results = await ingest.bulk_approve(session, user, body.ids, body.include_duplicates)
    if any(r.job_id is not None for r in results):
        _wake(request)
    return _bulk_out(results)


@router.post("/reject")
async def bulk_reject(
    body: BulkRejection, request: Request, user: CurrentUser, session: Session, box: Box
) -> BulkOutcome:
    """Reject up to 500 items, each as `POST /{id}/reject` would, reported in `results`."""
    async with service_errors(session):
        results = await ingest.bulk_reject(session, _settings(request), box, user, body.ids)
    return _bulk_out(results)


@router.get("/{item_id}")
async def get_item(
    item_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> IngestItemDetail:
    async with service_errors(session):
        item = await ingest.get_item(session, user, item_id)
    return await _detail(request, session, item)


@router.put("/{item_id}/files/{position}", openapi_extra=CHUNK_BODY)
async def put_chunk(
    item_id: uuid.UUID,
    position: int,
    offset: Annotated[int, Query(ge=0)],
    request: Request,
    user: CurrentUser,
    session: Session,
) -> IngestFileOut:
    """Send the next bytes of one file, starting at `offset` (the file's `received`)."""
    limit = _settings(request).upload_chunk_bytes
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"chunks are at most {limit} bytes")
    data = bytearray()
    async for part in request.stream():
        data += part
        if len(data) > limit:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE, f"chunks are at most {limit} bytes"
            )
    async with service_errors(session):
        row = await ingest.write_chunk(
            session, _settings(request), user, item_id, position, offset, bytes(data)
        )
    await session.commit()
    return _file_out(row)


@router.post("/{item_id}/complete")
async def complete(
    item_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> IngestItemDetail:
    """Say every byte has been sent. The identify job starts; follow it with `job_id`."""
    async with service_errors(session):
        item, job = await ingest.complete(session, user, item_id)
    await session.commit()
    if job is not None:
        _wake(request)
    return await _detail(request, session, item)


@router.put("/{item_id}/proposal")
async def edit_proposal(
    item_id: uuid.UUID, body: BookMetadata, request: Request, user: CurrentUser, session: Session
) -> IngestItemDetail:
    """Replace the proposed metadata of an item waiting for review."""
    async with service_errors(session):
        item = await ingest.edit(session, user, item_id, body)
    await session.commit()
    return await _detail(request, session, item)


@router.post("/{item_id}/approve")
async def approve(
    item_id: uuid.UUID, body: Approval, request: Request, user: CurrentUser, session: Session
) -> IngestItemDetail:
    """Approve an item waiting for review (409 if someone else already did). With `book_id`,
    its files join that book of the same repo (an audiobook for an ebook you have)."""
    async with service_errors(session):
        item, _ = await ingest.approve(session, user, item_id, body.proposed, body.book_id)
    await session.commit()
    _wake(request)
    return await _detail(request, session, item)


@router.post("/{item_id}/reject")
async def reject(
    item_id: uuid.UUID, request: Request, user: CurrentUser, session: Session, box: Box
) -> IngestItemDetail:
    """Reject an item waiting for review, or abandon an upload, a failed item, or one whose job
    was cancelled. Anything its organise job had already put in the library is taken back, and
    its staged files are deleted. A rejected item's job can't be retried."""
    async with service_errors(session):
        item = await ingest.reject(session, _settings(request), box, user, item_id)
    return await _detail(request, session, item)


@router.get(
    "/{item_id}/cover",
    response_class=Response,
    responses={200: {"content": {"image/*": {}}, "description": "The cover found"}},
)
async def item_cover(
    item_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> Response:
    async with service_errors(session):
        item = await ingest.get_item(session, user, item_id)
    path = ingest.cover_path(_settings(request), item)
    if path is None or not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no cover")
    data = path.read_bytes()
    media_type = staging.image_type(data)
    if media_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no cover")
    etag = staging.sha256_bytes(data)
    headers = base_headers(etag, media_type, path.name, "private, no-cache")
    if not_modified(request, etag):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(data, media_type=media_type, headers=headers)
