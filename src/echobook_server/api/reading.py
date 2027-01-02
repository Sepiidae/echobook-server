"""Reading and listening: progress, bookmarks and highlights, the read-along sync map, and single
entries of an EPUB or CBZ for readers in the browser.

Progress and bookmarks are personal (only their user sees them) and need read permission on the
book's repo; a book you can't read is a 404. `?since=` listings return a plain list and put the
cursor to send next time in the `EchoBook-Cursor` response header."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select

from ..library import entries
from ..metadata.model import Format
from ..models import BookFile, Bookmark, Permission, ReadingProgress, SyncMap
from ..readalong import jobs as readalong_jobs
from ..services import auth, library, reading
from ..services.orgs import NotFound
from .deps import AccessClaims, Box, CurrentUser, Session
from .errors import service_errors
from .files import disposition, not_modified, serve
from .schemas import (
    BookmarkConflict,
    BookmarkIn,
    BookmarkOut,
    BookmarkPatch,
    ComicPage,
    ContinueBook,
    ContinueItem,
    PersonOut,
    ProgressConflict,
    ProgressIn,
    ProgressOut,
    SyncMapOut,
    SyncQueued,
)

router = APIRouter(prefix="/api/v1", tags=["reading"])
CURSOR_HEADER = "EchoBook-Cursor"
CURSOR_DOC = {
    CURSOR_HEADER: {
        "description": "Send as `since` next time to get only what changed after this page",
        "schema": {"type": "string"},
    }
}
Limit = Annotated[int, Query(ge=1, le=1000)]
ENTRY_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {"content": {"application/octet-stream": {}}, "description": "The entry"},
    206: {"description": "Part of the entry (Range)"},
    304: {"description": "Not modified (If-None-Match)"},
    400: {"description": "Not an entry name (absolute, or with ..)"},
    404: {"description": "No such book, file or entry"},
    415: {"description": "Not an EPUB or CBZ"},
    416: {"description": "Range not satisfiable"},
    422: {"description": "The entry can't be served (damaged, encrypted, too big)"},
}


def _locator(value: Any) -> dict[str, Any] | None:
    return None if value is None else dict(value.model_dump(mode="json", exclude_unset=True))


def _progress_out(row: ReadingProgress) -> ProgressOut:
    return ProgressOut(
        book_id=row.book_id,
        file_id=row.file_id,
        locator=row.locator,
        percent=row.percent,
        finished=row.finished,
        audio_file_id=row.audio_file_id,
        audio_seconds=row.audio_seconds,
        audio_total_seconds=row.audio_total_seconds,
        read_fraction=row.read_fraction,
        listen_fraction=row.listen_fraction,
        hidden_at=row.hidden_at,
        device_name=row.device_name,
        updated_at=row.updated_at,
    )


def _bookmark_out(row: Bookmark) -> BookmarkOut:
    return BookmarkOut(
        id=row.id,
        book_id=row.book_id,
        kind=row.kind,  # type: ignore[arg-type]
        file_id=row.file_id,
        locator=row.locator,
        end_locator=row.end_locator,
        text=row.text,
        note=row.note,
        color=row.color,
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted=row.deleted_at is not None,
        deleted_at=row.deleted_at,
    )


def _conflict(model: Any, current: Any) -> JSONResponse:
    body = model(detail="a newer update is already saved", current=current)
    return JSONResponse(body.model_dump(mode="json"), status_code=status.HTTP_409_CONFLICT)


# -- progress ----------------------------------------------------------------------------------


@router.get("/books/{book_id}/progress", responses={404: {"description": "No progress yet"}})
async def get_progress(book_id: uuid.UUID, user: CurrentUser, session: Session) -> ProgressOut:
    """The signed-in user's place in the book."""
    async with service_errors(session):
        row = await reading.get_progress(session, user, book_id)
    return _progress_out(row)


@router.put(
    "/books/{book_id}/progress",
    responses={409: {"model": ProgressConflict, "description": "A newer update is saved"}},
)
async def put_progress(
    book_id: uuid.UUID,
    body: ProgressIn,
    claims: AccessClaims,
    user: CurrentUser,
    session: Session,
) -> Any:
    """Save the user's place. Send the `updated_at` you last got as `base_updated_at` (null the
    first time). If another device saved since, nothing changes and the answer is 409 with the
    saved progress in `current`: reconcile and send again with its `updated_at`."""
    device = await reading.device_name(session, claims.extra.get(auth.SESSION_CLAIM))
    data = reading.ProgressIn(
        file_id=body.file_id,
        locator=_locator(body.locator),
        percent=body.percent,
        base_updated_at=body.base_updated_at,
        audio_file_id=body.audio_file_id,
        audio_seconds=body.audio_seconds,
        audio_total_seconds=body.audio_total_seconds,
        finished=body.finished,
        device_name=device or body.device_name or "",
        read_fraction=body.read_fraction,
        listen_fraction=body.listen_fraction,
    )
    async with service_errors(session):
        try:
            row = await reading.put_progress(session, user, book_id, data)
        except reading.Stale as stale:
            assert isinstance(stale.current, ReadingProgress)
            current = _progress_out(stale.current)
            await session.rollback()
            return _conflict(ProgressConflict, current)
        out = _progress_out(row)
    await session.commit()
    return out


@router.get("/me/progress", responses={200: {"headers": CURSOR_DOC}})
async def progress_since(
    response: Response,
    user: CurrentUser,
    session: Session,
    since: Annotated[str | None, Query(max_length=100)] = None,
    limit: Limit = 500,
) -> list[ProgressOut]:
    """Progress that changed after `since` (a cursor from `EchoBook-Cursor`, or an ISO 8601
    time; none: everything), oldest change first, for books the user can still read."""
    async with service_errors(session):
        rows, cursor = await reading.progress_since(session, user, since, limit)
    response.headers[CURSOR_HEADER] = cursor
    return [_progress_out(r) for r in rows]


@router.get("/me/continue")
async def continue_reading(
    user: CurrentUser,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[ContinueItem]:
    """Books the user is part way through (not finished, not hidden), most recently active
    first. Each item's `progress.read_fraction` and `progress.listen_fraction` are the two
    bars; `book.formats` says whether it has text, audio or both."""
    pairs = await reading.continue_list(session, user, limit)
    ids = [book.id for book, _ in pairs]
    people = await library.people_of(session, ids)
    files = await library.files_of(session, ids)
    covers = await library.covers_of(session, ids)
    out = []
    for book, progress in pairs:
        durations = [f.duration_ms for f in files[book.id] if f.duration_ms]
        out.append(
            ContinueItem(
                book=ContinueBook(
                    id=book.id,
                    repo_id=book.repo_id,
                    title=book.title,
                    subtitle=book.subtitle,
                    contributors=[
                        PersonOut(id=p.id, name=p.name, sort_name=p.sort_name, role=p.role)
                        for p in people[book.id]
                    ],
                    formats=sorted({f.format for f in files[book.id]}),
                    duration_ms=sum(durations) if durations else None,
                    has_cover=bool(covers[book.id]),
                ),
                progress=_progress_out(progress),
            )
        )
    return out


@router.delete(
    "/me/continue/{book_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "No such book, or no progress in it"}},
)
async def hide_from_continue(book_id: uuid.UUID, user: CurrentUser, session: Session) -> None:
    """Hide the book from your Continue list, on every device, until you next save progress in
    it (reading or listening). Other devices see `hidden_at` in `GET /me/progress?since=`."""
    async with service_errors(session):
        await reading.hide_from_continue(session, user, book_id)
    await session.commit()


# -- bookmarks ---------------------------------------------------------------------------------


@router.get("/books/{book_id}/bookmarks", responses={200: {"headers": CURSOR_DOC}})
async def list_bookmarks(
    book_id: uuid.UUID,
    response: Response,
    user: CurrentUser,
    session: Session,
    since: Annotated[str | None, Query(max_length=100)] = None,
    limit: Limit = 1000,
) -> list[BookmarkOut]:
    """The user's bookmarks and highlights in the book, oldest change first. With `since`,
    every change after it, deletions included (`deleted: true`)."""
    async with service_errors(session):
        rows, cursor = await reading.list_bookmarks(session, user, book_id, since, limit)
    response.headers[CURSOR_HEADER] = cursor
    return [_bookmark_out(r) for r in rows]


@router.get("/me/bookmarks", responses={200: {"headers": CURSOR_DOC}})
async def bookmarks_since(
    response: Response,
    user: CurrentUser,
    session: Session,
    since: Annotated[str | None, Query(max_length=100)] = None,
    limit: Limit = 1000,
) -> list[BookmarkOut]:
    """Changes to the user's bookmarks in every book they can read, deletions included."""
    async with service_errors(session):
        rows, cursor = await reading.bookmarks_since(session, user, since, limit)
    response.headers[CURSOR_HEADER] = cursor
    return [_bookmark_out(r) for r in rows]


@router.post(
    "/books/{book_id}/bookmarks",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": BookmarkOut, "description": "Already saved (same id)"}},
)
async def create_bookmark(
    book_id: uuid.UUID, body: BookmarkIn, response: Response, user: CurrentUser, session: Session
) -> BookmarkOut:
    data = reading.BookmarkIn(
        id=body.id,
        kind=body.kind,
        file_id=body.file_id,
        locator=_locator(body.locator),
        end_locator=_locator(body.end_locator),
        text=body.text,
        note=body.note,
        color=body.color,
    )
    async with service_errors(session):
        row, created = await reading.create_bookmark(session, user, book_id, data)
        out = _bookmark_out(row)
    await session.commit()
    if not created:
        response.status_code = status.HTTP_200_OK
    return out


@router.patch(
    "/books/{book_id}/bookmarks/{bookmark_id}",
    responses={409: {"model": BookmarkConflict, "description": "Changed since your copy"}},
)
async def update_bookmark(
    book_id: uuid.UUID,
    bookmark_id: uuid.UUID,
    body: BookmarkPatch,
    user: CurrentUser,
    session: Session,
) -> Any:
    changes = body.model_dump(exclude_unset=True, exclude={"base_updated_at"})
    for key in ("locator", "end_locator"):
        if key in changes:
            changes[key] = _locator(getattr(body, key))
    if "kind" in changes and changes["kind"] is None:
        del changes["kind"]
    async with service_errors(session):
        try:
            row = await reading.update_bookmark(
                session, user, book_id, bookmark_id, changes, body.base_updated_at
            )
        except reading.Stale as stale:
            assert isinstance(stale.current, Bookmark)
            current = _bookmark_out(stale.current)
            await session.rollback()
            return _conflict(BookmarkConflict, current)
        out = _bookmark_out(row)
    await session.commit()
    return out


@router.delete("/books/{book_id}/bookmarks/{bookmark_id}", status_code=204)
async def delete_bookmark(
    book_id: uuid.UUID, bookmark_id: uuid.UUID, user: CurrentUser, session: Session
) -> None:
    """Delete it. Other devices see a tombstone in their next `since` listing."""
    async with service_errors(session):
        await reading.delete_bookmark(session, user, book_id, bookmark_id)
    await session.commit()


# -- the sync map ------------------------------------------------------------------------------


@router.get(
    "/books/{book_id}/sync",
    response_model=SyncMapOut,
    response_model_exclude_none=True,
    responses={
        304: {"description": "Not modified (If-None-Match)"},
        404: {"description": "No read-along map for this book"},
    },
)
async def get_sync_map(
    book_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> Any:
    """The book's read-along map (`sync.json`, ADR 0005), or 404 when it has none."""
    async with service_errors(session):
        await library.book_access(session, user, book_id)
    row = await session.scalar(select(SyncMap).where(SyncMap.book_id == book_id))
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this book has no read-along map")
    headers = {"ETag": f'"{row.sha256}"', "Cache-Control": "private, no-cache"}
    if not_modified(request, row.sha256):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    body = SyncMapOut.model_validate(row.document).model_dump(mode="json", exclude_none=True)
    return JSONResponse(body, headers=headers)


@router.post(
    "/books/{book_id}/sync",
    status_code=status.HTTP_202_ACCEPTED,
    responses={409: {"description": "The book has nothing to build a map from"}},
)
async def rebuild_sync_map(
    book_id: uuid.UUID, request: Request, user: CurrentUser, session: Session, box: Box
) -> SyncQueued:
    """Queue a rebuild of the read-along map (write permission)."""
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id, Permission.WRITE)
        where = await library.place(session, box, acc.repo)
        if not await readalong_jobs.wanted(session, where, book):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "the book needs an EPUB with Media Overlays, or an EPUB, audio and alignment.json",
            )
        job = await readalong_jobs.enqueue(session, user, book)
        job_id = job.id
    await session.commit()
    if request.app.state.worker is not None:
        request.app.state.worker.wake()
    return SyncQueued(job_id=job_id)


# -- entries inside EPUBs and comics -----------------------------------------------------------

ZIP_FORMATS = (Format.EPUB.value, Format.CBZ.value)


async def _zip_file(
    session: Session, box: Any, user: Any, book_id: uuid.UUID, file_id: uuid.UUID
) -> tuple[BookFile, library.Place]:
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        row = await session.scalar(
            select(BookFile).where(BookFile.id == file_id, BookFile.book_id == book.id)
        )
        if row is None:
            raise NotFound()
        if row.format not in ZIP_FORMATS:
            raise HTTPException(
                status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "only EPUB and CBZ files have entries"
            )
        where = await library.place(session, box, acc.repo)
    return row, where


@router.get("/books/{book_id}/files/{file_id}/pages")
async def comic_pages(
    book_id: uuid.UUID, file_id: uuid.UUID, user: CurrentUser, session: Session, box: Box
) -> list[ComicPage]:
    """A CBZ's page images in reading order. Fetch each with the entries endpoint."""
    row, where = await _zip_file(session, box, user, book_id, file_id)
    if row.format != Format.CBZ:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "only comics (CBZ) have pages")
    try:
        found = await entries.pages(where.op, where.full(row.path))
    except entries.Unreadable as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    return [
        ComicPage(index=p.index, path=p.path, media_type=p.media_type, size=p.size) for p in found
    ]


@router.get(
    "/books/{book_id}/files/{file_id}/entries/{path:path}",
    response_class=Response,
    responses=ENTRY_RESPONSES,
)
async def entry(
    book_id: uuid.UUID,
    file_id: uuid.UUID,
    path: str,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> Response:
    """One entry from inside an EPUB or CBZ (a chapter, stylesheet, image, font or audio clip).
    Served as the type the EPUB's manifest (or the extension) gives, if that is on the
    allow-list; anything else, scripts included, as an octet-stream download. Documents carry a
    CSP sandbox, so scripts in a book never run. Honours Range and If-None-Match."""
    row, where = await _zip_file(session, box, user, book_id, file_id)
    full = where.full(row.path)
    try:
        found = await entries.locate(where.op, full, path, row.format == Format.EPUB)
    except entries.BadPath as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    except entries.EntryMissing:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such entry") from None
    except entries.Unreadable as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    def body(start: int, length: int) -> Any:
        return entries.stream(where.op, full, found, start, length)

    response = serve(
        request,
        size=found.size,
        etag=found.etag(row.sha256),
        media_type=found.media_type,
        filename=found.name,
        cache="private, max-age=3600",
        body=body,
    )
    # `serve` only sends its own short list of types as themselves; entries have their own.
    response.headers["Content-Type"] = found.media_type
    response.headers["Content-Security-Policy"] = found.csp
    kind = "inline" if found.inline else "attachment"
    _, rest = disposition(found.name, found.media_type).split(";", 1)
    response.headers["Content-Disposition"] = f"{kind};{rest}"
    return response
