"""A Calibre library folder: its `metadata.db` plus the book folders beside it.

Targets the schema in Calibre's `resources/metadata_sqlite.sql` as of Calibre 9.22
(kovidgoyal/calibre@31a3b45a), and the custom column tables `db/backend.py` creates; older
libraries (Calibre 5 onward) have the same tables this reader uses.

The database is opened read-only and `immutable`, so SQLite takes no locks and writes no journal
or WAL files: the library is never changed, even while Calibre has it open. (Immutable also means
SQLite will not notice changes Calibre makes during an import; a re-sync picks them up.) Queries
run in a worker thread, in batches of books by id, so a library of any size streams through.

Everything in the database is untrusted. Book folders and file names are joined to the library
root with `paths.safe_join`: a path that is absolute, climbs out with `..`, or leads outside
through a symlink is dropped (the book is still listed, without that file). Only formats that
exist on disk as regular files are listed.

Progress and bookmarks come from the `last_read_positions` and `annotations` tables that
Calibre's viewer and content server fill in. Highlights are not imported (EchoBook has no record
for them yet). Calibre keeps its users in the server's own `server-users.sqlite`, not in the
library, so `users()` yields nothing.
"""

import asyncio
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote

from .base import ImportSource, after, download_local
from .http import Download, Writer
from .models import (
    Asset,
    AssetKind,
    Author,
    Book,
    Bookmark,
    Capability,
    Contributor,
    Identifier,
    ImportSourceError,
    Library,
    MalformedResponse,
    MediaKind,
    Position,
    Progress,
    Series,
    SeriesRef,
    SourceInfo,
    SourceUnavailable,
    UnsafePath,
)
from .paths import check_inside, safe_join
from .values import fraction, integer, iso_datetime, number, text

T = TypeVar("T")

BATCH = 500
_FORMAT = re.compile(r"[A-Za-z0-9_]{1,16}")

FORMATS: dict[str, tuple[AssetKind, str]] = {
    "EPUB": (AssetKind.EBOOK, "application/epub+zip"),
    "KEPUB": (AssetKind.EBOOK, "application/kepub+zip"),
    "PDF": (AssetKind.EBOOK, "application/pdf"),
    "MOBI": (AssetKind.EBOOK, "application/x-mobipocket-ebook"),
    "AZW": (AssetKind.EBOOK, "application/vnd.amazon.ebook"),
    "AZW3": (AssetKind.EBOOK, "application/vnd.amazon.ebook"),
    "FB2": (AssetKind.EBOOK, "application/x-fictionbook+xml"),
    "DOCX": (
        AssetKind.EBOOK,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "RTF": (AssetKind.EBOOK, "application/rtf"),
    "TXT": (AssetKind.EBOOK, "text/plain"),
    "TXTZ": (AssetKind.EBOOK, "application/zip"),
    "HTML": (AssetKind.EBOOK, "text/html"),
    "HTMLZ": (AssetKind.EBOOK, "application/zip"),
    "MD": (AssetKind.EBOOK, "text/markdown"),
    "CBZ": (AssetKind.COMIC, "application/vnd.comicbook+zip"),
    "CBR": (AssetKind.COMIC, "application/vnd.comicbook-rar"),
    "CB7": (AssetKind.COMIC, "application/x-cb7"),
    "M4B": (AssetKind.AUDIO, "audio/mp4"),
    "M4A": (AssetKind.AUDIO, "audio/mp4"),
    "MP3": (AssetKind.AUDIO, "audio/mpeg"),
    "FLAC": (AssetKind.AUDIO, "audio/flac"),
    "OGG": (AssetKind.AUDIO, "audio/ogg"),
    "OPUS": (AssetKind.AUDIO, "audio/ogg; codecs=opus"),
}

# Calibre's "no date" (UNDEFINED_DATE) is 0101-01-01.
_UNDEFINED_YEAR = 101


def _calibre_date(value: Any) -> datetime | None:
    parsed = iso_datetime(value)
    if parsed is None or parsed.year <= _UNDEFINED_YEAR:
        return None
    return parsed


def _placeholders(ids: Sequence[int]) -> str:
    return ",".join("?" * len(ids))


class _Column:
    __slots__ = ("datatype", "is_multiple", "label", "name", "normalized", "num")

    def __init__(
        self, num: int, label: str, name: str, datatype: str, is_multiple: bool, normalized: bool
    ) -> None:
        self.num = num
        self.label = label
        self.name = name
        self.datatype = datatype
        self.is_multiple = is_multiple
        self.normalized = normalized


class _Related:
    """Everything linked to one batch of books, keyed by book id."""

    def __init__(self) -> None:
        self.authors: dict[int, list[Contributor]] = defaultdict(list)
        self.series: dict[int, list[tuple[str, str]]] = defaultdict(list)
        self.tags: dict[int, list[str]] = defaultdict(list)
        self.languages: dict[int, list[str]] = defaultdict(list)
        self.identifiers: dict[int, list[tuple[str, str]]] = defaultdict(list)
        self.formats: dict[int, list[tuple[Any, Any, Any]]] = defaultdict(list)
        self.extra: dict[int, list[tuple[str, str]]] = defaultdict(list)
        self.publishers: dict[int, str] = {}
        self.comments: dict[int, str] = {}
        self.ratings: dict[int, int] = {}
        self.pages: dict[int, int] = {}


class CalibreLibrarySource(ImportSource):
    """Reads a Calibre library folder (the one holding `metadata.db`)."""

    slug = "calibre-library"
    name = "Calibre library"
    capabilities = frozenset(
        {
            Capability.LIBRARIES,
            Capability.AUTHORS,
            Capability.SERIES,
            Capability.BOOKS,
            Capability.PROGRESS,
            Capability.BOOKMARKS,
            Capability.DOWNLOADS,
        }
    )

    def __init__(self, root: Path, *, batch_size: int = BATCH) -> None:
        self.root = Path(root)
        self._batch = max(1, batch_size)
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._library_id: str | None = None

    def __repr__(self) -> str:
        return f"CalibreLibrarySource({str(self.root)!r})"

    # -- database access ---------------------------------------------------------------------

    def _open(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        try:
            root = self.root.resolve(strict=True)
            db = check_inside(root, safe_join(root, "metadata.db"))
        except FileNotFoundError:
            raise SourceUnavailable("no metadata.db in the Calibre library folder") from None
        if not db.is_file():
            raise SourceUnavailable("metadata.db is not a file")
        uri = "file:" + quote(db.as_posix(), safe="/:") + "?mode=ro&immutable=1"
        try:
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            conn.execute("PRAGMA query_only = ON")
            conn.execute("SELECT id FROM books LIMIT 1").fetchall()
        except sqlite3.Error as exc:
            raise MalformedResponse(f"not a readable Calibre database ({exc})") from None
        self._conn = conn
        self.root = root
        return conn

    async def _run(self, work: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:

            def call() -> T:
                conn = self._open()
                try:
                    return work(conn)
                except sqlite3.Error as exc:
                    raise MalformedResponse(f"Calibre database query failed ({exc})") from None

            return await asyncio.to_thread(call)

    async def _query(self, sql: str, params: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
        args = tuple(params)
        return await self._run(lambda conn: conn.execute(sql, args).fetchall())

    async def aclose(self) -> None:
        async with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def _id(self) -> str:
        if self._library_id is None:
            rows = await self._query("SELECT uuid FROM library_id LIMIT 1")
            self._library_id = (text(rows[0][0], limit=64) if rows else None) or "calibre"
        return self._library_id

    async def _tables(self) -> set[str]:
        rows = await self._query("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {row[0] for row in rows if isinstance(row[0], str)}

    # -- listings ----------------------------------------------------------------------------

    async def check(self) -> SourceInfo:
        await self._id()
        return SourceInfo(name=self.name, capabilities=self.capabilities)

    async def libraries(self) -> AsyncIterator[Library]:
        yield Library(source_id=await self._id(), name=self.root.name, kind=MediaKind.MIXED)

    async def _pages(self, sql: str) -> AsyncIterator[tuple[Any, ...]]:
        """Rows of `sql` (which selects `id` first and takes `WHERE id > ? ORDER BY id LIMIT ?`)."""
        last = -1
        while True:
            rows = await self._query(sql, (last, self._batch))
            if not rows:
                return
            for row in rows:
                yield row
            last = rows[-1][0]

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        if library_id is not None and library_id != await self._id():
            return
        sql = "SELECT id, name, sort, link FROM authors WHERE id > ? ORDER BY id LIMIT ?"
        async for id_, name, sort, link in self._pages(sql):
            name = text(name, limit=1000)
            if name is None:
                continue
            identifiers: tuple[Identifier, ...] = ()
            if (url := text(link, limit=2000)) and url.startswith(("http://", "https://")):
                identifiers = (Identifier("url", url),)
            yield Author(
                source_id=str(id_),
                name=name,
                sort_name=text(sort, limit=1000),
                identifiers=identifiers,
            )

    async def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        library = await self._id()
        if library_id is not None and library_id != library:
            return
        sql = (
            "SELECT s.id, s.name, s.sort, (SELECT COUNT(*) FROM books_series_link l"
            " WHERE l.series = s.id) FROM series s WHERE s.id > ? ORDER BY s.id LIMIT ?"
        )
        async for id_, name, sort, count in self._pages(sql):
            name = text(name, limit=1000)
            if name is None:
                continue
            yield Series(
                source_id=str(id_),
                name=name,
                library_id=library,
                sort_name=text(sort, limit=1000),
                book_count=integer(count),
            )

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        library = await self._id()
        if library_id is not None and library_id != library:
            return
        tables = await self._tables()
        columns = await self._custom_columns(tables)
        last = -1
        while True:
            rows = await self._query(
                "SELECT id, title, sort, timestamp, pubdate, series_index, path, uuid,"
                " has_cover, last_modified FROM books WHERE id > ? ORDER BY id LIMIT ?",
                (last, self._batch),
            )
            if not rows:
                return
            last = rows[-1][0]
            wanted = [row for row in rows if after(_calibre_date(row[9]), since)]
            if not wanted:
                continue
            ids = [row[0] for row in wanted]
            related = await self._run(
                lambda conn: _related(conn, ids, tables, columns)  # noqa: B023 - awaited here
            )
            for row in wanted:
                book = await asyncio.to_thread(self._book, row, related, library)
                if book is not None:
                    yield book

    async def _custom_columns(self, tables: set[str]) -> list[_Column]:
        if "custom_columns" not in tables:
            return []
        rows = await self._query(
            "SELECT id, label, name, datatype, is_multiple, normalized FROM custom_columns"
            " WHERE mark_for_delete = 0 ORDER BY id"
        )
        found: list[_Column] = []
        for id_, label, name, datatype, is_multiple, normalized in rows:
            num = integer(id_)
            label = text(label, limit=200)
            if num is None or label is None or datatype == "composite":
                continue
            table = f"custom_column_{num}"
            link = f"books_custom_column_{num}_link"
            if table not in tables or (normalized and link not in tables):
                continue
            found.append(
                _Column(
                    num,
                    label,
                    text(name, limit=200) or label,
                    str(datatype),
                    bool(is_multiple),
                    bool(normalized),
                )
            )
        return found

    def _book(self, row: tuple[Any, ...], related: _Related, library: str) -> Book | None:
        id_, title, sort, added, pubdate, series_index, path, uuid, has_cover, modified = row
        title = text(title, limit=2000)
        if title is None:
            return None
        key = int(id_)
        folder = text(path, limit=4096)
        assets: list[Asset] = []
        for fmt, name, size in related.formats.get(key, ()):
            asset = self._format_asset(key, folder, fmt, name, size)
            if asset is not None:
                assets.append(asset)
        cover = None
        if has_cover and folder is not None:
            cover = self._file_asset(
                folder, "cover.jpg", AssetKind.COVER, "image/jpeg", None, f"{key}:cover"
            )
        series = tuple(
            SeriesRef(name=name, index=_series_index(series_index), source_id=sid)
            for sid, name in related.series.get(key, ())
        )
        identifiers: list[Identifier] = [
            Identifier(scheme, value) for scheme, value in related.identifiers.get(key, ())
        ]
        if (book_uuid := text(uuid, limit=64)) is not None:
            identifiers.append(Identifier("uuid", book_uuid))
        rating = related.ratings.get(key)
        published = _calibre_date(pubdate)
        languages = related.languages.get(key, ())
        return Book(
            source_id=str(key),
            title=title,
            library_id=library,
            kind=_kind(assets),
            sort_title=text(sort, limit=2000),
            contributors=tuple(related.authors.get(key, ())),
            series=series,
            description=related.comments.get(key),
            publisher=related.publishers.get(key),
            published=published.date().isoformat() if published else None,
            language=languages[0] if languages else None,
            tags=tuple(related.tags.get(key, ())),
            identifiers=tuple(identifiers),
            rating=rating / 2 if rating else None,
            page_count=related.pages.get(key),
            assets=tuple(assets),
            cover=cover,
            added_at=_calibre_date(added),
            updated_at=_calibre_date(modified),
            extra=tuple(related.extra.get(key, ())),
        )

    def _format_asset(
        self, book: int, folder: str | None, fmt: Any, name: Any, size: Any
    ) -> Asset | None:
        fmt = text(fmt, limit=16)
        name = text(name, limit=1000)
        if folder is None or fmt is None or name is None or not _FORMAT.fullmatch(fmt):
            return None
        fmt = fmt.upper()
        kind, media_type = FORMATS.get(fmt, (AssetKind.EBOOK, "application/octet-stream"))
        return self._file_asset(
            folder, f"{name}.{fmt.lower()}", kind, media_type, integer(size), f"{book}:{fmt}"
        )

    def _file_asset(
        self,
        folder: str,
        file_name: str,
        kind: AssetKind,
        media_type: str,
        size: int | None,
        source_id: str,
    ) -> Asset | None:
        if "/" in file_name or "\\" in file_name:
            return None
        try:
            path = safe_join(self.root, f"{folder}/{file_name}")
        except UnsafePath:
            return None
        try:
            if not path.is_file():
                return None
            actual = path.stat().st_size
        except OSError:
            return None
        return Asset(
            kind=kind,
            name=file_name,
            media_type=media_type,
            size=actual,
            path=path,
            source_id=source_id,
        )

    async def progress(self) -> AsyncIterator[Progress]:
        if "last_read_positions" not in await self._tables():
            return
        sql = (
            "SELECT id, book, format, user, cfi, epoch, pos_frac FROM last_read_positions"
            " WHERE id > ? ORDER BY id LIMIT ?"
        )
        # Several devices (and formats) per user and book: keep the latest of each.
        latest: dict[tuple[str, int], tuple[float, Progress]] = {}
        async for _id, book, fmt, user, cfi, epoch, pos_frac in self._pages(sql):
            user_id = text(user, limit=200)
            book_id = integer(book)
            if user_id is None or book_id is None:
                continue
            when = number(epoch) or 0.0
            key = (user_id, book_id)
            if key in latest and latest[key][0] >= when:
                continue
            fmt_text = text(fmt, limit=16)
            latest[key] = (
                when,
                Progress(
                    user_id=user_id,
                    book_id=str(book_id),
                    position=Position(
                        locator=text(cfi, limit=10_000),
                        asset_id=f"{book_id}:{fmt_text.upper()}" if fmt_text else None,
                    ),
                    fraction=fraction(pos_frac),
                    updated_at=_epoch(when),
                ),
            )
        for _when, item in latest.values():
            yield item

    async def bookmarks(self) -> AsyncIterator[Bookmark]:
        if "annotations" not in await self._tables():
            return
        sql = (
            "SELECT id, book, format, user, annot_id, annot_data, timestamp FROM annotations"
            " WHERE annot_type = 'bookmark' AND id > ? ORDER BY id LIMIT ?"
        )
        async for _id, book, fmt, user, annot_id, data, stamp in self._pages(sql):
            user_id = text(user, limit=200)
            book_id = integer(book)
            if user_id is None or book_id is None or not isinstance(data, str):
                continue
            if len(data) > 1_000_000:
                continue
            try:
                annot = json.loads(data)
            except (ValueError, RecursionError):
                continue
            if not isinstance(annot, dict) or annot.get("removed"):
                continue
            fmt_text = text(fmt, limit=16)
            yield Bookmark(
                user_id=user_id,
                book_id=str(book_id),
                position=Position(
                    locator=text(annot.get("pos"), limit=10_000),
                    asset_id=f"{book_id}:{fmt_text.upper()}" if fmt_text else None,
                ),
                title=text(annot.get("title"), limit=1000),
                created_at=iso_datetime(annot.get("timestamp")) or _epoch(number(stamp)),
                source_id=text(annot_id, limit=200),
            )

    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        if asset.path is None:
            raise ImportSourceError("this asset has no local path")
        return await download_local(self.root, asset, write, max_bytes=max_bytes)


def _related(
    conn: sqlite3.Connection, ids: list[int], tables: set[str], columns: list[_Column]
) -> _Related:
    out = _Related()
    marks = _placeholders(ids)

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return conn.execute(sql.format(marks=marks), ids).fetchall()

    for book, aid, name, sort in rows(
        "SELECT l.book, a.id, a.name, a.sort FROM books_authors_link l"
        " JOIN authors a ON a.id = l.author WHERE l.book IN ({marks}) ORDER BY l.id"
    ):
        if (person := text(name, limit=1000)) is not None:
            out.authors[book].append(
                Contributor(person, "author", text(sort, limit=1000), str(aid))
            )
    for book, sid, name in rows(
        "SELECT l.book, s.id, s.name FROM books_series_link l"
        " JOIN series s ON s.id = l.series WHERE l.book IN ({marks}) ORDER BY l.id"
    ):
        if (series := text(name, limit=1000)) is not None:
            out.series[book].append((str(sid), series))
    for book, name in rows(
        "SELECT l.book, t.name FROM books_tags_link l"
        " JOIN tags t ON t.id = l.tag WHERE l.book IN ({marks}) ORDER BY l.id"
    ):
        if (tag := text(name, limit=500)) is not None:
            out.tags[book].append(tag)
    for book, code in rows(
        "SELECT l.book, g.lang_code FROM books_languages_link l"
        " JOIN languages g ON g.id = l.lang_code WHERE l.book IN ({marks})"
        " ORDER BY l.book, l.item_order"
    ):
        if (lang := text(code, limit=16)) is not None:
            out.languages[book].append(lang)
    for book, scheme, value in rows(
        "SELECT book, type, val FROM identifiers WHERE book IN ({marks}) ORDER BY id"
    ):
        scheme_text = text(scheme, limit=64)
        value_text = text(value, limit=1000)
        if scheme_text and value_text:
            out.identifiers[book].append((scheme_text.lower(), value_text))
    for book, fmt, name, size in rows(
        "SELECT book, format, name, uncompressed_size FROM data WHERE book IN ({marks}) ORDER BY id"
    ):
        out.formats[book].append((fmt, name, size))
    for book, name in rows(
        "SELECT l.book, p.name FROM books_publishers_link l"
        " JOIN publishers p ON p.id = l.publisher WHERE l.book IN ({marks})"
    ):
        if (publisher := text(name, limit=1000)) is not None:
            out.publishers[book] = publisher
    for book, body in rows("SELECT book, text FROM comments WHERE book IN ({marks})"):
        if (comment := text(body)) is not None:
            out.comments[book] = comment
    for book, rating in rows(
        "SELECT l.book, r.rating FROM books_ratings_link l"
        " JOIN ratings r ON r.id = l.rating WHERE l.book IN ({marks})"
    ):
        value = integer(rating)
        if value is not None and 0 < value <= 10:
            out.ratings[book] = value
    if "books_pages_link" in tables:
        for book, pages in rows(
            "SELECT book, pages FROM books_pages_link WHERE book IN ({marks}) AND pages > 0"
        ):
            if (count := integer(pages)) is not None:
                out.pages[book] = count
    for column in columns:
        _read_column(conn, column, ids, marks, out)
    return out


def _read_column(
    conn: sqlite3.Connection, column: _Column, ids: list[int], marks: str, out: _Related
) -> None:
    # Table names are built from the integer id only, never from text in the database.
    table = f"custom_column_{column.num}"
    link = f"books_custom_column_{column.num}_link"
    if column.normalized:
        extra = ", l.extra" if column.datatype == "series" else ", NULL"
        sql = (
            f"SELECT l.book, v.value{extra} FROM {link} l JOIN {table} v ON v.id = l.value"
            f" WHERE l.book IN ({marks}) ORDER BY l.id"
        )
    else:
        sql = f"SELECT book, value, NULL FROM {table} WHERE book IN ({marks})"
    values: dict[int, list[str]] = defaultdict(list)
    for book, value, index in conn.execute(sql, ids).fetchall():
        shown = _column_value(column.datatype, value)
        if shown is None:
            continue
        if column.datatype == "series" and (idx := _series_index(index)) is not None:
            shown = f"{shown} [{idx}]"
        values[book].append(shown)
    for book, parts in values.items():
        out.extra[book].append((column.name, ", ".join(parts)))


def _column_value(datatype: str, value: Any) -> str | None:
    if datatype == "bool":
        flag = integer(value)
        return None if flag is None else ("true" if flag else "false")
    if datatype == "rating":
        stars = integer(value)
        return None if not stars else f"{stars / 2:g}"
    if datatype == "datetime":
        when = _calibre_date(value)
        return when.isoformat() if when else None
    return text(value, limit=10_000)


def _series_index(value: Any) -> str | None:
    index = number(value)
    if index is None:
        return None
    return f"{index:g}"


_KINDS = {
    frozenset({AssetKind.EBOOK}): MediaKind.EBOOK,
    frozenset({AssetKind.AUDIO}): MediaKind.AUDIOBOOK,
    frozenset({AssetKind.COMIC}): MediaKind.COMIC,
}


def _kind(assets: list[Asset]) -> MediaKind:
    kinds = frozenset(asset.kind for asset in assets)
    if not kinds:
        return MediaKind.UNKNOWN
    return _KINDS.get(kinds, MediaKind.MIXED)


def _epoch(value: float | None) -> datetime | None:
    if not value or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None
