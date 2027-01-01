"""What the DLNA server shows from the library: a `ContentProvider` over the book tables.

The tree is root -> repos -> audiobooks -> their audio files. Only repos DLNA shares
(`config.dlna_shares_repo`: the server and the repo both allow it) and only READY books with at
least one audio file appear; everything else, media and covers included, looks absent.

Object ids carry a kind and a row id (`r:<repo>`, `b:<book>`, `f:<file>`, `c:<cover>`); the DLNA
server turns them into tokenized URLs, so they never reach the network as storage paths.
"""

import uuid
import zlib
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

import opendal
from sqlalchemy import Select, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import Settings, dlna_shares_repo
from ..dlna.provider import (
    ROOT_ID,
    ROOT_PARENT_ID,
    Art,
    Chapter,
    Container,
    ContainerKind,
    Item,
    MediaKind,
    MediaSource,
    Node,
    Page,
    SortKey,
    sort_nodes,
)
from ..metadata.model import AUDIO_FORMATS
from ..models import Book, BookFile, BookStatus, Cover, CoverKind, Repo
from ..security.crypto import SecretBox
from . import library

AUDIO = [str(f) for f in AUDIO_FORMATS]


@dataclass
class StorageSource:
    """A file on a repo's storage."""

    mime_type: str
    size: int
    op: opendal.AsyncOperator
    path: str

    async def read(self, start: int, end: int) -> AsyncIterator[bytes]:
        async for block in library.read_range(self.op, self.path, start, end - start + 1):
            yield block


def _parse(object_id: str) -> tuple[str, uuid.UUID] | None:
    kind, _, raw = object_id.partition(":")
    try:
        return kind, uuid.UUID(raw)
    except ValueError:
        return None


def _has_audio(book_id: Any) -> Any:
    return exists().where(BookFile.book_id == book_id, BookFile.format.in_(AUDIO))


def _stem(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else name


@dataclass
class LibraryProvider:
    settings: Settings
    maker: async_sessionmaker[AsyncSession]
    box: SecretBox

    # -- visibility ---------------------------------------------------------------------------

    def _shared(self, repo: Repo | None) -> bool:
        return repo is not None and dlna_shares_repo(self.settings, repo.dlna_enabled)

    async def _book(self, session: AsyncSession, book_id: uuid.UUID) -> tuple[Book, Repo] | None:
        book = await session.get(Book, book_id)
        if book is None or book.status != BookStatus.READY:
            return None
        repo = await session.get(Repo, book.repo_id)
        if repo is None or not self._shared(repo):
            return None
        return book, repo

    def _repos(self) -> Select[Repo]:
        if not self.settings.dlna_enabled:
            return select(Repo).where(Repo.id.is_(None))
        return select(Repo).where(Repo.dlna_enabled.is_(True))

    def _books(self, repo_id: uuid.UUID) -> Select[Book]:
        return select(Book).where(
            Book.repo_id == repo_id, Book.status == BookStatus.READY, _has_audio(Book.id)
        )

    # -- building nodes -----------------------------------------------------------------------

    async def _art(self, session: AsyncSession, book_ids: list[uuid.UUID]) -> dict[uuid.UUID, Art]:
        """Each book's cover, the thumbnail when there is one (TVs want small images)."""
        rows = (await session.scalars(select(Cover).where(Cover.book_id.in_(book_ids)))).all()
        art: dict[uuid.UUID, Art] = {}
        for cover in sorted(rows, key=lambda c: c.kind != CoverKind.THUMBNAIL):
            art.setdefault(cover.book_id, Art(f"c:{cover.id}", cover.media_type))
        return art

    async def _authors(self, session: AsyncSession, book_ids: list[uuid.UUID]) -> dict[Any, str]:
        people = await library.people_of(session, book_ids)
        result = {}
        for book_id, persons in people.items():
            names = [p.name for p in persons if p.role == "author"]
            if names:
                result[book_id] = ", ".join(names)
        return result

    async def _repo_node(self, session: AsyncSession, repo: Repo) -> Container:
        count = await session.scalar(
            select(func.count()).select_from(self._books(repo.id).subquery())
        )
        return Container(f"r:{repo.id}", ROOT_ID, repo.name, ContainerKind.REPO, count or 0)

    async def _book_nodes(self, session: AsyncSession, books: Sequence[Book]) -> list[Container]:
        ids = [b.id for b in books]
        if not ids:
            return []
        art = await self._art(session, ids)
        authors = await self._authors(session, ids)
        counts = dict(
            (
                await session.execute(
                    select(BookFile.book_id, func.count())
                    .where(BookFile.book_id.in_(ids), BookFile.format.in_(AUDIO))
                    .group_by(BookFile.book_id)
                )
            ).all()
        )
        return [
            Container(
                f"b:{b.id}",
                f"r:{b.repo_id}",
                b.title,
                ContainerKind.BOOK,
                counts.get(b.id, 0),
                authors.get(b.id),
                art.get(b.id),
            )
            for b in books
        ]

    async def _file_nodes(
        self, session: AsyncSession, book: Book, files: Sequence[BookFile]
    ) -> list[Item]:
        art = (await self._art(session, [book.id])).get(book.id)
        author = (await self._authors(session, [book.id])).get(book.id)
        single = len(files) == 1
        return [
            Item(
                id=f"f:{f.id}",
                parent_id=f"b:{book.id}",
                title=book.title if single else _stem(f.name),
                kind=MediaKind.AUDIO,
                mime_type=f.media_type,
                size=f.size,
                duration=f.duration_ms / 1000 if f.duration_ms else None,
                creator=author,
                album=book.title,
                track_number=n + 1,
                date=book.published,
                chapters=tuple(
                    Chapter(str(c.get("title") or ""), float(c.get("start") or 0))
                    for c in f.chapters or []
                    if isinstance(c, dict)
                ),
                art=art,
            )
            for n, f in enumerate(files)
        ]

    async def _audio(self, session: AsyncSession, book_id: uuid.UUID) -> Sequence[BookFile]:
        return (
            await session.scalars(
                select(BookFile)
                .where(BookFile.book_id == book_id, BookFile.format.in_(AUDIO))
                .order_by(BookFile.position, BookFile.name)
            )
        ).all()

    # -- the protocol -------------------------------------------------------------------------

    async def system_update_id(self) -> int:
        """Changes when a shared repo or any of its books changes, is added or goes away."""
        async with self.maker() as session:
            shared = self._repos().subquery()
            repos = (
                await session.execute(select(func.count(), func.max(shared.c.updated_at)))
            ).one()
            books = (
                await session.execute(
                    select(func.count(), func.max(Book.updated_at)).where(
                        Book.repo_id.in_(self._repos().with_only_columns(Repo.id)),
                        Book.status == BookStatus.READY,
                    )
                )
            ).one()
        return zlib.crc32(repr((tuple(repos), tuple(books))).encode()) or 1

    async def get(self, object_id: str) -> Node | None:
        async with self.maker() as session:
            if object_id == ROOT_ID:
                count = await session.scalar(
                    select(func.count()).select_from(self._repos().subquery())
                )
                return Container(
                    ROOT_ID, ROOT_PARENT_ID, self.settings.dlna_name, ContainerKind.ROOT, count
                )
            parsed = _parse(object_id)
            if parsed is None:
                return None
            kind, row_id = parsed
            if kind == "r":
                repo = await session.get(Repo, row_id)
                if repo is None or not self._shared(repo):
                    return None
                return await self._repo_node(session, repo)
            if kind == "b":
                found = await self._book(session, row_id)
                if found is None or not await session.scalar(select(_has_audio(row_id))):
                    return None
                return (await self._book_nodes(session, [found[0]]))[0]
            if kind == "f":
                file = await session.get(BookFile, row_id)
                if file is None or file.format not in AUDIO:
                    return None
                found = await self._book(session, file.book_id)
                if found is None:
                    return None
                files = await self._audio(session, file.book_id)
                for node in await self._file_nodes(session, found[0], files):
                    if node.id == object_id:
                        return node
        return None

    async def children(
        self, object_id: str, offset: int, limit: int | None, sort: Sequence[SortKey]
    ) -> Page:
        async with self.maker() as session:
            if object_id == ROOT_ID:
                repos = (await session.scalars(self._repos().order_by(Repo.name, Repo.id))).all()
                nodes: list[Node] = [await self._repo_node(session, r) for r in repos]
                return self._page(sort_nodes(nodes, sort), offset, limit)
            parsed = _parse(object_id)
            if parsed is None:
                return Page([], 0)
            kind, row_id = parsed
            if kind == "r":
                repo = await session.get(Repo, row_id)
                if not self._shared(repo):
                    return Page([], 0)
                return await self._book_page(session, row_id, offset, limit, sort)
            if kind == "b":
                found = await self._book(session, row_id)
                if found is None:
                    return Page([], 0)
                files = await self._audio(session, row_id)
                items: list[Node] = list(await self._file_nodes(session, found[0], files))
                return self._page(sort_nodes(items, sort), offset, limit)
        return Page([], 0)

    @staticmethod
    def _page(nodes: list[Node], offset: int, limit: int | None) -> Page:
        end = None if limit is None else offset + limit
        return Page(nodes[offset:end], len(nodes))

    async def _book_page(
        self,
        session: AsyncSession,
        repo_id: uuid.UUID,
        offset: int,
        limit: int | None,
        sort: Sequence[SortKey],
    ) -> Page:
        """Books are sorted and paged in the database: a repo can hold thousands."""
        stmt = self._books(repo_id)
        total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        order: list[Any] = []
        for key in sort:
            column: Any = {
                "dc:title": Book.sort_title,
                "dc:creator": library.first_author_sort(Book.id),
                "dc:date": Book.published,
            }.get(key.field)
            if column is not None:
                order.append(column.desc() if key.descending else column.asc())
        stmt = stmt.order_by(*order, Book.sort_title, Book.id).offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        books = (await session.scalars(stmt)).all()
        return Page(await self._book_nodes(session, books), total)

    async def open(self, media_id: str) -> MediaSource | None:
        parsed = _parse(media_id)
        if parsed is None:
            return None
        kind, row_id = parsed
        async with self.maker() as session:
            row: BookFile | Cover | None
            if kind == "f":
                row = await session.get(BookFile, row_id)
                if row is not None and row.format not in AUDIO:
                    row = None
            elif kind == "c":
                row = await session.get(Cover, row_id)
            else:
                row = None
            if row is None:
                return None
            found = await self._book(session, row.book_id)
            if found is None:
                return None
            where = await library.place(session, self.box, found[1])
            return StorageSource(row.media_type, row.size, where.op, where.full(row.path))
