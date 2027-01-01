"""Storyteller (https://storyteller-platform.gitlab.io/storyteller/).

Targets the REST API of Storyteller 3.0 (web app 3.0.1; gitlab.com/storyteller-platform/
storyteller at fa6e3026, 2027-01-01): the `/api/v2/...` routes. The `/api/books...` v1 routes are
deprecated upstream and not used.

- **Auth:** `Authorization: Bearer <token>`, where the token is an API token (`st_...`, made under
  the user's settings) or a session token from `POST /api/v2/token` (a form with
  `usernameOrEmail` and `password`; done on first use when a username and password are given).
  A "reading" scoped API token can list and download but not read `/api/v2/user` (403); then the
  user is reported as unknown.
- **Books:** `GET /api/v2/books?limit&offset&orderBy=createdAt&orderDirection=asc` (offset
  pagination; without an order the server's order is undefined, so one is always given). Each
  book carries its authors, narrators, other creators, series, tags, collections, identifiers,
  the caller's reading status and Readium position, and its three formats: `ebook`, `audiobook`
  and `readaloud` (the EPUB 3 with Media Overlays Storyteller aligned to the audio).
- **Files:** `GET /api/v2/books/{uuid}/files?format=ebook|audiobook|readaloud`. An audiobook of
  several tracks comes as one zip. Covers: `GET /api/v2/images/{sha256}`.
- **Read-along:** a readaloud whose status is `ALIGNED` becomes an `AssetKind.READ_ALONG` asset:
  ingest turns its Media Overlays into the work's sync map (ARCHITECTURE.md §2.9). Unaligned or
  failed ones are left out.
- **Progress:** each book's `position` (a Readium locator and a millisecond timestamp) for the
  token's user only; Storyteller has no bookmarks. Reading status "Read" marks it finished.
- **Collections:** `GET /api/v2/collections`, members by `GET /api/v2/books?collection=<uuid>`.
  Shelves are saved filters, not lists, and are not imported.
- **Users:** `GET /api/v2/users` with the `userList` permission. No password hashes are exposed.

Storyteller has one library; it is reported as a single `Library`. Creators, series and
collections list endpoints are not paginated upstream (they return everything at once), so they
are read under the response size cap.
"""

import json
import re
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import datetime
from typing import Any

from ..catalogs.http import CatalogHttp
from .base import HttpImportSource, after
from .http import Download, Secret, SourceHttp, Writer
from .models import (
    Asset,
    AssetKind,
    Author,
    Book,
    Capability,
    Collection,
    CollectionKind,
    Contributor,
    Forbidden,
    Identifier,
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
from .paging import DEFAULT_MAX_PAGES, Page, paginate
from .values import as_dict, as_list, epoch_ms, fraction, integer, iso_datetime, number, text

LIBRARY_ID = "storyteller"
ALIGNED = "ALIGNED"
READ_STATUS = "Read"
EPUB = "application/epub+zip"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UUID = re.compile(r"^[0-9A-Fa-f-]{1,64}$")
_MEDIA_TIME = re.compile(r"^t=([0-9]+(?:\.[0-9]+)?)")
AUDIO_TYPES = {
    ".m4b": "audio/mp4",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".zip": "application/zip",
}
# MARC relator codes Storyteller stores as creator roles.
ROLES = {
    "aut": "author",
    "nrt": "narrator",
    "trl": "translator",
    "edt": "editor",
    "ill": "illustrator",
    "aui": "author",
    "aft": "author",
    "ctb": "contributor",
}


def _basename(path: Any) -> str | None:
    raw = text(path, limit=4096)
    if raw is None:
        return None
    return re.split(r"[\\/]", raw.rstrip("/\\"))[-1] or None


def _parse_time(value: Any) -> datetime | None:
    # Storyteller's SQLite timestamps look like "2025-03-01 10:00:00" (UTC).
    return iso_datetime(value)


def _latest(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _id(value: Any) -> str | None:
    raw = text(value, limit=64)
    return raw if raw is not None and _UUID.match(raw) else None


class StorytellerSource(HttpImportSource):
    slug = "storyteller"
    name = "Storyteller"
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
            Capability.READ_ALONG,
        }
    )

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        *,
        token: Secret | None = None,
        username: str | None = None,
        password: Secret | None = None,
        page_size: int = 100,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        """Pass an API token, or a username (or email) and password to sign in with."""
        if token is not None and not isinstance(token, Secret):
            raise TypeError("pass the token as a Secret")
        if password is not None and not isinstance(password, Secret):
            raise TypeError("pass the password as a Secret")
        if token is None and not (username and password is not None):
            raise ValueError("give a token, or a username and password")
        super().__init__(SourceHttp(http, base_url))
        if token is not None:
            self.http.set_header("Authorization", Secret(f"Bearer {token.reveal()}"))
        self._username = username
        self._password = password if token is None else None
        self._signed_in = token is not None
        self.page_size = max(1, min(page_size, 500))
        self.max_pages = max_pages
        self._me: dict[str, Any] | None = None

    async def _sign_in(self) -> None:
        """Exchange the username and password for a session token (`POST /api/v2/token`)."""
        if self._signed_in:
            return
        assert self._username is not None and self._password is not None
        body = as_dict(
            await self.http.get_json(
                "/api/v2/token",
                method="POST",
                form={"usernameOrEmail": self._username, "password": self._password},
            )
        )
        access = body.get("access_token")
        if not isinstance(access, str) or not access.strip():
            raise MalformedResponse(f"{self.http.host} sent no access token")
        try:
            self.http.set_header("Authorization", Secret(f"Bearer {access.strip()}"))
        except ValueError:
            raise MalformedResponse(f"{self.http.host} sent an unusable access token") from None
        self._signed_in = True

    async def _get(self, path: str, params: Mapping[str, str | int] | None = None) -> Any:
        await self._sign_in()
        return await self.http.get_json(path, params=params)

    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        await self._sign_in()
        return await super().download(asset, write, max_bytes=max_bytes)

    async def _whoami(self) -> dict[str, Any]:
        """The token's user, or {} when the token may not read it (reading scope)."""
        if self._me is None:
            try:
                self._me = as_dict(await self._get("/api/v2/user"))
            except Forbidden:
                self._me = {}
        return self._me

    async def check(self) -> SourceInfo:
        details = as_dict(await self._get("/api/v2/server/details"))
        me = await self._whoami()
        permissions = as_dict(me.get("permissions"))
        capabilities = set(self.capabilities)
        if not permissions.get("userList"):
            capabilities.discard(Capability.USERS)
        return SourceInfo(
            name=text(details.get("name")) or self.name,
            version=text(details.get("version"), limit=64),
            user=text(me.get("username")) or text(me.get("email")),
            is_admin=bool(permissions.get("settingsUpdate") and permissions.get("userUpdate")),
            capabilities=frozenset(capabilities),
        )

    async def libraries(self) -> AsyncIterator[Library]:
        yield Library(source_id=LIBRARY_ID, name=self.name, kind=MediaKind.MIXED)

    async def _book_pages(self, extra: Mapping[str, str] | None = None) -> AsyncIterator[Any]:
        async def fetch(number: int, _cursor: str | None) -> Page[Any]:
            params: dict[str, str | int] = {
                "limit": self.page_size,
                "offset": number * self.page_size,
                "orderBy": "createdAt",
                "orderDirection": "asc",
                **(extra or {}),
            }
            body = await self._get("/api/v2/books", params)
            if not isinstance(body, list):
                raise MalformedResponse(f"{self.http.host}: the book list is not a list")
            items = [as_dict(item) for item in body]
            return Page(
                items=items,
                keys=[str(item.get("uuid")) for item in items],
                has_more=len(items) >= self.page_size,
            )

        async for raw in paginate(fetch, max_pages=self.max_pages, what="books"):
            yield raw

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        if library_id not in (None, LIBRARY_ID):
            return
        async for raw in self._book_pages():
            book = self._book(raw)
            if book is not None and after(book.updated_at, since):
                yield book

    def _book(self, raw: Mapping[str, Any]) -> Book | None:
        uuid = _id(raw.get("uuid"))
        title = text(raw.get("title"), limit=2000)
        if uuid is None or title is None:
            return None
        ebook = as_dict(raw.get("ebook"))
        audiobook = as_dict(raw.get("audiobook"))
        readaloud = as_dict(raw.get("readaloud"))
        assets = list(self._assets(uuid, title, ebook, audiobook, readaloud))
        has_text = any(a.kind in (AssetKind.EBOOK, AssetKind.READ_ALONG) for a in assets)
        has_audio = any(a.kind is AssetKind.AUDIO for a in assets)
        kind = (
            MediaKind.MIXED
            if has_text and has_audio
            else MediaKind.AUDIOBOOK
            if has_audio
            else MediaKind.EBOOK
        )
        rating = number(raw.get("rating"))
        alignment = as_dict(raw.get("alignmentSummary"))
        extra = [
            ("storyteller.aligned_at", text(raw.get("alignedAt"), limit=64)),
            ("storyteller.aligned_by", text(raw.get("alignedByStorytellerVersion"), limit=64)),
            ("storyteller.alignment_grade", text(alignment.get("grade"), limit=32)),
        ]
        return Book(
            source_id=uuid,
            title=title,
            library_id=LIBRARY_ID,
            kind=kind,
            subtitle=text(raw.get("subtitle"), limit=2000),
            contributors=tuple(self._contributors(raw)),
            series=tuple(self._series_refs(raw.get("series"))),
            description=text(raw.get("description")),
            published=text(raw.get("publicationDate"), limit=32)
            or text(raw.get("releaseDate"), limit=32),
            language=text(raw.get("language"), limit=35),
            tags=tuple(_names(raw.get("tags"))),
            identifiers=tuple(_identifiers(raw.get("identifiers"))),
            rating=rating if rating is not None and 0 <= rating <= 5 else None,
            page_count=integer(raw.get("pageCount")) or integer(ebook.get("pageCount")),
            duration=number(raw.get("duration")) or number(audiobook.get("duration")),
            assets=tuple(assets),
            cover=self._cover(readaloud, ebook, audiobook),
            added_at=_parse_time(raw.get("createdAt")),
            updated_at=_latest(
                _parse_time(raw.get("updatedAt")),
                _parse_time(ebook.get("updatedAt")),
                _parse_time(audiobook.get("updatedAt")),
                _parse_time(readaloud.get("updatedAt")),
            ),
            extra=tuple((k, v) for k, v in extra if v is not None),
        )

    def _file_url(self, uuid: str, fmt: str) -> str:
        return self.http.url(f"/api/v2/books/{uuid}/files?format={fmt}")

    def _assets(
        self,
        uuid: str,
        title: str,
        ebook: Mapping[str, Any],
        audiobook: Mapping[str, Any],
        readaloud: Mapping[str, Any],
    ) -> Iterable[Asset]:
        if readaloud and readaloud.get("status") == ALIGNED and _present(readaloud):
            yield Asset(
                kind=AssetKind.READ_ALONG,
                name=_basename(readaloud.get("filepath")) or f"{title}.epub",
                media_type=EPUB,
                size=integer(readaloud.get("fileSize")),
                url=self._file_url(uuid, "readaloud"),
                source_id=_id(readaloud.get("uuid")),
                duration=number(readaloud.get("duration")),
            )
        if ebook and _present(ebook):
            yield Asset(
                kind=AssetKind.EBOOK,
                name=_basename(ebook.get("filepath")) or f"{title}.epub",
                media_type=EPUB,
                size=integer(ebook.get("fileSize")),
                url=self._file_url(uuid, "ebook"),
                source_id=_id(ebook.get("uuid")),
            )
        if audiobook and _present(audiobook):
            name = _basename(audiobook.get("filepath")) or title
            suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
            # A folder of tracks is served as one zip.
            media_type = AUDIO_TYPES.get(suffix, "application/zip")
            yield Asset(
                kind=AssetKind.AUDIO,
                name=name if suffix in AUDIO_TYPES else f"{name}.zip",
                media_type=media_type,
                size=integer(audiobook.get("fileSize")),
                url=self._file_url(uuid, "audiobook"),
                source_id=_id(audiobook.get("uuid")),
                index=0,
                duration=number(audiobook.get("duration")),
            )

    def _cover(self, *formats: Mapping[str, Any]) -> Asset | None:
        for fmt in formats:
            cover = as_dict(fmt.get("cover"))
            sha = text(cover.get("sha256"), limit=64)
            if sha and _SHA256.match(sha):
                return Asset(
                    kind=AssetKind.COVER,
                    name=f"cover-{sha[:12]}",
                    url=self.http.url(f"/api/v2/images/{sha}"),
                    sha256=sha,
                )
        return None

    @staticmethod
    def _contributors(raw: Mapping[str, Any]) -> Iterable[Contributor]:
        for key, fixed_role in (
            ("authors", "author"),
            ("narrators", "narrator"),
            ("creators", None),
        ):
            for item in as_list(raw.get(key)):
                item = as_dict(item)
                name = text(item.get("name"), limit=1000)
                if name is None:
                    continue
                code = text(item.get("role"), limit=16)
                role = fixed_role or ROLES.get(
                    (code or "").lower(), (code or "contributor").lower()
                )
                yield Contributor(
                    name=name,
                    role=role,
                    sort_name=text(item.get("fileAs"), limit=1000),
                    source_id=_id(item.get("uuid")),
                )

    @staticmethod
    def _series_refs(value: Any) -> Iterable[SeriesRef]:
        for item in as_list(value):
            item = as_dict(item)
            name = text(item.get("name"), limit=1000)
            if name is None:
                continue
            position = number(item.get("position"))
            index = None
            if position is not None:
                index = str(int(position)) if position.is_integer() else str(position)
            yield SeriesRef(name=name, index=index, source_id=_id(item.get("uuid")))

    async def authors(self, library_id: str | None = None) -> AsyncIterator[Author]:
        if library_id not in (None, LIBRARY_ID):
            return
        for item in as_list(await self._get("/api/v2/creators", {"role": "aut"})):
            item = as_dict(item)
            uuid = _id(item.get("uuid"))
            name = text(item.get("name"), limit=1000)
            if uuid and name:
                yield Author(source_id=uuid, name=name, sort_name=text(item.get("fileAs")))

    async def series(self, library_id: str | None = None) -> AsyncIterator[Series]:
        if library_id not in (None, LIBRARY_ID):
            return
        for item in as_list(await self._get("/api/v2/series")):
            item = as_dict(item)
            uuid = _id(item.get("uuid"))
            name = text(item.get("name"), limit=1000)
            if uuid and name:
                yield Series(
                    source_id=uuid,
                    name=name,
                    library_id=LIBRARY_ID,
                    description=text(item.get("description")),
                )

    async def progress(self) -> AsyncIterator[Progress]:
        me = await self._whoami()
        user_id = _id(me.get("id")) or "me"
        async for raw in self._book_pages():
            book_id = _id(raw.get("uuid"))
            position = as_dict(raw.get("position"))
            locator = as_dict(position.get("locator"))
            status = as_dict(raw.get("status"))
            finished = status.get("name") == READ_STATUS
            if book_id is None or (not locator and not finished):
                continue
            locations = as_dict(locator.get("locations"))
            try:
                locator_json = json.dumps(locator, separators=(",", ":")) if locator else None
            except (TypeError, ValueError):
                locator_json = None
            yield Progress(
                user_id=user_id,
                book_id=book_id,
                position=Position(
                    seconds=_media_time(locations.get("fragments")),
                    locator=locator_json,
                ),
                fraction=1.0 if finished else fraction(locations.get("totalProgression")),
                finished=finished,
                updated_at=epoch_ms(position.get("timestamp"))
                or _parse_time(position.get("updatedAt")),
            )

    async def collections(self) -> AsyncIterator[Collection]:
        for item in as_list(await self._get("/api/v2/collections")):
            item = as_dict(item)
            uuid = _id(item.get("uuid"))
            name = text(item.get("name"), limit=1000)
            if uuid is None or name is None:
                continue
            members = [_id(as_dict(u).get("id")) for u in as_list(item.get("users"))]
            owners = [m for m in members if m]
            book_ids = [
                book_id
                async for raw in self._book_pages({"collection": uuid})
                if (book_id := _id(raw.get("uuid"))) is not None
            ]
            yield Collection(
                source_id=uuid,
                name=name,
                kind=CollectionKind.COLLECTION,
                owner_id=None if item.get("public") or len(owners) != 1 else owners[0],
                library_id=LIBRARY_ID,
                description=text(item.get("description")),
                book_ids=tuple(book_ids),
            )

    async def users(self) -> AsyncIterator[User]:
        try:
            body = await self._get("/api/v2/users")
        except Forbidden:
            return  # the token lacks the userList permission
        for item in as_list(body):
            item = as_dict(item)
            uuid = _id(item.get("id"))
            username = text(item.get("username"), limit=256) or text(item.get("email"), limit=256)
            if uuid is None or username is None:
                continue
            permissions = as_dict(item.get("permissions"))
            yield User(
                source_id=uuid,
                username=username,
                email=text(item.get("email"), limit=256),
                display_name=text(item.get("name"), limit=256),
                is_admin=bool(permissions.get("settingsUpdate") and permissions.get("userUpdate")),
            )


def _present(fmt: Mapping[str, Any]) -> bool:
    return bool(text(fmt.get("filepath"), limit=4096)) and not fmt.get("missing")


def _names(value: Any) -> Iterable[str]:
    for item in as_list(value):
        name = text(as_dict(item).get("name"), limit=256)
        if name:
            yield name


def _identifiers(value: Any) -> Iterable[Identifier]:
    for item in as_list(value):
        item = as_dict(item)
        kind = text(item.get("kind"), limit=32)
        val = text(item.get("value"), limit=256)
        if kind and val:
            yield Identifier(scheme=kind.lower(), value=val)


def _media_time(fragments: Any) -> float | None:
    """Seconds from a locator fragment such as `t=123.4` (Media Fragments)."""
    for fragment in as_list(fragments):
        match = _MEDIA_TIME.match(fragment) if isinstance(fragment, str) else None
        if match:
            return float(match.group(1))
    return None
