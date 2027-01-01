"""Audiobookshelf, over its REST API with an API token.

Targets Audiobookshelf 3.0.1 (advplyr/audiobookshelf at d590a580, December 2026); the endpoints
used have had the same shapes since 2.17. Sources: https://api.audiobookshelf.org and the server's
`server/routers/ApiRouter.js`, `server/controllers/*` and the `toOldJSON*` methods in
`server/models/*`.

- `GET /status` (no auth): server version.
- `GET /api/me`: the token's user, with its `mediaProgress` and `bookmarks`.
- `GET /api/libraries`; `GET /api/libraries/:id/items?limit&page&sort=addedAt` (minified items,
  paged with `total`); `GET /api/items/:id?expanded=1` for each item's files, chapters and
  metadata; `GET /api/libraries/:id/authors?limit&page`; `GET /api/libraries/:id/series?limit&page`.
- `GET /api/collections` (shared), `GET /api/playlists` (the token user's).
- Admin tokens only: `GET /api/users`, `GET /api/users/:id` (progress and bookmarks of each user).
- Files: `/api/items/:id/file/:ino/download`, covers `/api/items/:id/cover`, author images
  `/api/authors/:id/image`, all on the server's own host.

Podcast libraries are listed (as PODCAST) but their items are skipped, as §2.11 says.
The list endpoint cannot sort by `updatedAt`, so a re-sync walks the minified list and fetches
full details only for items changed since the last run.
"""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import quote

from ..catalogs.http import CatalogHttp
from .base import HttpImportSource, after
from .http import Secret, SourceHttp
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
    Library,
    MalformedResponse,
    MediaKind,
    Position,
    Progress,
    Series,
    SeriesRef,
    SourceInfo,
    SourceUnavailable,
    User,
)
from .paging import Page, paginate
from .values import as_dict, as_list, epoch_ms, fraction, integer, number, text

PAGE_SIZE = 100
ADMIN_TYPES = frozenset({"root", "admin"})

EBOOK_TYPES = {
    "epub": "application/epub+zip",
    "pdf": "application/pdf",
    "mobi": "application/x-mobipocket-ebook",
    "azw3": "application/vnd.amazon.ebook",
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
}


def _seg(value: str) -> str:
    """An id from the server, made safe as one path segment."""
    return quote(value, safe="")


class AudiobookshelfSource(HttpImportSource):
    slug = "audiobookshelf"
    name = "Audiobookshelf"
    capabilities = frozenset(
        {
            Capability.LIBRARIES,
            Capability.AUTHORS,
            Capability.SERIES,
            Capability.BOOKS,
            Capability.PROGRESS,
            Capability.BOOKMARKS,
            Capability.COLLECTIONS,
            Capability.USERS,
            Capability.DOWNLOADS,
        }
    )

    def __init__(self, http: CatalogHttp, base_url: str, token: Secret) -> None:
        super().__init__(
            SourceHttp(
                http, base_url, headers={"Authorization": Secret(f"Bearer {token.reveal()}")}
            )
        )
        self._me: dict[str, Any] | None = None

    async def _current_user(self) -> dict[str, Any]:
        if self._me is None:
            self._me = as_dict(await self.http.get_json("/api/me"))
        return self._me

    async def _is_admin(self) -> bool:
        return text((await self._current_user()).get("type")) in ADMIN_TYPES

    async def check(self) -> SourceInfo:
        self._me = None
        me = await self._current_user()
        try:
            version = text(as_dict(await self.http.get_json("/status")).get("serverVersion"))
        except (SourceUnavailable, MalformedResponse):
            version = None  # a proxied server that hides /status still imports
        return SourceInfo(
            name=self.name,
            version=version,
            user=text(me.get("username")),
            is_admin=text(me.get("type")) in ADMIN_TYPES,
            capabilities=self.capabilities,
        )

    async def libraries(self) -> AsyncIterator[Library]:
        data = as_dict(await self.http.get_json("/api/libraries"))
        for raw in as_list(data.get("libraries")):
            library = _library(as_dict(raw))
            if library is not None:
                yield library

    async def _library_ids(self, library_id: str | None, *, books_only: bool = True) -> list[str]:
        if library_id is not None:
            return [library_id]
        return [
            lib.source_id
            async for lib in self.libraries()
            if not books_only or lib.kind != MediaKind.PODCAST
        ]

    def _paged(self, path: str, what: str, **params: str | int) -> AsyncIterator[dict[str, Any]]:
        async def fetch(number: int, _cursor: str | None) -> Page[dict[str, Any]]:
            data = as_dict(
                await self.http.get_json(
                    path, params={"limit": PAGE_SIZE, "page": number, **params}
                )
            )
            items = [as_dict(r) for r in as_list(data.get("results")) if isinstance(r, dict)]
            return Page(
                items=items,
                keys=[str(i.get("id")) for i in items],
                total=integer(data.get("total")),
                has_more=len(items) >= PAGE_SIZE,
            )

        return paginate(fetch, what=what)

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        for lib in await self._library_ids(library_id):
            async for raw in self._paged(
                f"/api/libraries/{_seg(lib)}/authors", "authors", sort="addedAt"
            ):
                author = self._author(raw)
                if author is not None:
                    yield author

    def _author(self, raw: dict[str, Any]) -> Author | None:
        source_id, name = text(raw.get("id")), text(raw.get("name"))
        if source_id is None or name is None:
            return None
        image = None
        if text(raw.get("imagePath")):
            image = Asset(
                kind=AssetKind.COVER,
                name="author.jpg",
                url=self.http.url(f"/api/authors/{_seg(source_id)}/image"),
            )
        asin = text(raw.get("asin"))
        return Author(
            source_id=source_id,
            name=name,
            sort_name=text(raw.get("lastFirst")),
            description=text(raw.get("description")),
            image=image,
            identifiers=(Identifier("asin", asin),) if asin else (),
        )

    async def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        for lib in await self._library_ids(library_id):
            async for raw in self._paged(
                f"/api/libraries/{_seg(lib)}/series", "series", sort="addedAt", minified=1
            ):
                source_id, name = text(raw.get("id")), text(raw.get("name"))
                if source_id is None or name is None:
                    continue
                books = raw.get("books")
                yield Series(
                    source_id=source_id,
                    name=name,
                    library_id=text(raw.get("libraryId")) or lib,
                    sort_name=text(raw.get("nameIgnorePrefix")),
                    description=text(raw.get("description")),
                    book_count=len(books) if isinstance(books, list) else None,
                )

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        for lib in await self._library_ids(library_id):
            async for raw in self._paged(
                f"/api/libraries/{_seg(lib)}/items", "library items", sort="addedAt", minified=1
            ):
                item_id = text(raw.get("id"))
                if item_id is None or text(raw.get("mediaType")) not in (None, "book"):
                    continue
                if not after(epoch_ms(raw.get("updatedAt")), since):
                    continue
                full = as_dict(
                    await self.http.get_json(f"/api/items/{_seg(item_id)}", params={"expanded": 1})
                )
                book = self._book(full or raw, lib)
                if book is not None:
                    yield book

    def _book(self, item: dict[str, Any], library_id: str) -> Book | None:
        item_id = text(item.get("id"))
        media = as_dict(item.get("media"))
        meta = as_dict(media.get("metadata"))
        title = text(meta.get("title"))
        if item_id is None or title is None:
            return None
        base = f"/api/items/{_seg(item_id)}"

        contributors: list[Contributor] = []
        for author in as_list(meta.get("authors")):
            author = as_dict(author)
            if name := text(author.get("name")):
                contributors.append(Contributor(name, "author", source_id=text(author.get("id"))))
        if not contributors and (names := text(meta.get("authorName"))):
            contributors.extend(Contributor(n.strip()) for n in names.split(",") if n.strip())
        for narrator in as_list(meta.get("narrators")):
            if name := text(narrator):
                contributors.append(Contributor(name, "narrator"))

        series = tuple(
            SeriesRef(
                name=name,
                index=text(as_dict(s).get("sequence")),
                source_id=text(as_dict(s).get("id")),
            )
            for s in as_list(meta.get("series"))
            if (name := text(as_dict(s).get("name")))
        )

        identifiers = []
        if isbn := text(meta.get("isbn")):
            identifiers.append(Identifier("isbn", isbn))
        if asin := text(meta.get("asin")):
            identifiers.append(Identifier("asin", asin))

        assets: list[Asset] = []
        audio_files = [as_dict(a) for a in as_list(media.get("audioFiles"))]
        for position, audio in enumerate(sorted(audio_files, key=_track_order)):
            if audio.get("exclude") is True:
                continue
            asset = self._file_asset(base, audio, AssetKind.AUDIO)
            if asset is not None:
                assets.append(_with(asset, index=position, duration=number(audio.get("duration"))))
        ebook = as_dict(media.get("ebookFile"))
        ebook_ino = text(ebook.get("ino"))
        if ebook:
            asset = self._file_asset(base, ebook, AssetKind.EBOOK)
            if asset is not None:
                fmt = (text(ebook.get("ebookFormat")) or "").lower()
                assets.append(_with(asset, media_type=EBOOK_TYPES.get(fmt) or asset.media_type))
        for lib_file in as_list(item.get("libraryFiles")):
            lib_file = as_dict(lib_file)
            if text(lib_file.get("fileType")) != "ebook" or text(lib_file.get("ino")) == ebook_ino:
                continue
            asset = self._file_asset(base, lib_file, AssetKind.SUPPLEMENT)
            if asset is not None:
                assets.append(asset)

        cover = None
        if text(media.get("coverPath")):
            cover = Asset(
                kind=AssetKind.COVER, name="cover.jpg", url=self.http.url(f"{base}/cover")
            )

        chapters = tuple(
            Chapter(
                title=text(c.get("title")) or f"Chapter {n + 1}",
                start=start,
                end=number(c.get("end")),
            )
            for n, c in enumerate(as_dict(c) for c in as_list(media.get("chapters")))
            if (start := number(c.get("start"))) is not None
        )

        has_audio = any(a.kind == AssetKind.AUDIO for a in assets)
        has_ebook = any(a.kind == AssetKind.EBOOK for a in assets)
        kind = (
            MediaKind.MIXED
            if has_audio and has_ebook
            else MediaKind.AUDIOBOOK
            if has_audio
            else MediaKind.EBOOK
            if has_ebook
            else MediaKind.UNKNOWN
        )
        extra = []
        if meta.get("explicit") is True:
            extra.append(("explicit", "true"))
        if meta.get("abridged") is True:
            extra.append(("abridged", "true"))

        return Book(
            source_id=item_id,
            title=title,
            library_id=text(item.get("libraryId")) or library_id,
            kind=kind,
            subtitle=text(meta.get("subtitle")),
            sort_title=text(meta.get("titleIgnorePrefix")),
            contributors=tuple(contributors),
            series=series,
            description=text(meta.get("description")),
            publisher=text(meta.get("publisher")),
            published=text(meta.get("publishedDate")) or text(meta.get("publishedYear")),
            language=text(meta.get("language")),
            tags=tuple(t for t in (text(x) for x in as_list(media.get("tags"))) if t),
            genres=tuple(g for g in (text(x) for x in as_list(meta.get("genres"))) if g),
            identifiers=tuple(identifiers),
            duration=number(media.get("duration")),
            chapters=chapters,
            assets=tuple(assets),
            cover=cover,
            added_at=epoch_ms(item.get("addedAt")),
            updated_at=epoch_ms(item.get("updatedAt")),
            extra=tuple(extra),
        )

    def _file_asset(self, base: str, raw: dict[str, Any], kind: AssetKind) -> Asset | None:
        ino = text(raw.get("ino"))
        if ino is None:
            return None
        meta = as_dict(raw.get("metadata"))
        return Asset(
            kind=kind,
            name=text(meta.get("filename"), limit=255) or ino,
            media_type=text(raw.get("mimeType")),
            size=integer(meta.get("size")),
            url=self.http.url(f"{base}/file/{_seg(ino)}/download"),
            source_id=ino,
        )

    async def _user_records(self) -> AsyncIterator[dict[str, Any]]:
        """The token's user, or every user (with progress and bookmarks) for an admin token."""
        if not await self._is_admin():
            yield await self._current_user()
            return
        data = as_dict(await self.http.get_json("/api/users"))
        for raw in as_list(data.get("users")):
            user_id = text(as_dict(raw).get("id"))
            if user_id is not None:
                yield as_dict(await self.http.get_json(f"/api/users/{_seg(user_id)}"))

    async def progress(self) -> AsyncIterator[Progress]:
        async for user in self._user_records():
            user_id = text(user.get("id"))
            if user_id is None:
                continue
            for raw in as_list(user.get("mediaProgress")):
                record = _progress(user_id, as_dict(raw))
                if record is not None:
                    yield record

    async def bookmarks(self) -> AsyncIterator[Bookmark]:
        async for user in self._user_records():
            user_id = text(user.get("id"))
            if user_id is None:
                continue
            for raw in as_list(user.get("bookmarks")):
                raw = as_dict(raw)
                book_id, seconds = text(raw.get("libraryItemId")), number(raw.get("time"))
                if book_id is None or seconds is None:
                    continue
                yield Bookmark(
                    user_id=user_id,
                    book_id=book_id,
                    position=Position(seconds=seconds),
                    title=text(raw.get("title")),
                    created_at=epoch_ms(raw.get("createdAt")),
                )

    async def collections(self) -> AsyncIterator[Collection]:
        data = as_dict(await self.http.get_json("/api/collections"))
        for raw in as_list(data.get("collections")):
            raw = as_dict(raw)
            source_id, name = text(raw.get("id")), text(raw.get("name"))
            if source_id is None or name is None:
                continue
            yield Collection(
                source_id=source_id,
                name=name,
                kind=CollectionKind.COLLECTION,
                library_id=text(raw.get("libraryId")),
                description=text(raw.get("description")),
                book_ids=tuple(
                    i for i in (text(as_dict(b).get("id")) for b in as_list(raw.get("books"))) if i
                ),
            )
        owner = text((await self._current_user()).get("id"))
        data = as_dict(await self.http.get_json("/api/playlists"))
        for raw in as_list(data.get("playlists")):
            raw = as_dict(raw)
            source_id, name = text(raw.get("id")), text(raw.get("name"))
            if source_id is None or name is None:
                continue
            yield Collection(
                source_id=source_id,
                name=name,
                kind=CollectionKind.PLAYLIST,
                owner_id=text(raw.get("userId")) or owner,
                library_id=text(raw.get("libraryId")),
                description=text(raw.get("description")),
                book_ids=tuple(
                    i
                    for entry in (as_dict(e) for e in as_list(raw.get("items")))
                    if not entry.get("episodeId") and (i := text(entry.get("libraryItemId")))
                ),
            )

    async def users(self) -> AsyncIterator[User]:
        try:
            data = as_dict(await self.http.get_json("/api/users"))
        except AuthenticationFailed:
            return  # not an admin token
        for raw in as_list(data.get("users")):
            raw = as_dict(raw)
            source_id, username = text(raw.get("id")), text(raw.get("username"))
            if source_id is None or username is None:
                continue
            yield User(
                source_id=source_id,
                username=username,
                email=text(raw.get("email")),
                is_admin=text(raw.get("type")) in ADMIN_TYPES,
                disabled=raw.get("isActive") is False or raw.get("isLocked") is True,
            )


def _library(raw: dict[str, Any]) -> Library | None:
    source_id, name = text(raw.get("id")), text(raw.get("name"))
    if source_id is None or name is None:
        return None
    media_type = text(raw.get("mediaType"))
    kind = {"book": MediaKind.MIXED, "podcast": MediaKind.PODCAST}.get(
        media_type or "", MediaKind.UNKNOWN
    )
    folders = tuple(
        f for f in (text(as_dict(x).get("fullPath")) for x in as_list(raw.get("folders"))) if f
    )
    return Library(source_id=source_id, name=name, kind=kind, folders=folders)


def _progress(user_id: str, raw: dict[str, Any]) -> Progress | None:
    book_id = text(raw.get("libraryItemId"))
    if (
        book_id is None
        or raw.get("episodeId")
        or text(raw.get("mediaItemType")) == "podcastEpisode"
    ):
        return None
    seconds = number(raw.get("currentTime"))
    audio_fraction = fraction(raw.get("progress"))
    ebook_fraction = fraction(raw.get("ebookProgress"))
    return Progress(
        user_id=user_id,
        book_id=book_id,
        position=Position(
            seconds=seconds if seconds else None,
            locator=text(raw.get("ebookLocation"), limit=4096),
        ),
        fraction=audio_fraction or ebook_fraction,
        finished=raw.get("isFinished") is True,
        started_at=epoch_ms(raw.get("startedAt")),
        finished_at=epoch_ms(raw.get("finishedAt")),
        updated_at=epoch_ms(raw.get("lastUpdate")),
    )


def _track_order(audio: dict[str, Any]) -> int:
    index = integer(audio.get("index"))
    return index if index is not None else 1 << 30


def _with(asset: Asset, **changes: Any) -> Asset:
    return replace(asset, **changes)
