"""Importing from other library servers (ARCHITECTURE.md §2.11).

The readers (`ImportSource` and one per server) only read: they never write to the server they
import from, listings stream page by page, credentials are `Secret`s that never reach a log, a
repr or an error, and paths and URLs from a source are checked before use. `connections` saves
and opens them (credentials sealed), `mapping` turns their records into ingest proposals, and
`sync` is the `import.sync` job that feeds ingest. The routes are in `api.imports`.
"""

from .audiobookshelf import AudiobookshelfSource
from .base import HttpImportSource, ImportSource
from .booklore import BookloreSource
from .calibre_library import CalibreLibrarySource
from .calibre_server import CalibreServerSource
from .http import Secret, SourceHttp, source_http
from .jellyfin import JellyfinSource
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
    "JellyfinSource",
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
