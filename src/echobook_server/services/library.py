"""The library: books with their people, series, files and covers, in a repo on its storage
location. Browsing, editing and deleting go through here, and so does the organise job when it
adds a book.

Files go through OpenDAL only. Every path is relative to the repo's folder and is built from
cleaned names (services.repos.render_path, ingest.paths), never from a raw user value."""

import asyncio
import contextlib
import posixpath
import re
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import opendal
from sqlalchemy import Select, and_, case, delete, exists, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import utcnow
from ..ingest.paths import stays_inside, with_suffix_number
from ..library import opf
from ..library.metadata import BookMetadata, Contributor, RoleName
from ..metadata import text
from ..models import (
    ACTIVE,
    Author,
    Book,
    BookAuthor,
    BookFile,
    BookStatus,
    Cover,
    CoverKind,
    IngestItem,
    Permission,
    Repo,
    Series,
    StorageGrant,
    StorageLocation,
    User,
    name_key,
)
from ..readalong import ALIGNMENT
from ..readalong import SIDECAR as SYNC_SIDECAR
from ..security.crypto import SecretBox
from ..storage import backends
from . import repos
from .auth import Conflict, InvalidInput
from .orgs import NotFound

COPY_BLOCK = 8 * 1024 * 1024
MAX_PATH = 690  # book_file.path holds 700
_NO_SERIES_NUMBER = re.compile(r"\{series_index(?::[^}]*)?\}\s*[-.]?\s*")
# Files beside a book's own that belong to the book: its metadata, read-along map and the
# generated audiobook's alignment. They move and go with the book.
SIDECARS = (opf.SIDECAR, SYNC_SIDECAR, ALIGNMENT)
SortName = Literal["title", "-title", "added", "-added", "author", "-author", "series", "published"]


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def isbn13(value: str | None) -> str | None:
    """ISBN-13 digits for any valid ISBN, so ISBN-10 and -13 of one edition compare equal."""
    digits = text.isbn(value or "")
    if digits is None:
        return None
    if len(digits) == 13:
        return digits
    core = "978" + digits[:9]
    check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)


# -- storage -----------------------------------------------------------------------------------


@dataclass
class Place:
    """A repo's files: its operator and its folder on the location."""

    repo: Repo
    location: StorageLocation
    op: opendal.AsyncOperator

    def full(self, path: str) -> str:
        if not stays_inside(path):
            raise InvalidInput("that path leaves the repo")
        return f"{self.repo.path}/{path}"


async def place(session: AsyncSession, box: SecretBox, repo: Repo) -> Place:
    location = await session.get(StorageLocation, repo.location_id)
    if location is None:
        raise NotFound()
    return Place(repo, location, backends.operator(location, box))


async def charge(session: AsyncSession, repo: Repo, delta: int) -> None:
    """Count bytes added to (or removed from) a repo against its location and grant."""
    if not delta:
        return
    for model, row_id in ((StorageLocation, repo.location_id), (StorageGrant, repo.grant_id)):
        if row_id is None:
            continue
        used = model.used_bytes
        await session.execute(
            update(model)
            .where(model.id == row_id)
            .values(used_bytes=case((used + delta < 0, 0), else_=used + delta))
            .execution_options(synchronize_session=False)
        )


async def exists_at(op: opendal.AsyncOperator, path: str) -> bool:
    try:
        return bool(await op.exists(path))
    except Exception:
        return False


async def copy_in(
    op: opendal.AsyncOperator, source: Any, target: str, total: int = 0, task: Any = None
) -> None:
    """Stream a local file (open, binary) into storage, reporting progress to a job task."""
    done = 0
    last = time.monotonic()
    async with await op.open(target, "wb") as out:
        while block := await asyncio.to_thread(source.read, COPY_BLOCK):
            await out.write(block)
            done += len(block)
            if task is not None and total and time.monotonic() - last > 1:
                last = time.monotonic()
                await task.progress(100 * done / total)


async def move_object(op: opendal.AsyncOperator, source: str, target: str) -> bool:
    """Move one file. Safe to repeat: once the source is gone and the target exists it's done.
    False if neither exists."""
    if not await exists_at(op, source):
        return await exists_at(op, target)
    if op.capability().rename:
        await op.rename(source, target)
    else:
        await op.copy(source, target)
        await op.delete(source)
    return True


async def remove_empty_folders(where: "Place", folder: str) -> None:
    """Remove a folder and then its parents, as far as each is empty (the fs backend refuses
    to delete a folder that isn't)."""
    parts = folder.split("/")
    while parts:
        await remove_quietly(where.op, where.full("/".join(parts)) + "/")
        parts.pop()


async def remove_quietly(op: opendal.AsyncOperator, path: str) -> None:
    with contextlib.suppress(Exception):
        await op.delete(path)


async def read_range(
    op: opendal.AsyncOperator, path: str, start: int, length: int, block: int = 1024 * 1024
) -> AsyncIterator[bytes]:
    """Stream `length` bytes from `start`."""
    async with await op.open(path, "rb") as source:
        await source.seek(start)
        left = length
        while left > 0:
            data = bytes(await source.read(min(block, left)))
            if not data:
                break
            left -= len(data)
            yield data


# -- people and series -------------------------------------------------------------------------


async def ensure_author(
    maker: async_sessionmaker[AsyncSession], repo_id: uuid.UUID, person: Contributor
) -> uuid.UUID:
    """The author with this name in the repo, added if new. Its own short transaction, so two
    jobs adding the same new author both end up with the one row. Call it before the caller's
    own session writes anything (SQLite has one writer at a time)."""
    key = name_key(person.name)
    for _ in range(3):
        async with maker() as session:
            found = await session.scalar(
                select(Author.id).where(Author.repo_id == repo_id, Author.key == key)
            )
            if found is not None:
                return found
            row = Author(
                repo_id=repo_id,
                name=person.name,
                sort_name=(person.sort_name or text.sort_name(person.name))[:255],
                key=key,
            )
            session.add(row)
            try:
                await session.commit()
                return row.id
            except IntegrityError:
                await session.rollback()
    raise Conflict("something changed while the authors were being saved: try again")


async def ensure_series(
    maker: async_sessionmaker[AsyncSession], repo_id: uuid.UUID, name: str
) -> uuid.UUID:
    key = name_key(name)
    for _ in range(3):
        async with maker() as session:
            found = await session.scalar(
                select(Series.id).where(Series.repo_id == repo_id, Series.key == key)
            )
            if found is not None:
                return found
            row = Series(repo_id=repo_id, name=name[:255], key=key)
            session.add(row)
            try:
                await session.commit()
                return row.id
            except IntegrityError:
                await session.rollback()
    raise Conflict("something changed while the series was being saved: try again")


@dataclass
class Resolved:
    """A book's people and series as rows, ready to attach."""

    people: list[tuple[uuid.UUID, RoleName, int]] = field(default_factory=list)
    series_id: uuid.UUID | None = None


async def resolve(
    maker: async_sessionmaker[AsyncSession], repo_id: uuid.UUID, meta: BookMetadata
) -> Resolved:
    out = Resolved()
    positions: dict[str, int] = {}
    seen: set[tuple[uuid.UUID, str]] = set()
    for person in meta.contributors:
        author_id = await ensure_author(maker, repo_id, person)
        if (author_id, person.role) in seen:
            continue
        seen.add((author_id, person.role))
        position = positions.get(person.role, 0)
        positions[person.role] = position + 1
        out.people.append((author_id, person.role, position))
    if meta.series:
        out.series_id = await ensure_series(maker, repo_id, meta.series)
    return out


def apply(book: Book, meta: BookMetadata, resolved: Resolved) -> None:
    """Copy metadata onto a book's columns (people are attached by `attach_people`)."""
    book.title = meta.display_title()
    book.sort_title = (meta.sort_title or _sort_title(book.title))[:512]
    book.subtitle = meta.subtitle
    book.language = meta.language
    book.description = meta.description
    book.publisher = meta.publisher
    book.published = meta.published
    book.identifiers = dict(meta.identifiers)
    book.isbn = isbn13(meta.identifiers.get("isbn"))
    book.subjects = list(meta.subjects)
    book.series_id = resolved.series_id
    book.series_index = meta.series_index if resolved.series_id else None


def _sort_title(title: str) -> str:
    """'The Left Hand of Darkness' sorts as 'Left Hand of Darkness, The'."""
    for article in ("The ", "A ", "An "):
        if title.startswith(article) and len(title) > len(article):
            return f"{title[len(article) :]}, {article.strip()}"
    return title


async def attach_people(session: AsyncSession, book_id: uuid.UUID, resolved: Resolved) -> None:
    await session.execute(delete(BookAuthor).where(BookAuthor.book_id == book_id))
    for author_id, role, position in resolved.people:
        session.add(BookAuthor(book_id=book_id, author_id=author_id, role=role, position=position))


@dataclass
class Person:
    id: uuid.UUID
    name: str
    sort_name: str
    role: RoleName


async def people_of(
    session: AsyncSession, book_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Person]]:
    out: dict[uuid.UUID, list[Person]] = {book_id: [] for book_id in book_ids}
    if not book_ids:
        return out
    rows = await session.execute(
        select(BookAuthor.book_id, Author.id, Author.name, Author.sort_name, BookAuthor.role)
        .join(Author, Author.id == BookAuthor.author_id)
        .where(BookAuthor.book_id.in_(book_ids))
        .order_by(
            BookAuthor.book_id,
            case((BookAuthor.role == "author", 0), else_=1),
            BookAuthor.role,
            BookAuthor.position,
        )
    )
    for book_id, author_id, name, sort_name, role in rows.all():
        out[book_id].append(Person(author_id, name, sort_name, cast(RoleName, role)))
    return out


async def series_names(
    session: AsyncSession, series_ids: Sequence[uuid.UUID | None]
) -> dict[uuid.UUID, str]:
    ids = [s for s in set(series_ids) if s is not None]
    if not ids:
        return {}
    rows = await session.execute(select(Series.id, Series.name).where(Series.id.in_(ids)))
    return {row[0]: row[1] for row in rows.all()}


async def metadata_of(session: AsyncSession, book: Book) -> BookMetadata:
    """A book's metadata as the rows hold it."""
    people = (await people_of(session, [book.id]))[book.id]
    series = (
        (await series_names(session, [book.series_id])).get(book.series_id)
        if book.series_id
        else None
    )
    return BookMetadata(
        title=book.title,
        subtitle=book.subtitle,
        sort_title=book.sort_title,
        contributors=[Contributor(name=p.name, sort_name=p.sort_name, role=p.role) for p in people],
        series=series,
        series_index=book.series_index,
        language=book.language,
        publisher=book.publisher,
        published=book.published,
        description=book.description,
        identifiers=dict(book.identifiers or {}),
        subjects=list(book.subjects or []),
    )


# -- folders -----------------------------------------------------------------------------------


def folder_for(repo: Repo, meta: BookMetadata) -> str:
    """The folder the repo's path template gives a book. render_path cleans every value."""
    template = repo.path_template
    if not meta.series:
        # No series: no number either ("Author/Title", not "Author/00 - Title").
        template = _NO_SERIES_NUMBER.sub("", template) or template
    folder = repos.render_path(template, meta.template_values())
    return folder[:480].rstrip(" ./") or "Unknown"


async def free_folder(
    session: AsyncSession, where: Place, base: str, book_id: uuid.UUID | None = None
) -> str:
    """`base`, or `base (2)`, `base (3)`...: the first that no other book of the repo uses and
    that isn't already on the storage (files someone put there by hand)."""
    taken = set(
        await session.scalars(
            select(Book.folder).where(
                Book.repo_id == where.repo.id,
                Book.id != (book_id or uuid.UUID(int=0)),
                or_(Book.folder == base, Book.folder.like(_like_prefix(base + " (") + "%")),
            )
        )
    )
    for n in range(1, 1000):
        candidate = base if n == 1 else f"{base} ({n})"
        if candidate in taken:
            continue
        if await exists_at(where.op, where.full(candidate) + "/"):
            continue
        return candidate
    raise Conflict("too many books share that folder name")


def _like_prefix(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def free_name(
    session: AsyncSession,
    where: Place,
    book: Book,
    wanted: str,
    also_taken: set[str] | None = None,
) -> str:
    """A file name within the book's folder that no file of the book has and that isn't on the
    storage yet: 'Title.epub', then 'Title (2).epub'."""
    taken = set(await session.scalars(select(BookFile.name).where(BookFile.book_id == book.id)))
    taken |= {t.casefold() for t in taken} | (also_taken or set())
    reserved = {name.casefold() for name in SIDECARS}
    room = MAX_PATH - len(book.folder) - 1
    if len(wanted) > room:  # deep folders inside a long book folder: keep the file name only
        wanted = wanted.rsplit("/", 1)[-1]
        stem, ext = posixpath.splitext(wanted)
        wanted = stem[: max(1, room - len(ext) - 8)] + ext
    for n in range(1, 1000):
        candidate = wanted if n == 1 else with_suffix_number(wanted, n)
        if candidate in taken or candidate.casefold() in taken or candidate.casefold() in reserved:
            continue
        if candidate.casefold().startswith("cover") and "/" not in candidate:
            candidate = f"_{candidate}"  # cover.jpg and friends belong to the cover
            if candidate in taken:
                continue
        if await exists_at(where.op, where.full(f"{book.folder}/{candidate}")):
            continue
        return candidate
    raise Conflict("too many files share that name")


# -- the sidecar -------------------------------------------------------------------------------


async def write_sidecar(session: AsyncSession, where: Place, book: Book) -> None:
    """Rewrite `metadata.opf` in the book's folder from its rows."""
    meta = await metadata_of(session, book)
    files = (
        await session.scalars(
            select(BookFile).where(BookFile.book_id == book.id).order_by(BookFile.position)
        )
    ).all()
    cover = await session.scalar(
        select(Cover).where(Cover.book_id == book.id, Cover.kind == CoverKind.ORIGINAL)
    )
    document = opf.render(
        opf.OpfBook(
            id=book.id,
            metadata=meta,
            modified=book.updated_at or utcnow(),
            files=[opf.OpfFile(f.name, f.media_type) for f in files],
            cover=opf.OpfFile(cover.name, cover.media_type) if cover else None,
        )
    )
    await where.op.write(where.full(f"{book.folder}/{opf.SIDECAR}"), document)


# -- reading -----------------------------------------------------------------------------------


async def book_access(
    session: AsyncSession, user: User, book_id: uuid.UUID, needed: Permission = Permission.READ
) -> tuple[Book, repos.RepoAccess]:
    """A book the user may do `needed` to. Books being deleted, and books that are still being
    organised, are not found (except by their repo's writers, who see them organise)."""
    book = await session.get(Book, book_id, populate_existing=True)
    if book is None or book.status == BookStatus.DELETING:
        raise NotFound()
    acc = await repos.access(session, user, book.repo_id, needed)
    if book.status != BookStatus.READY and not acc.at_least(Permission.WRITE):
        raise NotFound()
    return book, acc


@dataclass
class BookQuery:
    q: str | None = None
    author_id: uuid.UUID | None = None
    series_id: uuid.UUID | None = None
    format: str | None = None
    sort: SortName = "title"
    limit: int = 50
    offset: int = 0


def first_author_sort(book_id: Any) -> Any:
    return (
        select(Author.sort_name)
        .join(BookAuthor, BookAuthor.author_id == Author.id)
        .where(BookAuthor.book_id == book_id, BookAuthor.role == "author")
        .order_by(BookAuthor.position)
        .limit(1)
        .scalar_subquery()
    )


def _books(repo_id: uuid.UUID | Sequence[uuid.UUID], query: BookQuery) -> Select[Book]:
    """Ready books of one repo, or of several (the OPDS feeds search every visible repo)."""
    in_repo = (
        Book.repo_id == repo_id if isinstance(repo_id, uuid.UUID) else Book.repo_id.in_(repo_id)
    )
    stmt = select(Book).where(in_repo, Book.status == BookStatus.READY)
    if query.q:
        pattern = f"%{_like_prefix(query.q.strip().lower())}%"
        by_person = exists().where(
            BookAuthor.book_id == Book.id,
            Author.id == BookAuthor.author_id,
            func.lower(Author.name).like(pattern, escape="\\"),
        )
        stmt = stmt.where(
            or_(
                func.lower(Book.title).like(pattern, escape="\\"),
                func.lower(Book.subtitle).like(pattern, escape="\\"),
                by_person,
            )
        )
    if query.author_id:
        stmt = stmt.where(
            exists().where(BookAuthor.book_id == Book.id, BookAuthor.author_id == query.author_id)
        )
    if query.series_id:
        stmt = stmt.where(Book.series_id == query.series_id)
    if query.format:
        stmt = stmt.where(
            exists().where(BookFile.book_id == Book.id, BookFile.format == query.format.lower())
        )
    return stmt


def _order(stmt: Select[Book], sort: SortName) -> Select[Book]:
    title = func.lower(Book.sort_title)
    orders: dict[str, list[Any]] = {
        "title": [title],
        "-title": [title.desc()],
        "added": [Book.created_at],
        "-added": [Book.created_at.desc()],
        "author": [func.lower(first_author_sort(Book.id)), title],
        "-author": [func.lower(first_author_sort(Book.id)).desc(), title],
        "series": [
            func.lower(select(Series.name).where(Series.id == Book.series_id).scalar_subquery()),
            Book.series_index,
            title,
        ],
        "published": [Book.published.desc(), title],
    }
    return stmt.order_by(*orders[sort], Book.id)


async def list_books(
    session: AsyncSession, repo_id: uuid.UUID | Sequence[uuid.UUID], query: BookQuery
) -> tuple[list[Book], int]:
    stmt = _books(repo_id, query)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await session.scalars(_order(stmt, query.sort).limit(query.limit).offset(query.offset))
    return list(rows.all()), int(total or 0)


async def files_of(
    session: AsyncSession, book_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[BookFile]]:
    out: dict[uuid.UUID, list[BookFile]] = {book_id: [] for book_id in book_ids}
    if book_ids:
        rows = await session.scalars(
            select(BookFile)
            .where(BookFile.book_id.in_(book_ids))
            .order_by(BookFile.book_id, BookFile.position, BookFile.name)
        )
        for row in rows.all():
            out[row.book_id].append(row)
    return out


async def covers_of(
    session: AsyncSession, book_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Cover]]:
    out: dict[uuid.UUID, list[Cover]] = {book_id: [] for book_id in book_ids}
    if book_ids:
        rows = await session.scalars(select(Cover).where(Cover.book_id.in_(book_ids)))
        for row in rows.all():
            out[row.book_id].append(row)
    return out


async def list_authors(
    session: AsyncSession,
    repo_id: uuid.UUID,
    q: str | None = None,
    role: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[tuple[Author, int]], int]:
    """Authors (and narrators, editors...) with at least one book, with their book counts."""
    stmt = (
        select(Author, func.count(func.distinct(Book.id)))
        .join(BookAuthor, BookAuthor.author_id == Author.id)
        .join(Book, and_(Book.id == BookAuthor.book_id, Book.status == BookStatus.READY))
        .where(Author.repo_id == repo_id)
        .group_by(Author.id, Author.repo_id, Author.name, Author.sort_name, Author.key)
        .group_by(Author.created_at, Author.updated_at)
    )
    if role:
        stmt = stmt.where(BookAuthor.role == role)
    if q:
        stmt = stmt.where(func.lower(Author.name).like(f"%{_like_prefix(q.lower())}%", escape="\\"))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await session.execute(
        stmt.order_by(func.lower(Author.sort_name), Author.id).limit(limit).offset(offset)
    )
    return [(row[0], int(row[1])) for row in rows.all()], int(total or 0)


async def list_series(
    session: AsyncSession,
    repo_id: uuid.UUID,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[tuple[Series, int]], int]:
    stmt = (
        select(Series, func.count(Book.id))
        .join(Book, and_(Book.series_id == Series.id, Book.status == BookStatus.READY))
        .where(Series.repo_id == repo_id)
        .group_by(Series.id, Series.repo_id, Series.name, Series.key)
        .group_by(Series.created_at, Series.updated_at)
    )
    if q:
        stmt = stmt.where(func.lower(Series.name).like(f"%{_like_prefix(q.lower())}%", escape="\\"))
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = await session.execute(
        stmt.order_by(func.lower(Series.name), Series.id).limit(limit).offset(offset)
    )
    return [(row[0], int(row[1])) for row in rows.all()], int(total or 0)


# -- editing -----------------------------------------------------------------------------------


async def update_book(
    session: AsyncSession,
    maker: async_sessionmaker[AsyncSession],
    box: SecretBox,
    user: User,
    book_id: uuid.UUID,
    changes: dict[str, Any],
    move: bool,
) -> tuple[Book, list[str]]:
    """Change a book's metadata (write permission). Returns the book and, when the path
    template now gives another folder and `move` is set, the folders its files must leave (the
    caller queues the move job). The new folder is reserved at once."""
    book, acc = await book_access(session, user, book_id, Permission.WRITE)
    if book.status != BookStatus.READY:
        raise Conflict("the book is still being organised")
    current = await metadata_of(session, book)
    try:
        merged = BookMetadata.model_validate({**current.model_dump(), **changes})
    except ValueError as exc:
        raise InvalidInput(f"that metadata isn't valid: {exc}") from None
    # New authors and series are added in their own transactions; end this one's reads first
    # (SQLite can't upgrade a read transaction that another connection has written past).
    await session.commit()
    resolved = await resolve(maker, book.repo_id, merged)
    apply(book, merged, resolved)
    await attach_people(session, book.id, resolved)
    book.updated_at = utcnow()
    leaving: list[str] = []
    if move and folder_for(acc.repo, merged) != folder_for(acc.repo, current):
        where = await place(session, box, acc.repo)
        new = await free_folder(session, where, folder_for(acc.repo, merged), book.id)
        if new != book.folder:
            leaving.append(book.folder)
            book.folder = new
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise Conflict("something changed while the book was being saved: try again") from None
    return book, leaving


async def lock_book(session: AsyncSession, book_id: uuid.UUID, *statuses: str) -> bool:
    """Take the book's row lock, if its status is one of `statuses`, until the transaction ends.
    Everything that writes a book's files takes it (organise, move, edit, delete), and deleting
    first marks the book under it, so nothing can add a file to a book being deleted."""
    result = await session.execute(
        update(Book)
        .where(Book.id == book_id, Book.status.in_(statuses))
        .values(updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return _rowcount(result) == 1


def _no_active_item(book_id: Any) -> Any:
    return ~exists().where(IngestItem.book_id == book_id, IngestItem.status.in_(ACTIVE))


async def mark_deleting(session: AsyncSession, book_id: uuid.UUID) -> bool:
    """Mark a book for deletion: a ready one, one already being deleted (to finish), or one left
    half-made by an organise job that no longer runs (no active ingest item points at it)."""
    result = await session.execute(
        update(Book)
        .where(
            Book.id == book_id,
            or_(
                Book.status.in_((BookStatus.READY, BookStatus.DELETING)),
                and_(Book.status == BookStatus.ORGANIZING, _no_active_item(Book.id)),
            ),
        )
        .values(status=BookStatus.DELETING)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(result) == 1


async def purge(
    session: AsyncSession, where: Place, book_id: uuid.UUID, item_id: uuid.UUID | None = None
) -> int:
    """Remove files from storage, then their rows, and give their space back. With `item_id`,
    only what that ingest item added; otherwise the whole book, which must already be marked
    DELETING (so nothing adds to it meanwhile). Commits. Returns the bytes freed."""
    book = await session.get(Book, book_id, populate_existing=True)
    if book is None:
        return 0
    file_query = select(BookFile).where(BookFile.book_id == book_id)
    cover_query = select(Cover).where(Cover.book_id == book_id)
    if item_id is not None:
        file_query = file_query.where(BookFile.ingest_item_id == item_id)
        cover_query = cover_query.where(Cover.ingest_item_id == item_id)
    files = (await session.scalars(file_query)).all()
    covers = (await session.scalars(cover_query)).all()
    for path in [f.path for f in files] + [c.path for c in covers]:
        await remove_quietly(where.op, where.full(path))
    freed = sum(f.size for f in files) + sum(c.size for c in covers)
    if item_id is None:
        folders = {book.folder} | {posixpath.dirname(f.path) for f in files}
        for folder in folders:
            if folder:
                for sidecar in SIDECARS:
                    await remove_quietly(where.op, where.full(f"{folder}/{sidecar}"))
                await remove_empty_folders(where, folder)
        await session.execute(delete(Book).where(Book.id == book_id))
    else:
        await session.execute(delete(BookFile).where(BookFile.id.in_([f.id for f in files])))
        await session.execute(delete(Cover).where(Cover.id.in_([c.id for c in covers])))
    await charge(session, where.repo, -freed)
    await session.commit()
    return freed


async def delete_book(
    session: AsyncSession, box: SecretBox, user: User, book_id: uuid.UUID
) -> None:
    """Delete a book and its files (manage permission). It is marked first, so it disappears at
    once and a repeated request finishes a deletion that was interrupted. A book still being
    organised can't be deleted, unless its organise job has stopped for good."""
    book = await session.get(Book, book_id, populate_existing=True)
    if book is None:
        raise NotFound()
    acc = await repos.access(session, user, book.repo_id, Permission.MANAGE)
    if not await mark_deleting(session, book_id):
        raise Conflict("the book is still being organised")
    await session.commit()
    await purge(session, await place(session, box, acc.repo), book_id)
