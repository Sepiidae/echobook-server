"""Readers for importing from other library servers (ARCHITECTURE.md §2.11).

A library only: no tables or routes. The job queue runs an `ImportSource` as an import job, and
ingest writes what it yields. Every source reads and never writes; listings stream page by page;
credentials are `Secret`s that never reach a log, a repr or an error; paths and URLs from a
source are checked before use.
"""

from .base import HttpImportSource, ImportSource
from .http import Secret, SourceHttp, source_http
from .models import (
    Asset,
    AssetKind,
    AuthenticationFailed,
    Author,
    Book,
    Bookmark,
    Capability,
    Chapter,
    Collection,
    CollectionKind,
    Contributor,
    Identifier,
    ImportSourceError,
    Library,
    MalformedResponse,
    MediaKind,
    PaginationLoop,
    Position,
    Progress,
    ResponseTooLarge,
    Series,
    SeriesRef,
    SourceInfo,
    SourceUnavailable,
    UnsafePath,
    UnsafeURL,
    User,
)

__all__ = [
    "Asset",
    "AssetKind",
    "AuthenticationFailed",
    "Author",
    "Book",
    "Bookmark",
    "Capability",
    "Chapter",
    "Collection",
    "CollectionKind",
    "Contributor",
    "HttpImportSource",
    "Identifier",
    "ImportSource",
    "ImportSourceError",
    "Library",
    "MalformedResponse",
    "MediaKind",
    "PaginationLoop",
    "Position",
    "Progress",
    "ResponseTooLarge",
    "Secret",
    "Series",
    "SeriesRef",
    "SourceHttp",
    "SourceInfo",
    "SourceUnavailable",
    "UnsafePath",
    "UnsafeURL",
    "User",
    "source_http",
]
