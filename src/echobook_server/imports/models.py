"""Neutral records every import source yields, whatever server they came from.

Ids are the source's own, as strings: stable enough to re-sync by, and only meaningful together
with the source they came from. Nothing here is trusted: ingest re-checks every file it is given.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path


class ImportSourceError(Exception):
    """A source could not be read. Messages never contain tokens, keys or passwords."""


class SourceUnavailable(ImportSourceError):
    """Network failure, a refused request or an unexpected status."""


class AuthenticationFailed(ImportSourceError):
    """The source refused the credentials (401), or they do not allow this (403)."""


class Forbidden(AuthenticationFailed):
    """The credentials work but do not allow this (403): not an admin, a missing permission."""


class ResponseTooLarge(ImportSourceError):
    """A response or file exceeded its size limit."""


class MalformedResponse(ImportSourceError):
    """The source answered with something that is not the shape its API documents."""


class PaginationLoop(ImportSourceError):
    """The source kept returning pages we had already seen, or far more pages than it should."""


class UnsafePath(ImportSourceError):
    """A path from the source points outside the library root (traversal or a symlink out)."""


class UnsafeURL(ImportSourceError):
    """A URL from the source is not http(s), carries credentials, or points at another host."""


class Capability(StrEnum):
    """What a source can yield; a dry-run preview shows these before an import starts."""

    LIBRARIES = "libraries"
    AUTHORS = "authors"
    SERIES = "series"
    BOOKS = "books"
    PROGRESS = "progress"
    BOOKMARKS = "bookmarks"
    COLLECTIONS = "collections"
    USERS = "users"
    DOWNLOADS = "downloads"
    READ_ALONG = "read_along"


class MediaKind(StrEnum):
    EBOOK = "ebook"
    AUDIOBOOK = "audiobook"
    COMIC = "comic"
    MIXED = "mixed"
    PODCAST = "podcast"
    UNKNOWN = "unknown"


class AssetKind(StrEnum):
    EBOOK = "ebook"
    AUDIO = "audio"
    COMIC = "comic"
    COVER = "cover"
    SUPPLEMENT = "supplement"
    """A PDF booklet or other extra that comes with a book."""
    READ_ALONG = "read_along"
    """An EPUB 3 with Media Overlays aligned to the book's audio (Storyteller): the best source
    for a read-along sync map (ARCHITECTURE.md §2.9)."""


class CollectionKind(StrEnum):
    COLLECTION = "collection"
    SHELF = "shelf"
    READING_LIST = "reading_list"
    PLAYLIST = "playlist"


@dataclass(frozen=True, slots=True)
class Identifier:
    scheme: str
    """Lower case: `isbn`, `asin`, `goodreads`, `google`, `amazon`, `uuid`, `openlibrary`..."""
    value: str


@dataclass(frozen=True, slots=True)
class Contributor:
    name: str
    role: str = "author"
    """`author`, `narrator`, `translator`, `editor`, `illustrator`, `penciller`, ..."""
    sort_name: str | None = None
    source_id: str | None = None


@dataclass(frozen=True, slots=True)
class SeriesRef:
    name: str
    index: str | None = None
    """As the source writes it ("1", "2.5", "1-3"): ingest decides how to sort it."""
    source_id: str | None = None


@dataclass(frozen=True, slots=True)
class Chapter:
    title: str
    start: float
    """Seconds from the start of the book's audio."""
    end: float | None = None


@dataclass(frozen=True, slots=True)
class Asset:
    """One file of a book: either a file EchoBook can read (`path`) or one it can fetch (`url`).

    Fetch either kind through `ImportSource.download`, which applies the source's credentials,
    host and size checks. `path` has already been checked to lie inside the library root.
    """

    kind: AssetKind
    name: str
    """A display name (the file's base name); never used as a path."""
    media_type: str | None = None
    size: int | None = None
    path: Path | None = None
    url: str | None = None
    source_id: str | None = None
    index: int | None = None
    """Order among the book's audio tracks or parts."""
    duration: float | None = None
    """Seconds, for audio."""
    sha256: str | None = None


@dataclass(frozen=True, slots=True)
class Library:
    source_id: str
    name: str
    kind: MediaKind = MediaKind.UNKNOWN
    folders: tuple[str, ...] = ()
    """Where the source keeps the library on its own disk; informational only."""


@dataclass(frozen=True, slots=True)
class Author:
    source_id: str
    name: str
    sort_name: str | None = None
    description: str | None = None
    image: Asset | None = None
    identifiers: tuple[Identifier, ...] = ()


@dataclass(frozen=True, slots=True)
class Series:
    source_id: str
    name: str
    library_id: str | None = None
    sort_name: str | None = None
    description: str | None = None
    book_count: int | None = None
    cover: Asset | None = None


@dataclass(frozen=True, slots=True)
class Book:
    source_id: str
    title: str
    library_id: str | None = None
    kind: MediaKind = MediaKind.UNKNOWN
    subtitle: str | None = None
    sort_title: str | None = None
    contributors: tuple[Contributor, ...] = ()
    series: tuple[SeriesRef, ...] = ()
    description: str | None = None
    publisher: str | None = None
    published: str | None = None
    """A date or year as the source gives it (`2004`, `2004-05-01`)."""
    language: str | None = None
    tags: tuple[str, ...] = ()
    genres: tuple[str, ...] = ()
    identifiers: tuple[Identifier, ...] = ()
    rating: float | None = None
    """Out of 5."""
    page_count: int | None = None
    duration: float | None = None
    """Seconds of audio."""
    chapters: tuple[Chapter, ...] = ()
    assets: tuple[Asset, ...] = ()
    cover: Asset | None = None
    added_at: datetime | None = None
    updated_at: datetime | None = None
    """When the source last changed the item; re-sync imports only newer ones."""
    extra: tuple[tuple[str, str], ...] = ()
    """Anything else worth keeping, such as Calibre custom columns, as (name, value) pairs."""


@dataclass(frozen=True, slots=True)
class Position:
    """Where a reader or listener is. Any combination may be set; none means "the start"."""

    seconds: float | None = None
    page: int | None = None
    """1-based."""
    locator: str | None = None
    """An EPUB CFI, a Readium locator as JSON, or the source's own position string."""
    chapter: int | None = None
    asset_id: str | None = None
    """Which of the book's assets the position is in, if the source says."""


@dataclass(frozen=True, slots=True)
class Progress:
    user_id: str
    book_id: str
    position: Position = field(default_factory=Position)
    fraction: float | None = None
    """0.0 to 1.0."""
    finished: bool = False
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Bookmark:
    user_id: str
    book_id: str
    position: Position
    title: str | None = None
    note: str | None = None
    created_at: datetime | None = None
    source_id: str | None = None


@dataclass(frozen=True, slots=True)
class Collection:
    source_id: str
    name: str
    kind: CollectionKind = CollectionKind.COLLECTION
    owner_id: str | None = None
    """The user it belongs to; None for one shared across the server."""
    library_id: str | None = None
    description: str | None = None
    book_ids: tuple[str, ...] = ()
    """In the source's order. Series ids go in `series_ids` (Komga collections hold series)."""
    series_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class User:
    """A user of the source, for the admin to match to an EchoBook user. Never a password."""

    source_id: str
    username: str
    email: str | None = None
    display_name: str | None = None
    is_admin: bool = False
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class SourceInfo:
    """What `ImportSource.check` learned while connecting."""

    name: str
    version: str | None = None
    user: str | None = None
    """Who the credentials belong to."""
    is_admin: bool = False
    capabilities: frozenset[Capability] = frozenset()
