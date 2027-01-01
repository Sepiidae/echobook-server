"""BookLore (https://github.com/booklore-app/booklore), read through its REST API.

Targets BookLore v2.4.0 (`booklore-api` controllers and DTOs at that tag); BookLore publishes no
versioned API contract, so field names come from the Java DTOs and the web client's models.

What BookLore exposes, and how it maps:
- Auth: there are no API keys. `POST /api/v1/auth/login` with a username and password returns a
  JWT `accessToken` sent as `Authorization: Bearer`. An access token obtained elsewhere (an OIDC
  login, say) can be passed instead; without a password it cannot be renewed when it expires.
  Covers and author photos (`/api/v1/media/...`) take the JWT only as a `?token=` query
  parameter, so those downloads carry it in the URL (never logged or put in errors here).
- `GET /api/v1/libraries` → libraries. `GET /api/v1/books?withDescription=true` → every book the
  user can see, in **one unpaginated response**: it is read under `max_list_bytes` (256 MiB by
  default) and parsed whole, so memory grows with the library. Books carry metadata, identifiers,
  one series, authors, narrator, audiobook chapters and their files (primary, alternative formats,
  supplementary files), each downloadable by id.
- The book list also carries the **requesting user's** progress (EPUB CFI, PDF/comic page,
  audiobook position, KOReader/Kobo percentage) and read status, so `progress()` covers only the
  user whose credentials are used; BookLore has no admin endpoint for other users' progress.
- Bookmarks exist only per book (`GET /api/v1/bookmarks/book/{id}`): one request per book.
- Shelves (`GET /api/v1/shelves`, then each shelf's books) become SHELF collections. Magic
  (rule-based) shelves are not imported: they are queries, not lists.
- Authors (`GET /api/v1/authors`) with ASIN and photo. There is no series endpoint: series appear
  only as the name and number on each book.
- Users (`GET /api/v1/users`) need an admin account.
- Books have no modification time, so `books(since=...)` cannot filter: every book is returned
  and re-sync relies on dedupe. Downloads need BookLore's download permission.
"""

import contextlib
import posixpath
from collections.abc import AsyncIterator, Iterable
from datetime import datetime
from typing import Any

from ..catalogs.http import CatalogHttp
from .base import HttpImportSource
from .http import Download, Secret, SourceHttp, Writer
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
    Position,
    Progress,
    SeriesRef,
    SourceInfo,
    User,
)
from .values import as_dict, as_list, fraction, integer, iso_datetime, number, text

DEFAULT_MAX_LIST_BYTES = 256 * 1024 * 1024
"""BookLore sends whole lists at once; this caps one (the book list of a large library)."""

BASE_CAPABILITIES = frozenset(
    {
        Capability.LIBRARIES,
        Capability.AUTHORS,
        Capability.BOOKS,
        Capability.PROGRESS,
        Capability.BOOKMARKS,
        Capability.COLLECTIONS,
        Capability.DOWNLOADS,
    }
)

MEDIA_TYPES = {
    "epub": "application/epub+zip",
    "pdf": "application/pdf",
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
    "cb7": "application/x-cb7",
    "fb2": "application/x-fictionbook+xml",
    "mobi": "application/x-mobipocket-ebook",
    "azw3": "application/vnd.amazon.ebook",
    "azw": "application/vnd.amazon.ebook",
    "m4b": "audio/mp4",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
}

IDENTIFIERS = (
    ("isbn13", "isbn"),
    ("isbn10", "isbn"),
    ("asin", "asin"),
    ("goodreadsId", "goodreads"),
    ("googleId", "google"),
    ("hardcoverId", "hardcover"),
    ("comicvineId", "comicvine"),
    ("doubanId", "douban"),
    ("lubimyczytacId", "lubimyczytac"),
    ("ranobedbId", "ranobedb"),
    ("audibleId", "audible"),
)

FINISHED = frozenset({"READ"})


def _id(value: Any) -> str | None:
    """BookLore ids are longs; anything else is refused so it cannot steer a URL path."""
    number_ = integer(value)
    return str(number_) if number_ is not None and number_ >= 0 else None


def _file_name(value: Any) -> str:
    name = text(value, limit=1024) or ""
    return posixpath.basename(name.replace("\\", "/")) or "file"


def _extension(file: dict[str, Any]) -> str:
    ext = text(file.get("extension"), limit=16)
    if not ext:
        name = _file_name(file.get("fileName"))
        ext = name.rsplit(".", 1)[1] if "." in name else ""
    return ext.lower().lstrip(".")


def _kind(book_type: str | None) -> MediaKind:
    if book_type == "AUDIOBOOK":
        return MediaKind.AUDIOBOOK
    if book_type == "CBX":
        return MediaKind.COMIC
    if book_type:
        return MediaKind.EBOOK
    return MediaKind.UNKNOWN


def _asset_kind(book_type: str | None) -> AssetKind:
    if book_type == "AUDIOBOOK":
        return AssetKind.AUDIO
    if book_type == "CBX":
        return AssetKind.COMIC
    return AssetKind.EBOOK


def _seconds(ms: Any) -> float | None:
    value = number(ms)
    return value / 1000 if value is not None and value >= 0 else None


def _series_index(value: Any) -> str | None:
    index = number(value)
    if index is None:
        return None
    return str(int(index)) if index.is_integer() else str(index)


def _strings(value: Any) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for item in as_list(value):
        item_text = text(item, limit=512)
        if item_text:
            seen.setdefault(item_text, None)
    return tuple(seen)


class BookloreSource(HttpImportSource):
    slug = "booklore"
    name = "BookLore"
    capabilities = BASE_CAPABILITIES

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        *,
        username: str | None = None,
        password: Secret | None = None,
        access_token: Secret | None = None,
        max_list_bytes: int = DEFAULT_MAX_LIST_BYTES,
        with_bookmarks: bool = True,
    ) -> None:
        """Give `username` and `password` (preferred: the token can be renewed), or an
        `access_token` from an earlier login."""
        if access_token is None and (username is None or password is None):
            raise ValueError("BookLore needs a username and password, or an access token")
        super().__init__(SourceHttp(http, base_url))
        self._username = username
        self._password = password
        self._token: Secret | None = None
        self._media: SourceHttp | None = None
        self.max_list_bytes = max_list_bytes
        self.with_bookmarks = with_bookmarks
        self._me: dict[str, Any] | None = None
        if access_token is not None:
            self._use_token(access_token)

    def _use_token(self, token: Secret) -> None:
        self._token = token
        self.http.set_header("Authorization", Secret("Bearer " + token.reveal()))
        self._media = SourceHttp(
            self.http.http,
            self.http.base_url,
            params={"token": token},
            max_json_bytes=self.http.max_json_bytes,
        )

    async def _login(self) -> None:
        if self._username is None or self._password is None:
            raise AuthenticationFailed(f"{self.http.host}: the access token was refused")
        answer = await self.http.get_json(
            "/api/v1/auth/login",
            method="POST",
            json_body={"username": self._username, "password": self._password.reveal()},
            max_bytes=64 * 1024,
        )
        token = text(as_dict(answer).get("accessToken"), limit=16 * 1024)
        if token is None:
            raise MalformedResponse(f"{self.http.host} did not return an access token")
        try:
            self._use_token(Secret(token))
        except ValueError:
            raise MalformedResponse(f"{self.http.host} returned an unusable token") from None

    async def _get(self, path: str, **params: str | int) -> Any:
        """GET JSON, logging in first if needed and once more if the token has expired (401;
        a 403 is a missing permission and is raised as it is)."""
        if self._token is None:
            await self._login()
        try:
            return await self.http.get_json(
                path, params=params or None, max_bytes=self.max_list_bytes
            )
        except Forbidden:
            raise  # a missing permission: logging in again would not help
        except AuthenticationFailed:
            if self._password is None:
                raise
        await self._login()
        return await self.http.get_json(path, params=params or None, max_bytes=self.max_list_bytes)

    async def _list(self, path: str, **params: str | int) -> list[Any]:
        answer = await self._get(path, **params)
        if not isinstance(answer, list):
            raise MalformedResponse(f"{self.http.host}: expected a list from {path}")
        return answer

    async def _myself(self) -> dict[str, Any]:
        if self._me is None:
            self._me = as_dict(await self._get("/api/v1/users/me"))
        return self._me

    async def _is_admin(self) -> bool:
        return bool(as_dict((await self._myself()).get("permissions")).get("admin"))

    async def check(self) -> SourceInfo:
        self._me = None
        me = await self._myself()
        admin = await self._is_admin()
        version = None
        with contextlib.suppress(ImportSourceError):
            version = text(as_dict(await self._get("/api/v1/version")).get("current"), limit=64)
        capabilities = BASE_CAPABILITIES | ({Capability.USERS} if admin else set())
        return SourceInfo(
            name=self.name,
            version=version,
            user=text(me.get("username"), limit=256),
            is_admin=admin,
            capabilities=frozenset(capabilities),
        )

    async def libraries(self) -> AsyncIterator[Library]:
        for raw in await self._list("/api/v1/libraries"):
            item = as_dict(raw)
            library_id = _id(item.get("id"))
            if library_id is None:
                continue
            formats = {text(f) for f in as_list(item.get("allowedFormats"))} - {None}
            if formats == {"AUDIOBOOK"}:
                kind = MediaKind.AUDIOBOOK
            elif formats == {"CBX"}:
                kind = MediaKind.COMIC
            elif formats and "AUDIOBOOK" not in formats and "CBX" not in formats:
                kind = MediaKind.EBOOK
            else:
                kind = MediaKind.MIXED
            folders = tuple(
                p
                for p in (
                    text(as_dict(path).get("path"), limit=4096)
                    for path in as_list(item.get("paths"))
                )
                if p
            )
            yield Library(
                source_id=library_id,
                name=text(item.get("name"), limit=512) or f"Library {library_id}",
                kind=kind,
                folders=folders,
            )

    async def _books(self, *, with_description: bool) -> list[Any]:
        return await self._list(
            "/api/v1/books", withDescription="true" if with_description else "false"
        )

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        # `since` cannot be honoured: BookLore books carry no modification time.
        for raw in await self._books(with_description=True):
            item = as_dict(raw)
            if library_id is not None and _id(item.get("libraryId")) != library_id:
                continue
            book = self._book(item)
            if book is not None:
                yield book

    def _file_asset(
        self, book_id: str, file: dict[str, Any], *, primary: bool, supplement: bool
    ) -> Asset | None:
        file_id = _id(file.get("id"))
        if file_id is None and not primary:
            return None
        book_type = text(file.get("bookType"), limit=32)
        folder = bool(file.get("folderBased"))
        ext = _extension(file)
        media_type = "application/zip" if folder else MEDIA_TYPES.get(ext)
        path = (
            f"/api/v1/books/{book_id}/download"
            if primary
            else f"/api/v1/books/{book_id}/files/{file_id}/download"
        )
        size_kb = integer(file.get("fileSizeKb"))
        name = _file_name(file.get("fileName"))
        if folder and not name.endswith(".zip"):
            name += ".zip"
        return Asset(
            kind=AssetKind.SUPPLEMENT if supplement else _asset_kind(book_type),
            name=name,
            media_type=media_type,
            size=size_kb * 1024 if size_kb is not None and size_kb >= 0 else None,
            url=self.http.url(path),
            source_id=file_id,
        )

    def _book(self, item: dict[str, Any]) -> Book | None:
        book_id = _id(item.get("id"))
        if book_id is None:
            return None
        meta = as_dict(item.get("metadata"))
        primary = as_dict(item.get("primaryFile"))
        primary_type = text(primary.get("bookType"), limit=32)

        assets: list[Asset] = []
        if primary:
            asset = self._file_asset(book_id, primary, primary=True, supplement=False)
            if asset is not None:
                assets.append(asset)
        types = {primary_type}
        for raw in as_list(item.get("alternativeFormats")):
            file = as_dict(raw)
            types.add(text(file.get("bookType"), limit=32))
            asset = self._file_asset(book_id, file, primary=False, supplement=False)
            if asset is not None:
                assets.append(asset)
        for raw in as_list(item.get("supplementaryFiles")):
            asset = self._file_asset(book_id, as_dict(raw), primary=False, supplement=True)
            if asset is not None:
                assets.append(asset)

        types.discard(None)
        kind = _kind(primary_type)
        if "AUDIOBOOK" in types and len(types) > 1:
            kind = MediaKind.MIXED

        contributors = [Contributor(name=a) for a in _strings(meta.get("authors"))]
        narrators = text(meta.get("narrator"), limit=1024)
        if narrators:
            contributors += [
                Contributor(name=n.strip(), role="narrator")
                for n in narrators.split(",")
                if n.strip()
            ]

        identifiers: list[Identifier] = []
        for key, scheme in IDENTIFIERS:
            value = text(meta.get(key), limit=256)
            if value:
                identifiers.append(Identifier(scheme, value))

        series: tuple[SeriesRef, ...] = ()
        series_name = text(meta.get("seriesName"), limit=512)
        if series_name:
            series = (SeriesRef(series_name, _series_index(meta.get("seriesNumber"))),)

        audio = as_dict(meta.get("audiobookMetadata"))
        chapters: list[Chapter] = []
        for raw in as_list(audio.get("chapters")):
            chapter = as_dict(raw)
            start = _seconds(chapter.get("startTimeMs"))
            if start is None:
                continue
            chapters.append(
                Chapter(
                    title=text(chapter.get("title"), limit=1024) or f"Chapter {len(chapters) + 1}",
                    start=start,
                    end=_seconds(chapter.get("endTimeMs")),
                )
            )
        duration = number(audio.get("durationSeconds"))

        cover_path = f"/api/v1/media/book/{book_id}/cover"
        if kind == MediaKind.AUDIOBOOK and meta.get("audiobookCoverUpdatedOn"):
            cover_path = f"/api/v1/media/book/{book_id}/audiobook-cover"
        cover = None
        if not item.get("isPhysical") or meta.get("coverUpdatedOn"):
            cover = Asset(kind=AssetKind.COVER, name="cover.jpg", url=self.http.url(cover_path))

        extra: list[tuple[str, str]] = []
        for key in ("externalUrl", "contentRating", "ageRating", "seriesTotal", "abridged"):
            value = meta.get(key)
            value_text = (
                ("true" if value else "false")
                if isinstance(value, bool)
                else text(value, limit=2048)
            )
            if value_text:
                extra.append((key, value_text))
        if item.get("isPhysical"):
            extra.append(("physical", "true"))

        return Book(
            source_id=book_id,
            title=text(meta.get("title"), limit=2048)
            or text(item.get("title"), limit=2048)
            or _file_name(primary.get("fileName")),
            library_id=_id(item.get("libraryId")),
            kind=kind,
            subtitle=text(meta.get("subtitle"), limit=2048),
            contributors=tuple(contributors),
            series=series,
            description=text(meta.get("description")),
            publisher=text(meta.get("publisher"), limit=1024),
            published=text(meta.get("publishedDate"), limit=32),
            language=text(meta.get("language"), limit=32),
            tags=_strings(meta.get("tags")),
            genres=_strings(meta.get("categories")),
            identifiers=tuple(identifiers),
            page_count=integer(meta.get("pageCount")),
            duration=duration if duration is not None and duration >= 0 else None,
            chapters=tuple(chapters),
            assets=tuple(assets),
            cover=cover,
            added_at=iso_datetime(item.get("addedOn")),
            extra=tuple(extra),
        )

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        for raw in await self._list("/api/v1/authors"):
            item = as_dict(raw)
            author_id = _id(item.get("id"))
            name = text(item.get("name"), limit=1024)
            if author_id is None or name is None:
                continue
            asin = text(item.get("asin"), limit=64)
            image = None
            if item.get("hasPhoto"):
                image = Asset(
                    kind=AssetKind.COVER,
                    name="photo.jpg",
                    url=self.http.url(f"/api/v1/media/author/{author_id}/photo"),
                )
            yield Author(
                source_id=author_id,
                name=name,
                image=image,
                identifiers=(Identifier("asin", asin),) if asin else (),
            )

    async def progress(self) -> AsyncIterator[Progress]:
        user_id = _id((await self._myself()).get("id"))
        if user_id is None:
            return
        for raw in await self._books(with_description=False):
            item = as_dict(raw)
            book_id = _id(item.get("id"))
            if book_id is None:
                continue
            progress = _progress(user_id, book_id, item)
            if progress is not None:
                yield progress

    async def bookmarks(self) -> AsyncIterator[Bookmark]:
        if not self.with_bookmarks:
            return
        for raw in await self._books(with_description=False):
            book_id = _id(as_dict(raw).get("id"))
            if book_id is None:
                continue
            for mark in await self._list(f"/api/v1/bookmarks/book/{book_id}"):
                bookmark = _bookmark(book_id, as_dict(mark))
                if bookmark is not None:
                    yield bookmark

    async def collections(self) -> AsyncIterator[Collection]:
        for raw in await self._list("/api/v1/shelves"):
            item = as_dict(raw)
            shelf_id = _id(item.get("id"))
            if shelf_id is None:
                continue
            books = await self._list(f"/api/v1/shelves/{shelf_id}/books")
            yield Collection(
                source_id=shelf_id,
                name=text(item.get("name"), limit=512) or f"Shelf {shelf_id}",
                kind=CollectionKind.SHELF,
                owner_id=None if item.get("publicShelf") else _id(item.get("userId")),
                book_ids=_unique(_id(as_dict(b).get("id")) for b in books),
            )

    async def users(self) -> AsyncIterator[User]:
        if not await self._is_admin():
            return
        for raw in await self._list("/api/v1/users"):
            item = as_dict(raw)
            user_id = _id(item.get("id"))
            username = text(item.get("username"), limit=256)
            if user_id is None or username is None:
                continue
            yield User(
                source_id=user_id,
                username=username,
                email=text(item.get("email"), limit=320),
                display_name=text(item.get("name"), limit=256),
                is_admin=bool(as_dict(item.get("permissions")).get("admin")),
            )

    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        if asset.url is None:
            raise ImportSourceError("this asset has no URL to download")
        if self._token is None:
            await self._login()
        url = self.http.url(asset.url)  # refuses other hosts before any credential is sent
        media = "/api/v1/media/" in url.split("?", 1)[0]
        http = self._media if media and self._media is not None else self.http
        return await http.download(
            url, write, max_bytes=max_bytes, media_type_hint=asset.media_type
        )


def _unique(ids: Iterable[str | None]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for value in ids:
        if value is not None:
            seen.setdefault(value, None)
    return tuple(seen)


def _percent(value: Any) -> float | None:
    pct = number(value)
    return fraction(pct / 100) if pct is not None else None


def _progress(user_id: str, book_id: str, item: dict[str, Any]) -> Progress | None:
    primary_type = text(as_dict(item.get("primaryFile")).get("bookType"), limit=32)
    epub, pdf, cbx, audio, ko, kobo = (
        as_dict(item.get(key))
        for key in (
            "epubProgress",
            "pdfProgress",
            "cbxProgress",
            "audiobookProgress",
            "koreaderProgress",
            "koboProgress",
        )
    )

    candidates = [("EPUB", epub), ("PDF", pdf), ("CBX", cbx), ("AUDIOBOOK", audio)]
    candidates += [("KOREADER", ko), ("KOBO", kobo)]
    present = [(name, data) for name, data in candidates if data]
    present.sort(key=lambda pair: pair[0] != primary_type)  # the primary format's first
    chosen_kind, chosen = present[0] if present else (None, {})
    position = Position()
    if chosen_kind == "EPUB":
        position = Position(locator=text(chosen.get("cfi"), limit=4096))
    elif chosen_kind in ("PDF", "CBX"):
        page = integer(chosen.get("page"))
        position = Position(page=page if page is not None and page > 0 else None)
    elif chosen_kind == "AUDIOBOOK":
        position = Position(seconds=_seconds(chosen.get("positionMs")))
    status = text(item.get("readStatus"), limit=32)
    finished_at = iso_datetime(item.get("dateFinished"))
    updated_at = iso_datetime(item.get("lastReadTime"))
    if not chosen and status in (None, "UNSET", "UNREAD") and updated_at is None:
        return None
    return Progress(
        user_id=user_id,
        book_id=book_id,
        position=position,
        fraction=_percent(chosen.get("percentage")) if chosen else None,
        finished=status in FINISHED,
        finished_at=finished_at,
        updated_at=updated_at,
    )


def _bookmark(book_id: str, item: dict[str, Any]) -> Bookmark | None:
    user_id = _id(item.get("userId"))
    if user_id is None:
        return None
    cfi = text(item.get("cfi"), limit=4096)
    seconds = _seconds(item.get("positionMs"))
    if cfi is None and seconds is None:
        return None
    return Bookmark(
        user_id=user_id,
        book_id=_id(item.get("bookId")) or book_id,
        position=Position(locator=cfi, seconds=seconds),
        title=text(item.get("title"), limit=1024),
        note=text(item.get("notes")),
        created_at=iso_datetime(item.get("createdAt")),
        source_id=_id(item.get("id")),
    )
