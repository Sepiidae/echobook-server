"""Komga (https://komga.org): comics, manga and ebooks.

Targets the REST API of Komga 1.19 to 1.30 (checked against 1.30.3, the OpenAPI at
`/v3/api-docs` and `komga/src/main/kotlin/org/gotson/komga/interfaces/api/rest`):

- Authentication: an API key in the `X-API-Key` header (Komga 1.13+), or HTTP Basic with the
  user's email and password.
- Books and series are listed with `POST /api/v1/books/list` and `POST /api/v1/series/list`
  (the search-condition bodies added in 1.19; the old `GET` listings are deprecated). Pages are
  Spring `Page` objects (`content`, `last`, `totalElements`), sorted on a unique key so that
  page boundaries are stable.
- Komga has no "changed since" filter: `since` is applied to each book's `lastModified`.
- Progress is the credential owner's own: `readProgress` on each book (page based), plus the
  Readium locator from `GET /api/v1/books/{id}/progression` for EPUBs. Komga has no bookmarks.
- Collections hold series; read lists hold books. Users come from `/api/v2/users` (admin only).

Publisher, language and genres live on the series in Komga; books fetch their series (with a
small cache: books are listed in file-path order, so a series' books arrive together).
"""

import base64
import json
import posixpath
import re
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from datetime import datetime
from typing import Any

from ..catalogs.http import CatalogHttp
from .base import HttpImportSource, after
from .http import Secret, SourceHttp
from .models import (
    Asset,
    AssetKind,
    AuthenticationFailed,
    Author,
    Book,
    Capability,
    Collection,
    CollectionKind,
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
    User,
)
from .paging import Page, paginate
from .values import as_dict, as_list, fraction, integer, iso_datetime, text

PAGE_SIZE = 100
SERIES_CACHE = 64
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# Komga's author roles (from ComicInfo) mapped to EchoBook's; others are kept as they are.
ROLES = {"writer": "author", "author": "author", "inker": "inker", "colorist": "colorist"}
EBOOK_TYPES = frozenset({"application/epub+zip", "application/pdf"})
COMIC_PROFILE = "DIVINA"


def _id(value: Any) -> str | None:
    """A Komga id (a TSID), or None: ids go into URL paths, so nothing else is accepted."""
    raw = text(value, limit=64)
    return raw if raw is not None and _ID.fullmatch(raw) else None


def _list_condition(field: str, value: str | None) -> dict[str, Any]:
    if value is None:
        return {}
    return {"condition": {field: {"operator": "is", "value": value}}}


class KomgaSource(HttpImportSource):
    slug = "komga"
    name = "Komga"
    capabilities = frozenset(
        {
            Capability.LIBRARIES,
            Capability.AUTHORS,
            Capability.SERIES,
            Capability.BOOKS,
            Capability.PROGRESS,
            Capability.COLLECTIONS,
            Capability.USERS,
            Capability.DOWNLOADS,
        }
    )

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        *,
        api_key: Secret | None = None,
        username: str | None = None,
        password: Secret | None = None,
        page_size: int = PAGE_SIZE,
    ) -> None:
        headers: dict[str, Secret] = {}
        if api_key is not None:
            headers["X-API-Key"] = api_key
        elif username is not None and password is not None:
            pair = f"{username}:{password.reveal()}".encode()
            headers["Authorization"] = Secret("Basic " + base64.b64encode(pair).decode("ascii"))
        else:
            raise ValueError("Komga needs an API key, or a username and password")
        super().__init__(SourceHttp(http, base_url, headers=headers))
        self.page_size = max(1, min(page_size, 500))
        self._me: dict[str, Any] | None = None
        self._series_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()

    # -- connecting ---------------------------------------------------------------------------

    async def _whoami(self) -> dict[str, Any]:
        if self._me is None:
            me = as_dict(await self.http.get_json("api/v2/users/me"))
            if _id(me.get("id")) is None:
                raise MalformedResponse("Komga did not say who the credentials belong to")
            self._me = me
        return self._me

    def _is_admin(self, me: Mapping[str, Any]) -> bool:
        return "ADMIN" in {r for r in as_list(me.get("roles")) if isinstance(r, str)}

    async def check(self) -> SourceInfo:
        me = await self._whoami()
        admin = self._is_admin(me)
        version = None
        if admin:
            # Actuator endpoints other than health are admin only.
            try:
                info = as_dict(await self.http.get_json("actuator/info", max_bytes=256 * 1024))
                version = text(as_dict(info.get("build")).get("version"), limit=64)
            except ImportSourceError:
                version = None
        capabilities = self.capabilities if admin else self.capabilities - {Capability.USERS}
        return SourceInfo(
            name=self.name,
            version=version,
            user=text(me.get("email"), limit=320),
            is_admin=admin,
            capabilities=capabilities,
        )

    # -- paging -------------------------------------------------------------------------------

    async def _spring_page(
        self,
        path: str,
        number: int,
        *,
        method: str = "GET",
        params: Mapping[str, str | int] | None = None,
        body: Any = None,
    ) -> Page[dict[str, Any]]:
        query: dict[str, str | int] = {"page": number, "size": self.page_size, **(params or {})}
        data = await self.http.get_json(path, method=method, params=query, json_body=body)
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise MalformedResponse("Komga answered with something other than a page")
        items = [item for item in data["content"] if isinstance(item, dict)]
        last = data.get("last")
        return Page(
            items=items,
            keys=[str(item.get("id")) for item in items],
            has_more=None if not isinstance(last, bool) else not last,
            total=integer(data.get("totalElements")),
        )

    def _pages(
        self,
        path: str,
        *,
        what: str,
        method: str = "GET",
        params: Mapping[str, str | int] | None = None,
        body: Any = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async def fetch(number: int, _cursor: str | None) -> Page[dict[str, Any]]:
            return await self._spring_page(path, number, method=method, params=params, body=body)

        return paginate(fetch, what=what)

    # -- listings -----------------------------------------------------------------------------

    async def libraries(self) -> AsyncIterator[Library]:
        data = await self.http.get_json("api/v1/libraries")
        for item in as_list(data):
            item = as_dict(item)
            library_id = _id(item.get("id"))
            name = text(item.get("name"), limit=512)
            if library_id is None or name is None:
                continue
            root = text(item.get("root"), limit=4096)
            yield Library(
                source_id=library_id,
                name=name,
                kind=_library_kind(item),
                folders=(root,) if root else (),
            )

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        params: dict[str, str | int] = {"sort": "name,asc"}
        if library_id is not None:
            params["library_id"] = library_id
        seen: set[str] = set()

        async def fetch(number: int, _cursor: str | None) -> Page[dict[str, Any]]:
            page = await self._spring_page("api/v2/authors", number, params=params)
            keys = [f"{item.get('name')}\x00{item.get('role')}" for item in page.items]
            return Page(page.items, keys, page.has_more, page.total)

        async for item in paginate(fetch, what="authors"):
            name = text(item.get("name"), limit=512)
            # Komga lists an author once per role and has no author ids: the name is the id.
            if name is None or name in seen:
                continue
            seen.add(name)
            yield Author(source_id=name, name=name)

    async def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        body = _list_condition("libraryId", library_id)
        async for item in self._pages(
            "api/v1/series/list?sort=name,asc&sort=createdDate,asc",
            what="series",
            method="POST",
            body=body,
        ):
            series = self._series(item)
            if series is not None:
                yield series

    def _series(self, item: Mapping[str, Any]) -> Series | None:
        series_id = _id(item.get("id"))
        meta = as_dict(item.get("metadata"))
        name = text(meta.get("title"), limit=1024) or text(item.get("name"), limit=1024)
        if series_id is None or name is None:
            return None
        return Series(
            source_id=series_id,
            name=name,
            library_id=_id(item.get("libraryId")),
            sort_name=text(meta.get("titleSort"), limit=1024),
            description=text(meta.get("summary")),
            book_count=integer(meta.get("totalBookCount")) or integer(item.get("booksCount")),
            cover=Asset(
                kind=AssetKind.COVER,
                name="cover.jpg",
                media_type="image/jpeg",
                url=self.http.url(f"api/v1/series/{series_id}/thumbnail"),
            ),
        )

    async def _series_meta(self, series_id: str) -> dict[str, Any]:
        cached = self._series_cache.get(series_id)
        if cached is not None:
            self._series_cache.move_to_end(series_id)
            return cached
        try:
            meta = as_dict(
                as_dict(await self.http.get_json(f"api/v1/series/{series_id}")).get("metadata")
            )
        except ImportSourceError as exc:
            if isinstance(exc, AuthenticationFailed):
                raise
            meta = {}
        self._series_cache[series_id] = meta
        while len(self._series_cache) > SERIES_CACHE:
            self._series_cache.popitem(last=False)
        return meta

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        async for item in self._book_items(_list_condition("libraryId", library_id)):
            updated = _latest(
                iso_datetime(item.get("lastModified")),
                iso_datetime(as_dict(item.get("metadata")).get("lastModified")),
            )
            if not after(updated, since):
                continue
            book_id = _id(item.get("id"))
            series_id = _id(item.get("seriesId"))
            series_meta = await self._series_meta(series_id) if series_id else {}
            book = self._book(item, series_meta, updated)
            if book is not None and book_id is not None:
                yield book

    def _book_items(self, body: Mapping[str, Any]) -> AsyncIterator[dict[str, Any]]:
        # `url` (the file's path) is unique, so pages never overlap or skip when names tie.
        return self._pages(
            "api/v1/books/list?sort=url,asc", what="books", method="POST", body=dict(body)
        )

    def _book(
        self, item: Mapping[str, Any], series_meta: Mapping[str, Any], updated: datetime | None
    ) -> Book | None:
        book_id = _id(item.get("id"))
        meta = as_dict(item.get("metadata"))
        media = as_dict(item.get("media"))
        title = text(meta.get("title"), limit=1024) or text(item.get("name"), limit=1024)
        if book_id is None or title is None:
            return None
        media_type = text(media.get("mediaType"), limit=128)
        kind = _book_kind(media_type, text(media.get("mediaProfile"), limit=32))
        file_name = posixpath.basename((text(item.get("url"), limit=4096) or "").replace("\\", "/"))
        asset = Asset(
            kind=AssetKind.EBOOK if kind is MediaKind.EBOOK else AssetKind.COMIC,
            name=file_name or book_id,
            media_type=media_type,
            size=integer(item.get("sizeBytes")),
            url=self.http.url(f"api/v1/books/{book_id}/file"),
            source_id=book_id,
        )
        contributors = []
        for author in as_list(meta.get("authors")):
            author = as_dict(author)
            name = text(author.get("name"), limit=512)
            if name is None:
                continue
            role = (text(author.get("role"), limit=64) or "writer").lower()
            contributors.append(Contributor(name=name, role=ROLES.get(role, role)))
        identifiers = []
        isbn = text(meta.get("isbn"), limit=32)
        if isbn:
            identifiers.append(Identifier("isbn", isbn))
        links = []
        for link in as_list(meta.get("links")):
            link = as_dict(link)
            url = text(link.get("url"), limit=2048)
            if url and url.startswith(("http://", "https://")):
                links.append((f"link:{text(link.get('label'), limit=128) or 'link'}", url))
        series_name = text(item.get("seriesTitle"), limit=1024)
        series: tuple[SeriesRef, ...] = ()
        if series_name and not item.get("oneshot"):
            series = (
                SeriesRef(
                    name=series_name,
                    index=text(meta.get("number"), limit=32),
                    source_id=_id(item.get("seriesId")),
                ),
            )
        genres = tuple(
            g for g in (text(v, limit=256) for v in as_list(series_meta.get("genres"))) if g
        )
        return Book(
            source_id=book_id,
            title=title,
            library_id=_id(item.get("libraryId")),
            kind=kind,
            contributors=tuple(contributors),
            series=series,
            description=text(meta.get("summary")),
            publisher=text(series_meta.get("publisher"), limit=512),
            published=text(meta.get("releaseDate"), limit=32),
            language=text(series_meta.get("language"), limit=32),
            tags=_texts(meta.get("tags")),
            genres=genres,
            identifiers=tuple(identifiers),
            page_count=integer(media.get("pagesCount")) or None,
            assets=(asset,),
            cover=Asset(
                kind=AssetKind.COVER,
                name="cover.jpg",
                media_type="image/jpeg",
                url=self.http.url(f"api/v1/books/{book_id}/thumbnail"),
            ),
            added_at=iso_datetime(item.get("created")),
            updated_at=updated,
            extra=tuple(links),
        )

    async def progress(self) -> AsyncIterator[Progress]:
        me = await self._whoami()
        user_id = str(me["id"])
        condition = {
            "condition": {
                "anyOf": [
                    {"readStatus": {"operator": "is", "value": "IN_PROGRESS"}},
                    {"readStatus": {"operator": "is", "value": "READ"}},
                ]
            }
        }
        async for item in self._book_items(condition):
            book_id = _id(item.get("id"))
            read = as_dict(item.get("readProgress"))
            if book_id is None or not read:
                continue
            page = integer(read.get("page"))
            pages = integer(as_dict(item.get("media")).get("pagesCount"))
            completed = read.get("completed") is True
            share = None
            if completed:
                share = 1.0
            elif page is not None and pages:
                share = fraction(page / pages)
            locator = None
            media_type = text(as_dict(item.get("media")).get("mediaType"), limit=128)
            if media_type == "application/epub+zip" and not completed:
                locator, total = await self._progression(book_id)
                if total is not None:
                    share = total
            yield Progress(
                user_id=user_id,
                book_id=book_id,
                position=Position(page=page if page else None, locator=locator),
                fraction=share,
                finished=completed,
                started_at=iso_datetime(read.get("created")),
                finished_at=iso_datetime(read.get("readDate")) if completed else None,
                updated_at=iso_datetime(read.get("lastModified")),
            )

    async def _progression(self, book_id: str) -> tuple[str | None, float | None]:
        """The Readium locator of an EPUB's position, as JSON, and its total progression."""
        body = await self.http.get_bytes(
            f"api/v1/books/{book_id}/progression",
            headers={"Accept": "application/vnd.readium.progression+json, application/json"},
            max_bytes=256 * 1024,
            ok_statuses=(200, 204, 404),
        )
        if not body.strip():
            return None, None
        try:
            data = as_dict(json.loads(body))
        except (ValueError, RecursionError):
            return None, None
        locator = as_dict(data.get("locator"))
        if not locator:
            return None, None
        total = fraction(as_dict(locator.get("locations")).get("totalProgression"))
        return json.dumps(locator, separators=(",", ":"), sort_keys=True), total

    async def collections(self) -> AsyncIterator[Collection]:
        async for item in self._pages("api/v1/collections", what="collections"):
            collection_id = _id(item.get("id"))
            name = text(item.get("name"), limit=512)
            if collection_id is None or name is None:
                continue
            yield Collection(
                source_id=collection_id,
                name=name,
                kind=CollectionKind.COLLECTION,
                series_ids=tuple(i for i in map(_id, as_list(item.get("seriesIds"))) if i),
            )
        async for item in self._pages("api/v1/readlists", what="read lists"):
            list_id = _id(item.get("id"))
            name = text(item.get("name"), limit=512)
            if list_id is None or name is None:
                continue
            yield Collection(
                source_id=list_id,
                name=name,
                kind=CollectionKind.READING_LIST,
                description=text(item.get("summary")),
                book_ids=tuple(i for i in map(_id, as_list(item.get("bookIds"))) if i),
            )

    async def users(self) -> AsyncIterator[User]:
        if not self._is_admin(await self._whoami()):
            return
        for item in as_list(await self.http.get_json("api/v2/users")):
            item = as_dict(item)
            user_id = _id(item.get("id"))
            email = text(item.get("email"), limit=320)
            if user_id is None or email is None:
                continue
            roles = {r for r in as_list(item.get("roles")) if isinstance(r, str)}
            yield User(source_id=user_id, username=email, email=email, is_admin="ADMIN" in roles)


def _texts(value: Any) -> tuple[str, ...]:
    return tuple(t for t in (text(v, limit=256) for v in as_list(value)) if t)


def _latest(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _library_kind(item: Mapping[str, Any]) -> MediaKind:
    cbx, pdf, epub = (item.get(k) is True for k in ("scanCbx", "scanPdf", "scanEpub"))
    if cbx and not (pdf or epub):
        return MediaKind.COMIC
    if (pdf or epub) and not cbx:
        return MediaKind.EBOOK
    return MediaKind.MIXED


def _book_kind(media_type: str | None, profile: str | None) -> MediaKind:
    if profile == COMIC_PROFILE:
        return MediaKind.COMIC
    if media_type in EBOOK_TYPES or profile in ("EPUB", "PDF"):
        return MediaKind.EBOOK
    return MediaKind.COMIC
