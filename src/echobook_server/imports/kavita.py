"""Kavita (https://www.kavitareader.com), over its REST API with a user's auth key.

Targets Kavita 0.9.2 (December 2026; `Kavita.Server/Controllers` at tag v0.9.2), and works back to
0.8.x. Since 0.8.9 the auth key is accepted in an `x-api-key` header, which is what this reader
sends. If the server refuses that (older versions), it exchanges the key once for a JWT through
`POST /api/Plugin/authenticate` (the only request that carries the key in its query string) and
sends `Authorization: Bearer` instead. Enums come as integers, JSON is camelCase, and paged
listings take `PageNumber`/`PageSize` (from 1) with totals in a `Pagination` header.

**What a book is.** Kavita's unit of reading is the *chapter*: one file (or a folder of images)
with its own pages, metadata and per-user progress, inside a volume inside a series. So each
chapter becomes one `Book`, with its Kavita series as its `SeriesRef` (the index is the volume
number for whole-volume files, the chapter range otherwise, none for specials). Kavita series are
also listed as `Series` records. A chapter downloads as its single file, or as a zip Kavita builds
when the chapter is several files or loose images.

Progress, bookmarks, collections and reading lists belong to the key's user: Kavita has no API
for reading another user's progress, even as an admin. Bookmarks are Kavita's page bookmarks
(mostly image pages); its personal table of contents and annotations are not read. `since` is
applied per chapter after fetching (Kavita cannot filter chapters by modification date).
"""

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any

from ..catalogs.http import CatalogHttp, read_capped
from ..catalogs.models import ResponseTooLarge as CatalogTooLarge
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
    Collection,
    CollectionKind,
    Contributor,
    Identifier,
    Library,
    MalformedResponse,
    MediaKind,
    Position,
    Progress,
    ResponseTooLarge,
    Series,
    SeriesRef,
    SourceInfo,
    SourceUnavailable,
    User,
)
from .paging import DEFAULT_MAX_PAGES, Page, paginate
from .values import as_dict, as_list, integer, iso_datetime, number, text

API_VERSION = "0.9.2"
PLUGIN_NAME = "EchoBook"

# Kavita's sentinel numbers (Kavita.Models/Constants/ParserConstants.cs).
LOOSE_LEAF_VOLUME = -100_000
DEFAULT_CHAPTER = -100_000
SPECIAL_VOLUME = 100_000

# LibraryType: Manga, Comic (flexible), Book, Image, Light Novel, Comic (ComicVine).
LIBRARY_KINDS = {
    0: MediaKind.COMIC,
    1: MediaKind.COMIC,
    2: MediaKind.EBOOK,
    3: MediaKind.COMIC,
    4: MediaKind.EBOOK,
    5: MediaKind.COMIC,
}

# MangaFormat: Image, Archive, Unknown, Epub, Pdf.
FORMAT_IMAGE = 0
FORMAT_KINDS = {0: MediaKind.COMIC, 1: MediaKind.COMIC, 3: MediaKind.EBOOK, 4: MediaKind.EBOOK}

MEDIA_TYPES = {
    ".epub": "application/epub+zip",
    ".pdf": "application/pdf",
    ".cbz": "application/vnd.comicbook+zip",
    ".cbr": "application/vnd.comicbook-rar",
    ".cb7": "application/x-cb7",
    ".cbt": "application/x-cbt",
    ".zip": "application/zip",
    ".rar": "application/vnd.rar",
    ".7z": "application/x-7z-compressed",
}

AGE_RATINGS = {
    -1: "Not Applicable",
    1: "Rating Pending",
    2: "Early Childhood",
    3: "Everyone",
    4: "G",
    5: "Everyone 10+",
    6: "PG",
    7: "Kids to Adults",
    8: "Teen",
    9: "MA15+",
    10: "Mature 17+",
    11: "M",
    12: "R18+",
    13: "Adults Only 18+",
    14: "X18+",
}

# Chapter/series metadata lists and the role each becomes.
PEOPLE = (
    ("writers", "author"),
    ("translators", "translator"),
    ("editors", "editor"),
    ("pencillers", "penciller"),
    ("inkers", "inker"),
    ("colorists", "colorist"),
    ("letterers", "letterer"),
    ("coverArtists", "cover_artist"),
)

# External ids Kavita keeps on series and chapters, and the scheme each becomes.
EXTERNAL_IDS = (
    ("aniListId", "anilist"),
    ("malId", "mal"),
    ("hardcoverId", "hardcover"),
    ("metronId", "metron"),
    ("comicVineId", "comicvine"),
    ("mangaBakaId", "mangabaka"),
)

# SeriesFilterField.Libraries, FilterComparison.Contains, FilterCombination.And,
# SeriesSortField.CreatedDate (stable while new series are added during an import).
FIELD_LIBRARIES = 19
COMPARE_CONTAINS = 5
COMBINE_AND = 1
SORT_CREATED = 2
# PersonFilterField.Role / .Library, PersonRole.Writer.
PERSON_FIELD_ROLE = 1
PERSON_FIELD_LIBRARY = 5
ROLE_WRITER = 3

ADMIN_ROLE = "Admin"
LOGIN_ROLE = "Login"
MAX_PAGINATION_HEADER = 1024


@dataclass(frozen=True, slots=True)
class _Me:
    id: str
    username: str | None
    roles: frozenset[str]
    version: str | None

    @property
    def is_admin(self) -> bool:
        return ADMIN_ROLE in self.roles


def _id(value: Any) -> str | None:
    number_ = integer(value)
    return str(number_) if number_ is not None else None


def _kind_key(value: Any) -> int:
    result = integer(value)
    return -1 if result is None else result


def _number_label(value: Any) -> str | None:
    """Kavita's float numbers as people write them: 1.0 → "1", 2.5 → "2.5"."""
    result = number(value)
    if result is None:
        return None
    return str(int(result)) if result.is_integer() else str(result)


def _base_name(path: Any) -> str | None:
    """The file name from a path on the Kavita server (either separator); display only."""
    raw = text(path, limit=4096)
    if raw is None:
        return None
    name = PureWindowsPath(PurePosixPath(raw.replace("\\", "/")).name).name
    return name[:255] or None


def _titles(values: Any) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for item in as_list(values):
        title = text(as_dict(item).get("title"), limit=200)
        if title:
            seen.setdefault(title, None)
    return tuple(seen)


def _people(metadata: Mapping[str, Any]) -> tuple[Contributor, ...]:
    people: list[Contributor] = []
    for key, role in PEOPLE:
        for person in as_list(metadata.get(key)):
            person = as_dict(person)
            name = text(person.get("name"), limit=500)
            if name:
                people.append(Contributor(name=name, role=role, source_id=_id(person.get("id"))))
    return tuple(people)


def _external_ids(*records: Mapping[str, Any]) -> tuple[Identifier, ...]:
    found: dict[tuple[str, str], None] = {}
    for record in records:
        isbn = text(record.get("isbn"), limit=32)
        if isbn:
            found.setdefault(("isbn", isbn.replace("-", "")), None)
        for key, scheme in EXTERNAL_IDS:
            value = record.get(key)
            if integer(value) == 0:
                continue
            value = text(value, limit=64)
            if value and value != "0":
                found.setdefault((scheme, value), None)
    return tuple(Identifier(scheme, value) for scheme, value in found)


def _release(chapter: Mapping[str, Any], metadata: Mapping[str, Any]) -> str | None:
    released = iso_datetime(chapter.get("releaseDate"))
    if released is not None:
        return released.date().isoformat()
    year = integer(metadata.get("releaseYear"))
    return str(year) if year and year > 0 else None


class KavitaSource(HttpImportSource):
    slug = "kavita"
    name = "Kavita"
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

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        api_key: Secret,
        *,
        page_size: int = 100,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        super().__init__(SourceHttp(http, base_url, headers={"x-api-key": api_key}))
        self._api_key = api_key
        self.page_size = max(1, page_size)
        self.max_pages = max_pages
        self._me: _Me | None = None

    # -- connecting -----------------------------------------------------------------------

    async def _login_with_jwt(self) -> dict[str, Any]:
        """Older Kavita: trade the key for a JWT. The key goes in the query string here only."""
        login = SourceHttp(
            self.http.http,
            self.http.base_url,
            params={"apiKey": self._api_key},
            max_json_bytes=1024 * 1024,
        )
        data = as_dict(
            await login.get_json(
                "api/Plugin/authenticate", method="POST", params={"pluginName": PLUGIN_NAME}
            )
        )
        token = text(data.get("token"), limit=16_384)
        if token is None:
            raise AuthenticationFailed(f"{self.http.host} did not return a session token")
        self.http.set_header("Authorization", Secret(f"Bearer {token}"))
        return data

    async def _ensure(self) -> _Me:
        if self._me is not None:
            return self._me
        login: dict[str, Any] = {}
        try:
            account = as_dict(await self.http.get_json("api/Account"))
        except AuthenticationFailed:
            login = await self._login_with_jwt()
            try:
                account = as_dict(await self.http.get_json("api/Account"))
            except SourceUnavailable:
                account = {}
        username = text(account.get("username"), limit=200) or text(
            login.get("username"), limit=200
        )
        user_id = _id(account.get("id")) or username
        if user_id is None:
            raise MalformedResponse(f"{self.http.host} did not say who the key belongs to")
        roles = frozenset(
            role for role in (text(r, limit=100) for r in as_list(account.get("roles"))) if role
        )
        version = text(account.get("kavitaVersion"), limit=64) or text(
            login.get("kavitaVersion"), limit=64
        )
        # The account answer also holds the user's keys: nothing else from it is kept.
        self._me = _Me(id=user_id, username=username, roles=roles, version=version)
        return self._me

    async def check(self) -> SourceInfo:
        me = await self._ensure()
        capabilities = set(self.capabilities)
        if not me.is_admin:
            capabilities.discard(Capability.USERS)
        return SourceInfo(
            name=self.name,
            version=me.version,
            user=me.username,
            is_admin=me.is_admin,
            capabilities=frozenset(capabilities),
        )

    # -- paging -----------------------------------------------------------------------------

    async def _page(
        self,
        path: str,
        number_: int,
        *,
        method: str = "POST",
        body: Any = None,
        params: Mapping[str, str | int] | None = None,
    ) -> Page[dict[str, Any]]:
        query: dict[str, str | int] = {
            **(params or {}),
            "PageNumber": number_,
            "PageSize": self.page_size,
        }
        try:
            async with self.http.stream(
                path,
                method=method,
                params=query,
                json_body=body,
                headers={"Accept": "application/json"},
            ) as response:
                raw = await read_capped(response, self.http.max_json_bytes)
                header = response.headers.get("Pagination", "")
        except CatalogTooLarge as exc:
            raise ResponseTooLarge(str(exc)) from None
        try:
            items = json.loads(raw)
        except (ValueError, RecursionError):
            raise MalformedResponse(f"{self.http.host} did not answer with JSON") from None
        if not isinstance(items, list):
            raise MalformedResponse(f"{self.http.host} did not answer with a list")
        total = None
        if header and len(header) <= MAX_PAGINATION_HEADER:
            try:
                total = integer(as_dict(json.loads(header)).get("totalItems"))
            except (ValueError, RecursionError):
                total = None
        records = [as_dict(item) for item in items]
        return Page(
            items=records,
            keys=[str(record.get("id")) for record in records],
            has_more=len(records) >= self.page_size,
            total=total,
        )

    def _pages(
        self,
        path: str,
        what: str,
        *,
        method: str = "POST",
        body: Any = None,
        params: Mapping[str, str | int] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async def fetch(number_: int, _cursor: str | None) -> Page[dict[str, Any]]:
            return await self._page(path, number_, method=method, body=body, params=params)

        return paginate(fetch, first=1, max_pages=self.max_pages, what=what)

    async def _list(self, path: str, **kwargs: Any) -> list[dict[str, Any]]:
        data = await self.http.get_json(path, **kwargs)
        if not isinstance(data, list):
            raise MalformedResponse(f"{self.http.host} did not answer with a list")
        return [as_dict(item) for item in data]

    def _all_series(self, library_id: str | None) -> AsyncIterator[dict[str, Any]]:
        statements = []
        if library_id is not None:
            statements.append(
                {"comparison": COMPARE_CONTAINS, "field": FIELD_LIBRARIES, "value": library_id}
            )
        body = {
            "id": 0,
            "name": None,
            "statements": statements,
            "combination": COMBINE_AND,
            "sortOptions": {"sortField": SORT_CREATED, "isAscending": True},
            "limitTo": 0,
        }
        return self._pages("api/Series/v2", "series", body=body)

    # -- listings -------------------------------------------------------------------------

    async def libraries(self) -> AsyncIterator[Library]:
        await self._ensure()
        for library in await self._list("api/Library/libraries"):
            library_id = _id(library.get("id"))
            if library_id is None:
                continue
            folders = tuple(
                folder
                for folder in (text(f, limit=4096) for f in as_list(library.get("folders")))
                if folder
            )
            yield Library(
                source_id=library_id,
                name=text(library.get("name"), limit=500) or f"Library {library_id}",
                kind=LIBRARY_KINDS.get(_kind_key(library.get("type")), MediaKind.UNKNOWN),
                folders=folders,
            )

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        await self._ensure()
        statements: list[dict[str, Any]] = [
            {"comparison": COMPARE_CONTAINS, "field": PERSON_FIELD_ROLE, "value": str(ROLE_WRITER)}
        ]
        if library_id is not None:
            statements.append(
                {"comparison": COMPARE_CONTAINS, "field": PERSON_FIELD_LIBRARY, "value": library_id}
            )
        body = {"id": 0, "statements": statements, "combination": COMBINE_AND, "limitTo": 0}
        async for person in self._pages("api/Person/all", "people", body=body):
            person_id = _id(person.get("id"))
            name = text(person.get("name"), limit=500)
            if person_id is None or name is None:
                continue
            roles = [integer(role) for role in as_list(person.get("roles"))]
            if roles and ROLE_WRITER not in roles:
                continue  # the server ignored the filter: keep writers only
            identifiers = []
            asin = text(person.get("asin"), limit=32)
            if asin:
                identifiers.append(Identifier("asin", asin))
            hardcover = text(person.get("hardcoverId"), limit=64)
            if hardcover:
                identifiers.append(Identifier("hardcover", hardcover))
            image = None
            if person.get("hasCoverImage") is True:
                image = Asset(
                    kind=AssetKind.COVER,
                    name=f"person-{person_id}-cover",
                    url=f"api/Image/person-cover?personId={person_id}",
                    source_id=person_id,
                )
            yield Author(
                source_id=person_id,
                name=name,
                description=text(person.get("description")),
                image=image,
                identifiers=tuple(identifiers),
            )

    async def _metadata(self, series_id: str) -> dict[str, Any]:
        return as_dict(
            await self.http.get_json("api/Series/metadata", params={"seriesId": series_id})
        )

    async def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        await self._ensure()
        async for record in self._all_series(library_id):
            series_id = _id(record.get("id"))
            if series_id is None:
                continue
            metadata = await self._metadata(series_id)
            yield Series(
                source_id=series_id,
                name=text(record.get("name"), limit=1000) or f"Series {series_id}",
                library_id=_id(record.get("libraryId")),
                sort_name=text(record.get("sortName"), limit=1000),
                description=text(metadata.get("summary")),
                cover=Asset(
                    kind=AssetKind.COVER,
                    name=f"series-{series_id}-cover",
                    url=f"api/Image/series-cover?seriesId={series_id}",
                    source_id=series_id,
                ),
            )

    async def _volumes(self, series_id: str) -> list[dict[str, Any]]:
        return await self._list("api/Series/volumes", params={"seriesId": series_id})

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        await self._ensure()
        async for record in self._all_series(library_id):
            series_id = _id(record.get("id"))
            if series_id is None:
                continue
            volumes = await self._volumes(series_id)
            chapters = [
                (volume, as_dict(chapter))
                for volume in volumes
                for chapter in as_list(volume.get("chapters"))
                if after(iso_datetime(as_dict(chapter).get("lastModifiedUtc")), since)
            ]
            if not chapters:
                continue
            metadata = await self._metadata(series_id)
            for volume, chapter in chapters:
                book = self._book(record, metadata, volume, chapter)
                if book is not None:
                    yield book

    def _book(
        self,
        series: Mapping[str, Any],
        metadata: Mapping[str, Any],
        volume: Mapping[str, Any],
        chapter: Mapping[str, Any],
    ) -> Book | None:
        chapter_id = _id(chapter.get("id"))
        if chapter_id is None:
            return None
        series_id = _id(series.get("id"))
        series_name = text(series.get("name"), limit=1000) or f"Series {series_id}"
        volume_number = number(volume.get("minNumber"))
        chapter_number = number(chapter.get("minNumber"))
        special = chapter.get("isSpecial") is True or volume_number == SPECIAL_VOLUME
        whole_volume = chapter_number == DEFAULT_CHAPTER
        real_volume = volume_number not in (None, LOOSE_LEAF_VOLUME, SPECIAL_VOLUME)

        if special:
            index = None
        elif whole_volume and real_volume:
            index = _number_label(volume_number)
        else:
            index = text(chapter.get("range"), limit=32)
            if index == str(DEFAULT_CHAPTER):
                index = None

        title = text(chapter.get("titleName"), limit=1000)
        if title is None and special:
            title = text(chapter.get("title"), limit=1000) or text(chapter.get("range"), limit=1000)
        if title is None:
            parts = [series_name]
            if real_volume:
                parts.append(f"Vol. {text(volume.get('name'), limit=50) or index}")
            if not whole_volume:
                parts.append(f"Ch. {text(chapter.get('range'), limit=50)}")
            title = " ".join(parts)

        people = _people(chapter) or _people(metadata)
        publishers = [
            name
            for name in (
                text(as_dict(p).get("name"), limit=500)
                for p in as_list(chapter.get("publishers")) or as_list(metadata.get("publishers"))
            )
            if name
        ]
        age = AGE_RATINGS.get(integer(chapter.get("ageRating")) or 0) or AGE_RATINGS.get(
            integer(metadata.get("ageRating")) or 0
        )
        extra: list[tuple[str, str]] = []
        if age:
            extra.append(("age_rating", age))
        words = integer(chapter.get("wordCount"))
        if words:
            extra.append(("word_count", str(words)))

        asset = self._asset(chapter_id, chapter)
        formats = {integer(as_dict(f).get("format")) for f in as_list(chapter.get("files"))}
        kinds = {FORMAT_KINDS[f] for f in formats if f in FORMAT_KINDS}
        kind = kinds.pop() if len(kinds) == 1 else MediaKind.UNKNOWN
        pages = integer(chapter.get("pages"))

        return Book(
            source_id=chapter_id,
            title=title,
            library_id=_id(series.get("libraryId")),
            kind=kind,
            contributors=people,
            series=(SeriesRef(name=series_name, index=index, source_id=series_id),),
            description=text(chapter.get("summary")) or text(metadata.get("summary")),
            publisher=publishers[0] if publishers else None,
            published=_release(chapter, metadata),
            language=text(chapter.get("language"), limit=35)
            or text(metadata.get("language"), limit=35),
            tags=_titles(chapter.get("tags")) or _titles(metadata.get("tags")),
            genres=_titles(chapter.get("genres")) or _titles(metadata.get("genres")),
            identifiers=_external_ids(chapter, series),
            page_count=pages if pages and pages > 0 else None,
            assets=(asset,) if asset is not None else (),
            cover=Asset(
                kind=AssetKind.COVER,
                name=f"chapter-{chapter_id}-cover",
                url=f"api/Image/chapter-cover?chapterId={chapter_id}",
                source_id=chapter_id,
            ),
            added_at=iso_datetime(chapter.get("createdUtc")),
            updated_at=iso_datetime(chapter.get("lastModifiedUtc")),
            extra=tuple(extra),
        )

    def _asset(self, chapter_id: str, chapter: Mapping[str, Any]) -> Asset | None:
        files = [as_dict(f) for f in as_list(chapter.get("files"))]
        if not files:
            return None
        sizes = [integer(f.get("bytes")) for f in files]
        size = sum(s for s in sizes if s and s > 0) or None
        url = f"api/Download/chapter?chapterId={chapter_id}"
        formats = {integer(f.get("format")) for f in files}
        comic = bool(formats & {0, 1})
        kind = AssetKind.COMIC if comic else AssetKind.EBOOK
        if len(files) == 1 and integer(files[0].get("format")) != FORMAT_IMAGE:
            name = _base_name(files[0].get("filePath")) or f"chapter-{chapter_id}"
            suffix = PurePosixPath(name).suffix.lower()
            return Asset(
                kind=kind,
                name=name,
                media_type=MEDIA_TYPES.get(suffix),
                size=size,
                url=url,
                source_id=chapter_id,
            )
        # Several files, or a folder of images: Kavita zips them on the fly.
        return Asset(
            kind=kind,
            name=f"chapter-{chapter_id}.zip",
            media_type="application/zip",
            size=size,
            url=url,
            source_id=chapter_id,
        )

    async def progress(self) -> AsyncIterator[Progress]:
        me = await self._ensure()
        async for record in self._all_series(None):
            series_id = _id(record.get("id"))
            if series_id is None or not (integer(record.get("pagesRead")) or 0) > 0:
                continue  # SeriesDto carries the caller's pages read: skip unread series cheaply
            for volume in await self._volumes(series_id):
                for chapter in as_list(volume.get("chapters")):
                    progress = await self._chapter_progress(me, as_dict(chapter))
                    if progress is not None:
                        yield progress

    async def _chapter_progress(self, me: _Me, chapter: Mapping[str, Any]) -> Progress | None:
        chapter_id = _id(chapter.get("id"))
        read = integer(chapter.get("pagesRead")) or 0
        if chapter_id is None or read <= 0:
            return None
        pages = integer(chapter.get("pages")) or 0
        finished = pages > 0 and read >= pages
        updated = iso_datetime(chapter.get("lastReadingProgressUtc"))
        locator = None
        if not finished:
            # The exact place in an EPUB (an XPath Kavita calls bookScrollId).
            saved = as_dict(
                await self.http.get_json(
                    "api/Reader/get-progress",
                    params={"chapterId": chapter_id},
                    max_bytes=64 * 1024,
                )
            )
            locator = text(saved.get("bookScrollId"), limit=4096)
            updated = iso_datetime(saved.get("lastModifiedUtc")) or updated
        return Progress(
            user_id=me.id,
            book_id=chapter_id,
            position=Position(page=min(read, pages) if pages else read, locator=locator),
            fraction=min(1.0, read / pages) if pages else None,
            finished=finished,
            finished_at=updated if finished else None,
            updated_at=updated,
        )

    async def bookmarks(self) -> AsyncIterator[Bookmark]:
        me = await self._ensure()
        body = {"id": 0, "statements": [], "combination": COMBINE_AND, "limitTo": 0}
        for mark in await self._list("api/Reader/all-bookmarks", method="POST", json_body=body):
            chapter_id = _id(mark.get("chapterId"))
            page = integer(mark.get("page"))
            if chapter_id is None or page is None or page < 0:
                continue
            yield Bookmark(
                user_id=me.id,
                book_id=chapter_id,
                # Kavita counts pages from 0.
                position=Position(page=page + 1, locator=text(mark.get("xPath"), limit=4096)),
                title=text(mark.get("chapterTitle"), limit=1000),
                source_id=_id(mark.get("id")),
            )

    async def collections(self) -> AsyncIterator[Collection]:
        me = await self._ensure()
        for tag in await self._list("api/Collection", params={"ownedOnly": "false"}):
            tag_id = _id(tag.get("id"))
            if tag_id is None:
                continue
            series_ids = [
                series_id
                async for series_id in self._ids(
                    self._pages(
                        "api/Series/series-by-collection",
                        "collection series",
                        method="GET",
                        params={"collectionId": tag_id},
                    )
                )
            ]
            yield Collection(
                source_id=f"collection:{tag_id}",
                name=text(tag.get("title"), limit=1000) or f"Collection {tag_id}",
                kind=CollectionKind.COLLECTION,
                owner_id=self._owner(me, tag.get("owner")),
                description=text(tag.get("summary")),
                series_ids=tuple(series_ids),
            )
        async for reading_list in self._pages(
            "api/ReadingList/lists", "reading lists", params={"includePromoted": "true"}
        ):
            list_id = _id(reading_list.get("id"))
            if list_id is None:
                continue
            items = await self._list("api/ReadingList/items", params={"readingListId": list_id})
            items.sort(key=lambda item: integer(item.get("order")) or 0)
            chapter_ids = [c for c in (_id(item.get("chapterId")) for item in items) if c]
            yield Collection(
                source_id=f"reading-list:{list_id}",
                name=text(reading_list.get("title"), limit=1000) or f"Reading list {list_id}",
                kind=CollectionKind.READING_LIST,
                owner_id=self._owner(me, reading_list.get("ownerUserName")),
                description=text(reading_list.get("summary")),
                book_ids=tuple(chapter_ids),
            )

    @staticmethod
    async def _ids(records: AsyncIterator[dict[str, Any]]) -> AsyncIterator[str]:
        async for record in records:
            record_id = _id(record.get("id"))
            if record_id is not None:
                yield record_id

    @staticmethod
    def _owner(me: _Me, owner: Any) -> str | None:
        """Kavita names owners by user name. Ours are ours; anyone else's was promoted (shared)."""
        name = text(owner, limit=200)
        if name is None or (me.username is not None and name == me.username):
            return me.id
        return None

    async def users(self) -> AsyncIterator[User]:
        me = await self._ensure()
        if not me.is_admin:
            return
        try:
            members = await self._list("api/Users", params={"includePending": "true"})
        except AuthenticationFailed:
            return
        for member in members:
            member_id = _id(member.get("id"))
            username = text(member.get("username"), limit=200)
            if member_id is None or username is None:
                continue
            roles = {text(r, limit=100) for r in as_list(member.get("roles"))}
            yield User(
                source_id=member_id,
                username=username,
                email=text(member.get("email"), limit=320),
                is_admin=ADMIN_ROLE in roles,
                disabled=member.get("isPending") is True or not roles & {ADMIN_ROLE, LOGIN_ROLE},
            )
