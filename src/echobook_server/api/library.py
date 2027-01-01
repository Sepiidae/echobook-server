"""The library: browse a repo's books, authors and series; read a book's details; download its
files (with HTTP Range, for seeking) and covers; edit and delete books. Read permission to
browse and download, write to edit, manage to delete. A book you can't see is a 404."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from sqlalchemy import select

from ..library.metadata import RoleName
from ..models import Book, BookFile, BookStatus, Cover, CoverKind, Repo
from ..services import ingest, jobs, library, repos
from ..services.orgs import NotFound
from .deps import Box, CurrentUser, Session
from .errors import service_errors
from .files import serve
from .schemas import (
    AuthorOut,
    AuthorPage,
    BookDetail,
    BookEdited,
    BookFileOut,
    BookOut,
    BookPage,
    BookPatch,
    CoverOut,
    PersonOut,
    SeriesOut,
    SeriesPage,
    SeriesRef,
)

router = APIRouter(prefix="/api/v1", tags=["library"])
BINARY = {
    200: {"content": {"application/octet-stream": {}}, "description": "The file"},
    206: {"description": "Part of the file (Range)"},
    304: {"description": "Not modified (If-None-Match)"},
    416: {"description": "Range not satisfiable"},
}
COVER_CACHE = "private, max-age=86400"


async def _outs(session: Session, books: list[Book]) -> list[BookOut]:
    ids = [b.id for b in books]
    people = await library.people_of(session, ids)
    series = await library.series_names(session, [b.series_id for b in books])
    files = await library.files_of(session, ids)
    covers = await library.covers_of(session, ids)
    out = []
    for book in books:
        durations = [f.duration_ms for f in files[book.id] if f.duration_ms]
        out.append(
            BookOut(
                id=book.id,
                repo_id=book.repo_id,
                title=book.title,
                subtitle=book.subtitle,
                sort_title=book.sort_title,
                contributors=[
                    PersonOut(id=p.id, name=p.name, sort_name=p.sort_name, role=p.role)
                    for p in people[book.id]
                ],
                series=SeriesRef(
                    id=book.series_id, name=series[book.series_id], index=book.series_index
                )
                if book.series_id and book.series_id in series
                else None,
                language=book.language,
                published=book.published,
                formats=sorted({f.format for f in files[book.id]}),
                duration_ms=sum(durations) if durations else None,
                has_cover=bool(covers[book.id]),
                created_at=book.created_at,
                updated_at=book.updated_at,
            )
        )
    return out


async def _detail(session: Session, book: Book) -> dict[str, Any]:
    (summary,) = await _outs(session, [book])
    files = (await library.files_of(session, [book.id]))[book.id]
    covers = (await library.covers_of(session, [book.id]))[book.id]
    return {
        **summary.model_dump(),
        "status": book.status,
        "description": book.description,
        "publisher": book.publisher,
        "identifiers": dict(book.identifiers or {}),
        "subjects": list(book.subjects or []),
        "folder": book.folder,
        "files": [
            BookFileOut(
                id=f.id,
                name=f.name,
                position=f.position,
                format=f.format,
                media_type=f.media_type,
                size=f.size,
                sha256=f.sha256,
                duration_ms=f.duration_ms,
                page_count=f.page_count,
                chapters=list(f.chapters or []),
                toc=list(f.toc or []),
                media_overlays=f.media_overlays,
            )
            for f in files
        ],
        "covers": [
            CoverOut(kind=c.kind, media_type=c.media_type, width=c.width, height=c.height)  # type: ignore[arg-type]
            for c in sorted(covers, key=lambda c: c.kind)
        ],
    }


@router.get("/repos/{repo_id}/books")
async def list_books(
    repo_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    q: Annotated[str | None, Query(max_length=200, description="Title or person")] = None,
    author_id: uuid.UUID | None = None,
    series_id: uuid.UUID | None = None,
    format: Annotated[str | None, Query(max_length=16)] = None,
    sort: library.SortName = "title",
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> BookPage:
    """A repo's books: search titles and people with `q`, filter by author, series or format
    (epub, pdf, m4b, mp3...), sort and page."""
    async with service_errors(session):
        await repos.access(session, user, repo_id)
    books, total = await library.list_books(
        session,
        repo_id,
        library.BookQuery(q, author_id, series_id, format, sort, limit, offset),
    )
    return BookPage(items=await _outs(session, books), total=total)


@router.get("/repos/{repo_id}/authors")
async def list_authors(
    repo_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    q: Annotated[str | None, Query(max_length=200)] = None,
    role: RoleName | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuthorPage:
    """People credited on the repo's books (in any role, or in `role`), with book counts."""
    async with service_errors(session):
        await repos.access(session, user, repo_id)
    rows, total = await library.list_authors(session, repo_id, q, role, limit, offset)
    return AuthorPage(
        items=[AuthorOut(id=a.id, name=a.name, sort_name=a.sort_name, books=n) for a, n in rows],
        total=total,
    )


@router.get("/repos/{repo_id}/series")
async def list_series(
    repo_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SeriesPage:
    async with service_errors(session):
        await repos.access(session, user, repo_id)
    rows, total = await library.list_series(session, repo_id, q, limit, offset)
    return SeriesPage(
        items=[SeriesOut(id=s.id, name=s.name, books=n) for s, n in rows], total=total
    )


@router.get("/books/{book_id}")
async def get_book(book_id: uuid.UUID, user: CurrentUser, session: Session) -> BookDetail:
    async with service_errors(session):
        book, _ = await library.book_access(session, user, book_id)
    return BookDetail(**await _detail(session, book))


@router.patch("/books/{book_id}")
async def update_book(
    book_id: uuid.UUID,
    body: BookPatch,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> BookEdited:
    """Edit a book's metadata (write permission). `metadata.opf` is rewritten. If the repo's path
    template now gives another folder, the files move there in a job (`move_job_id`) unless
    `move_files` is false."""
    changes = body.model_dump(exclude_unset=True, exclude={"move_files"})
    async with service_errors(session):
        book, leaving = await library.update_book(
            session, request.app.state.sessionmaker, box, user, book_id, changes, body.move_files
        )
        job_id = None
        if leaving:
            job = await jobs.enqueue(
                session,
                ingest.MOVE,
                user,
                {"book_id": str(book.id), "leaving": leaving},
                repo_id=book.repo_id,
                message=f"Move {book.title}",
            )
            job_id = job.id
    await session.commit()
    if job_id is None:
        repo = await session.get(Repo, book.repo_id)
        assert repo is not None
        where = await library.place(session, box, repo)
        if await library.lock_book(session, book.id, BookStatus.READY):  # not deleted meanwhile
            await library.write_sidecar(session, where, book)
            await session.commit()
    elif request.app.state.worker is not None:
        request.app.state.worker.wake()
    return BookEdited(**await _detail(session, book), move_job_id=job_id)


@router.delete("/books/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_book(book_id: uuid.UUID, user: CurrentUser, session: Session, box: Box) -> None:
    """Delete a book and its files from storage (manage permission)."""
    async with service_errors(session):
        await library.delete_book(session, box, user, book_id)


@router.get("/books/{book_id}/files/{file_id}", response_class=Response, responses=BINARY)  # type: ignore[arg-type]
async def download(
    book_id: uuid.UUID,
    file_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> Response:
    """A file of the book. Honours `Range` (one range) for seeking in audio, and `If-None-Match`
    (the ETag is the file's sha256)."""
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        row = await session.scalar(
            select(BookFile).where(BookFile.id == file_id, BookFile.book_id == book.id)
        )
        if row is None:
            raise NotFound()
        where = await library.place(session, box, acc.repo)
    path = where.full(row.path)

    def body(start: int, length: int) -> Any:
        return library.read_range(where.op, path, start, length)

    return serve(
        request,
        size=row.size,
        etag=row.sha256,
        media_type=row.media_type,
        filename=row.name,
        cache="private, max-age=3600",
        body=body,
    )


@router.get("/books/{book_id}/cover", response_class=Response, responses=BINARY)  # type: ignore[arg-type]
async def cover(
    book_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
    size: CoverKind = CoverKind.THUMBNAIL,
) -> Response:
    """The book's cover: a thumbnail (400 px) by default, or the original. Falls back to the
    original when there is no thumbnail. Cached privately for a day; the ETag is its sha256."""
    async with service_errors(session):
        book, acc = await library.book_access(session, user, book_id)
        rows = {
            c.kind: c
            for c in (await session.scalars(select(Cover).where(Cover.book_id == book.id))).all()
        }
        picture = rows.get(size) or rows.get(CoverKind.ORIGINAL)
        if picture is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no cover")
        where = await library.place(session, box, acc.repo)
    path = where.full(picture.path)

    def body(start: int, length: int) -> Any:
        return library.read_range(where.op, path, start, length)

    return serve(
        request,
        size=picture.size,
        etag=picture.sha256,
        media_type=picture.media_type,
        filename=picture.name,
        cache=COVER_CACHE,
        body=body,
    )
