"""The interface every import source implements."""

import hashlib
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path

from ..catalogs.download import extension_for
from .http import Download, SourceHttp, Writer
from .models import (
    Asset,
    Author,
    Book,
    Bookmark,
    Capability,
    Collection,
    ImportSourceError,
    Library,
    Progress,
    Series,
    SourceInfo,
    User,
)
from .paths import read_chunks


async def _nothing[T]() -> AsyncIterator[T]:
    return
    yield


class ImportSource(ABC):
    """Another library server (or its data on disk) that EchoBook can read from.

    Sources only read: they never write to the server they import from. Every listing is an
    async iterator that fetches page by page, so a library of any size streams through in
    constant memory. Listings a source cannot provide yield nothing; `capabilities` says which
    ones it does. Progress and bookmarks belong to the user whose credentials are used, unless
    the source lets an admin read everyone's (then `users()` lists them too).
    """

    slug: str
    """Stable identifier, e.g. `audiobookshelf`."""
    name: str
    capabilities: frozenset[Capability] = frozenset()

    async def aclose(self) -> None:  # noqa: B027 - optional hook, most sources hold nothing
        """Release what the source holds open (a database connection, say)."""

    async def __aenter__(self) -> "ImportSource":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    @abstractmethod
    async def check(self) -> SourceInfo:
        """Connect and confirm the credentials work. Raises AuthenticationFailed or
        SourceUnavailable."""

    @abstractmethod
    def libraries(self) -> AsyncIterator[Library]: ...

    @abstractmethod
    def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        """Books in one library (or all), optionally only those changed after `since`.

        A source that cannot filter by date on the server filters after fetching."""

    def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        return _nothing()

    def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        return _nothing()

    def progress(self) -> AsyncIterator[Progress]:
        return _nothing()

    def bookmarks(self) -> AsyncIterator[Bookmark]:
        return _nothing()

    def collections(self) -> AsyncIterator[Collection]:
        return _nothing()

    def users(self) -> AsyncIterator[User]:
        return _nothing()

    @abstractmethod
    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        """Stream one asset into `write`, stopping with ResponseTooLarge past `max_bytes`."""


class HttpImportSource(ImportSource):
    """A source reached over HTTP; `download` fetches `asset.url` from the source's host."""

    def __init__(self, http: SourceHttp) -> None:
        self.http = http

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.http.base_url!r})"

    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        if asset.url is None:
            raise ImportSourceError("this asset has no URL to download")
        return await self.http.download(
            asset.url, write, max_bytes=max_bytes, media_type_hint=asset.media_type
        )


def after(when: datetime | None, since: datetime | None) -> bool:
    """True if an item changed at `when` should be included for a re-sync from `since`.

    Items without a date are always included: better to re-check than to miss them."""
    if since is None or when is None:
        return True
    if (when.tzinfo is None) != (since.tzinfo is None):
        when = when.replace(tzinfo=None)
        since = since.replace(tzinfo=None)
    return when > since


async def download_local(root: Path, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
    """Stream a local asset (checked again to lie inside `root`) into `write`."""
    if asset.path is None:
        raise ImportSourceError("this asset has no local path")
    digest = hashlib.sha256()
    size = 0
    async for chunk in read_chunks(root, asset.path, max_bytes=max_bytes):
        digest.update(chunk)
        size += len(chunk)
        await write(chunk)
    media_type = (asset.media_type or "application/octet-stream").split(";")[0].strip().lower()
    return Download(
        url=asset.path.as_uri(),
        media_type=media_type,
        size=size,
        sha256=digest.hexdigest(),
        extension=extension_for(media_type),
    )
