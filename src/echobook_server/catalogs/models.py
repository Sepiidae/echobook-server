"""Typed results shared by every catalog."""

from dataclasses import dataclass, field
from enum import StrEnum


class CatalogError(Exception):
    """A catalog could not answer: network failure, bad response or refused request."""


class NotFound(CatalogError):
    """The catalog has no book with that id."""


class UnsafeURL(CatalogError):
    """A URL is not http(s), or its host is not one this request may reach."""


class ResponseTooLarge(CatalogError):
    """A response or download exceeded its size limit."""


class RateLimited(CatalogError):
    """The site kept answering 429 (or asked us to wait longer than we are willing to)."""


class Kind(StrEnum):
    EBOOK = "ebook"
    AUDIOBOOK = "audiobook"


@dataclass(frozen=True, slots=True)
class Acquisition:
    """One downloadable file (or archive of files) for a book."""

    url: str
    media_type: str
    size: int | None = None
    """Size in bytes as the catalog reports it; may be approximate or missing."""
    title: str | None = None
    """What the catalog calls this format, e.g. "EPUB3 (with images)" or "Chapter 3"."""


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """A book as a catalog describes it."""

    catalog: str
    id: str
    """Catalog-local id, stable enough to pass back to `get` and `acquisitions`."""
    title: str
    kind: Kind = Kind.EBOOK
    authors: tuple[str, ...] = ()
    narrators: tuple[str, ...] = ()
    language: str | None = None
    subjects: tuple[str, ...] = ()
    description: str | None = None
    cover_url: str | None = None
    acquisitions: tuple[Acquisition, ...] = ()
    """Formats the catalog listed alongside the entry. `Catalog.acquisitions` may add more."""
    source_url: str | None = None
    """The book's page on the catalog's site, for attribution."""
    rights: str | None = None
    """Licence or rights statement, kept for attribution."""
    duration_seconds: int | None = None
    related_urls: tuple[str, ...] = field(default=())
    """Links to related texts, e.g. the Gutenberg source of a LibriVox recording."""


@dataclass(frozen=True, slots=True)
class SearchPage:
    entries: tuple[CatalogEntry, ...]
    page: int
    has_more: bool
    total: int | None = None
