"""Readers for importing from other library servers (ARCHITECTURE.md §2.11).

A library only: no tables or routes. The job queue runs an `ImportSource` as an import job, and
ingest writes what it yields. Every source reads and never writes; listings stream page by page;
credentials are `Secret`s that never reach a log, a repr or an error; paths and URLs from a
source are checked before use.
"""

from .audiobookshelf import AudiobookshelfSource
from .base import HttpImportSource, ImportSource
from .booklore import BookloreSource
from .calibre_library import CalibreLibrarySource
from .calibre_server import CalibreServerSource
from .http import Secret, SourceHttp, source_http
from .kavita import KavitaSource
from .komga import KomgaSource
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
    Forbidden,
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
from .storyteller import StorytellerSource

__all__ = [
    "Asset",
    "AssetKind",
    "AudiobookshelfSource",
    "AuthenticationFailed",
    "Author",
    "Book",
    "BookloreSource",
    "Bookmark",
    "CalibreLibrarySource",
    "CalibreServerSource",
    "Capability",
    "Chapter",
    "Collection",
    "CollectionKind",
    "Contributor",
    "Forbidden",
    "HttpImportSource",
    "Identifier",
    "ImportSource",
    "ImportSourceError",
    "KavitaSource",
    "KomgaSource",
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
    "StorytellerSource",
    "UnsafePath",
    "UnsafeURL",
    "User",
    "source_http",
]
