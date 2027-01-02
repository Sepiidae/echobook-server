"""Jellyfin: the ebooks and audiobooks in its "books" libraries, with each user's progress.

Targets Jellyfin 10.8 and newer (jellyfin/jellyfin master, `Jellyfin.Api/Controllers/{User,
UserViews,UserLibrary,Items,Library,Image,Audio}Controller.cs`). Only routes that exist in 10.8
and in current Jellyfin are used; 10.9 moved `Users/{userId}/Views` and `Users/{userId}/Items`
but kept the old routes for compatibility. The EchoBook apps' own Jellyfin client
(echobook-clients, `crates/echobook-core/src/jellyfin/`) talks to the same routes.

- **Auth:** every request carries `Authorization: MediaBrowser Client="EchoBook", Device=...,
  DeviceId=..., Version=..., Token=...`. The token is a user's access token. A username and
  password are exchanged for one once, when the connection is saved (`sign_in`, `POST
  /Users/AuthenticateByName`); only the token is kept. Jellyfin's server-wide API keys have no
  user behind them (`/Users/Me` fails), so they can't be used: progress belongs to a user.
- **Server and user:** `GET /System/Info/Public`, `GET /Users/Me`.
- **Libraries:** `GET /Users/{userId}/Views`; only those whose `CollectionType` is `books`
  (Jellyfin keeps ebooks and audiobooks there).
- **Books:** `GET /Users/{userId}/Items?ParentId&Recursive=true&IncludeItemTypes=Book,AudioBook`
  with `StartIndex`/`Limit` paging, oldest first. A `Book` is an ebook (or a comic, from its
  file extension) fetched with `GET /Items/{id}/Download` (needs the user's "Allow media
  downloading" permission). An `AudioBook` is one audio file, fetched as the original bytes with
  `GET /Audio/{id}/stream?static=true`. Jellyfin lists every file of a multi-file audiobook as
  its own `AudioBook`, so files in the same folder with the same album tag are joined into one
  book, in disc and track order; a file without an album tag is a book on its own.
- **Metadata:** name, sort name, overview, people (authors; narrators from `Narrator`/`Reader`,
  or the composer tag of audio, the usual audiobook convention), series, studios (publisher),
  year or premiere date, genres, tags, community rating (out of 10), provider ids (ISBN, ASIN,
  Google Books, Goodreads, Open Library), chapters, run time. Covers: `GET
  /Items/{id}/Images/Primary`.
- **Progress:** each item's `UserData` (`PlaybackPositionTicks`, a tick being 100 ns; `Played`;
  `PlayedPercentage`; `LastPlayedDate`), from a listing of every book for each user (Jellyfin
  can't filter by "has a percentage", which is all an ebook keeps). For a joined audiobook the
  position is the time into the whole book: the earlier files' run times plus the position in
  the file last played; it is finished when every file is played. Jellyfin keeps no position
  inside an ebook, only its played state and percentage. An administrator's token reads every
  user's (`GET /Users`, then each user's listings), for the connection's user mapping; anyone
  else's reads their own.
- Jellyfin has no bookmarks or collections of books worth importing; series are only names.
"""

import hashlib
import re
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from .. import __version__
from ..catalogs.http import CatalogHttp
from .base import HttpImportSource, after
from .http import Secret, SourceHttp, normalise_base_url
from .models import (
    Asset,
    AssetKind,
    AuthenticationFailed,
    Book,
    Capability,
    Chapter,
    Contributor,
    Identifier,
    Library,
    MalformedResponse,
    MediaKind,
    Position,
    Progress,
    SeriesRef,
    SourceInfo,
    SourceUnavailable,
    User,
)
from .paging import DEFAULT_MAX_PAGES, Page, paginate
from .values import as_dict, as_list, integer, iso_datetime, number, text

TICKS_PER_SECOND = 10_000_000
BOOK_TYPES = "Book,AudioBook"
FIELDS = (
    "Path,People,Overview,Chapters,MediaSources,ProviderIds,Genres,Tags,Studios,SortName,"
    "DateCreated,DateLastSaved,ParentId"
)
PROGRESS_FIELDS = "ParentId"
DEVICE = "EchoBook server"
GROUP_PREFIX = "album-"

EBOOK_TYPES = {
    "epub": ("application/epub+zip", AssetKind.EBOOK),
    "pdf": ("application/pdf", AssetKind.EBOOK),
    "mobi": ("application/x-mobipocket-ebook", AssetKind.EBOOK),
    "azw3": ("application/vnd.amazon.ebook", AssetKind.EBOOK),
    "fb2": ("application/x-fictionbook+xml", AssetKind.EBOOK),
    "cbz": ("application/vnd.comicbook+zip", AssetKind.COMIC),
    "cbr": ("application/vnd.comicbook-rar", AssetKind.COMIC),
    "cb7": ("application/x-cb7", AssetKind.COMIC),
}
AUDIO_TYPES = {
    "m4b": "audio/mp4",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "aac": "audio/aac",
    "wma": "audio/x-ms-wma",
}
PEOPLE_ROLES = {
    "author": "author",
    "writer": "author",
    "narrator": "narrator",
    "reader": "narrator",
    "illustrator": "illustrator",
    "editor": "editor",
    "translator": "translator",
    "penciller": "penciller",
    "coverartist": "illustrator",
}
PROVIDERS = {
    "isbn": "isbn",
    "asin": "asin",
    "audible": "asin",
    "googlebooks": "google",
    "goodreads": "goodreads",
    "openlibrary": "openlibrary",
}
_ID = re.compile(r"^[0-9A-Fa-f-]{32,36}$")


def _id(value: Any) -> str | None:
    """A Jellyfin id (a GUID, with or without dashes); anything else is refused before it can
    reach a URL."""
    raw = text(value, limit=64)
    return raw if raw is not None and _ID.match(raw) else None


def _seg(value: str) -> str:
    return quote(value, safe="")


def _header_value(value: str) -> str:
    """Keep a value inside its quotes in the `MediaBrowser` header: anything but plain printable
    ASCII, and the quote, comma and percent sign, is percent-encoded (Jellyfin decodes it)."""
    out = []
    for ch in value:
        if ch.isascii() and ch.isprintable() and ch not in '",%':
            out.append(ch)
        else:
            out.extend(f"%{b:02X}" for b in ch.encode())
    return "".join(out)


def device_id(base_url: str, username: str | None) -> str:
    """Stable for one server and user, so Jellyfin replaces EchoBook's earlier session on a new
    sign-in instead of listing another device."""
    digest = hashlib.sha256(f"{normalise_base_url(base_url)}\n{username or ''}".encode())
    return f"echobook-server-{digest.hexdigest()[:16]}"


def authorization(device: str, token: str | None = None) -> str:
    value = (
        f'MediaBrowser Client="EchoBook", Device="{_header_value(DEVICE)}", '
        f'DeviceId="{_header_value(device)}", Version="{_header_value(__version__)}"'
    )
    if token is not None:
        value += f', Token="{_header_value(token)}"'
    return value


async def sign_in(http: CatalogHttp, base_url: str, username: str, password: Secret) -> Secret:
    """Exchange a username and password for the user's access token."""
    source = SourceHttp(
        http,
        base_url,
        headers={"Authorization": Secret(authorization(device_id(base_url, username)))},
    )
    body = as_dict(
        await source.get_json(
            "/Users/AuthenticateByName",
            method="POST",
            json_body={"Username": username, "Pw": password.reveal()},
        )
    )
    token = body.get("AccessToken")
    if not isinstance(token, str) or not token.strip():
        raise MalformedResponse(f"{source.host} sent no access token")
    try:
        return Secret(token.strip())
    except ValueError:
        raise MalformedResponse(f"{source.host} sent an unusable access token") from None


def _ticks(value: Any) -> float | None:
    ticks = number(value)
    return ticks / TICKS_PER_SECOND if ticks is not None and ticks >= 0 else None


def _extension(item: Mapping[str, Any]) -> str:
    path = text(item.get("Path"), limit=4096) or ""
    name = re.split(r"[\\/]", path)[-1]
    if "." in name:
        return name.rsplit(".", 1)[-1].lower()
    container = (text(item.get("Container")) or "").split(",")[0].strip().lower()
    return container


def _file_name(item: Mapping[str, Any], extension: str) -> str:
    path = text(item.get("Path"), limit=4096)
    name = re.split(r"[\\/]", path)[-1] if path else ""
    if name:
        return name[:255]
    title = text(item.get("Name"), limit=200) or str(item.get("Id"))
    return f"{title}.{extension}" if extension else title


def _size(item: Mapping[str, Any]) -> int | None:
    for source in as_list(item.get("MediaSources")):
        if (size := integer(as_dict(source).get("Size"))) is not None:
            return size
    return None


def _changed(item: Mapping[str, Any]) -> datetime | None:
    found = [
        d
        for d in (iso_datetime(item.get("DateLastSaved")), iso_datetime(item.get("DateCreated")))
        if d is not None
    ]
    return max(found) if found else None


def _track_order(item: Mapping[str, Any]) -> tuple[int, int, str]:
    disc = integer(item.get("ParentIndexNumber"))
    track = integer(item.get("IndexNumber"))
    return (
        disc if disc is not None else 0,
        track if track is not None else 1 << 30,
        (text(item.get("SortName")) or text(item.get("Name")) or "").casefold(),
    )


def _group_key(item: Mapping[str, Any]) -> str | None:
    """The book an audiobook file belongs to: its folder and album tag. None: a book alone."""
    if text(item.get("Type")) != "AudioBook":
        return None
    parent, album = _id(item.get("ParentId")), text(item.get("Album"), limit=1000)
    if parent is None or album is None:
        return None
    digest = hashlib.sha256(album.casefold().encode()).hexdigest()[:16]
    return f"{GROUP_PREFIX}{parent.lower()}-{digest}"


class JellyfinSource(HttpImportSource):
    slug = "jellyfin"
    name = "Jellyfin"
    capabilities = frozenset(
        {
            Capability.LIBRARIES,
            Capability.BOOKS,
            Capability.PROGRESS,
            Capability.USERS,
            Capability.DOWNLOADS,
        }
    )

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        *,
        token: Secret,
        username: str | None = None,
        page_size: int = 200,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> None:
        if not isinstance(token, Secret):
            raise TypeError("pass the token as a Secret")
        header = authorization(device_id(base_url, username), token.reveal())
        super().__init__(SourceHttp(http, base_url, headers={"Authorization": Secret(header)}))
        self.page_size = max(1, min(page_size, 1000))
        self.max_pages = max_pages
        self._me: dict[str, Any] | None = None

    async def _current_user(self) -> dict[str, Any]:
        if self._me is None:
            me = as_dict(await self.http.get_json("/Users/Me"))
            if _id(me.get("Id")) is None:
                raise MalformedResponse(f"{self.http.host} sent no user for the token")
            self._me = me
        return self._me

    async def _user_id(self) -> str:
        user_id = _id((await self._current_user()).get("Id"))
        assert user_id is not None
        return user_id

    async def _is_admin(self) -> bool:
        return as_dict((await self._current_user()).get("Policy")).get("IsAdministrator") is True

    async def check(self) -> SourceInfo:
        self._me = None
        me = await self._current_user()
        try:
            info = as_dict(await self.http.get_json("/System/Info/Public"))
        except (SourceUnavailable, MalformedResponse):
            info = {}
        capabilities = set(self.capabilities)
        admin = as_dict(me.get("Policy")).get("IsAdministrator") is True
        if not admin:
            capabilities.discard(Capability.USERS)
        return SourceInfo(
            name=text(info.get("ServerName")) or self.name,
            version=text(info.get("Version"), limit=64),
            user=text(me.get("Name")),
            is_admin=admin,
            capabilities=frozenset(capabilities),
        )

    async def libraries(self) -> AsyncIterator[Library]:
        user = await self._user_id()
        data = as_dict(await self.http.get_json(f"/Users/{_seg(user)}/Views"))
        for raw in as_list(data.get("Items")):
            raw = as_dict(raw)
            source_id, name = _id(raw.get("Id")), text(raw.get("Name"))
            if source_id is None or name is None:
                continue
            if (text(raw.get("CollectionType")) or "").lower() != "books":
                continue
            yield Library(source_id=source_id, name=name, kind=MediaKind.MIXED)

    async def _library_ids(self, library_id: str | None) -> list[str]:
        if library_id is not None:
            return [library_id]
        return [lib.source_id async for lib in self.libraries()]

    def _items(
        self, user: str, params: Mapping[str, str | int], what: str
    ) -> AsyncIterator[dict[str, Any]]:
        async def fetch(number: int, _cursor: str | None) -> Page[dict[str, Any]]:
            data = as_dict(
                await self.http.get_json(
                    f"/Users/{_seg(user)}/Items",
                    params={
                        "Recursive": "true",
                        "IncludeItemTypes": BOOK_TYPES,
                        "SortBy": "DateCreated,SortName",
                        "SortOrder": "Ascending",
                        "StartIndex": number * self.page_size,
                        "Limit": self.page_size,
                        **params,
                    },
                )
            )
            items = [as_dict(i) for i in as_list(data.get("Items")) if isinstance(i, dict)]
            total = integer(data.get("TotalRecordCount"))
            return Page(
                items=items,
                keys=[str(i.get("Id")) for i in items],
                total=total,
                has_more=len(items) >= self.page_size
                and (total is None or (number + 1) * self.page_size < total),
            )

        return paginate(fetch, what=what, max_pages=self.max_pages)

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        user = await self._user_id()
        for lib in await self._library_ids(library_id):
            groups: dict[str, list[dict[str, Any]]] = {}
            async for raw in self._items(user, {"ParentId": lib, "Fields": FIELDS}, "books"):
                if _id(raw.get("Id")) is None:
                    continue
                key = _group_key(raw)
                if key is not None:
                    groups.setdefault(key, []).append(raw)
                    continue
                if not after(_changed(raw), since):
                    continue
                book = self._book(raw, [raw], lib, source_id=str(raw["Id"]))
                if book is not None:
                    yield book
            # The files of one audiobook come back scattered through the listing, so they are
            # joined once the library has been read.
            for key, files in groups.items():
                if not any(after(_changed(f), since) for f in files):
                    continue
                files.sort(key=_track_order)
                book = self._book(files[0], files, lib, source_id=key)
                if book is not None:
                    yield book

    def _book(
        self,
        first: dict[str, Any],
        files: list[dict[str, Any]],
        library_id: str,
        *,
        source_id: str,
    ) -> Book | None:
        grouped = source_id.startswith(GROUP_PREFIX)  # named by its album tag
        joined = len(files) > 1
        title = (text(first.get("Album")) if grouped else None) or text(first.get("Name"))
        if title is None:
            return None
        is_audio = text(first.get("Type")) == "AudioBook"

        assets: list[Asset] = []
        for position, item in enumerate(files):
            item_id = str(item["Id"])
            ext = _extension(item)
            if is_audio:
                assets.append(
                    Asset(
                        kind=AssetKind.AUDIO,
                        name=_file_name(item, ext),
                        media_type=AUDIO_TYPES.get(ext),
                        size=_size(item),
                        url=self.http.url(f"/Audio/{_seg(item_id)}/stream?static=true"),
                        source_id=item_id,
                        index=position,
                        duration=_ticks(item.get("RunTimeTicks")),
                    )
                )
            else:
                media_type, asset_kind = EBOOK_TYPES.get(ext, (None, AssetKind.EBOOK))
                assets.append(
                    Asset(
                        kind=asset_kind,
                        name=_file_name(item, ext),
                        media_type=media_type,
                        size=_size(item),
                        url=self.http.url(f"/Items/{_seg(item_id)}/Download"),
                        source_id=item_id,
                    )
                )

        contributors = _people(files, audio=is_audio)
        series: tuple[SeriesRef, ...] = ()
        if name := text(first.get("SeriesName")):
            index = integer(first.get("IndexNumber")) if not is_audio else None
            series = (
                SeriesRef(
                    name=name,
                    index=str(index) if index is not None else None,
                    source_id=_id(first.get("SeriesId")),
                ),
            )

        identifiers: list[Identifier] = []
        for key, value in as_dict(first.get("ProviderIds")).items():
            scheme = PROVIDERS.get(str(key).casefold())
            if scheme and (value := text(value, limit=200)):
                identifiers.append(Identifier(scheme, value))

        chapters: list[Chapter] = []
        offset = 0.0
        for n, item in enumerate(files):
            marks = [as_dict(c) for c in as_list(item.get("Chapters"))]
            if joined:  # one chapter a file
                chapters.append(
                    Chapter(title=text(item.get("Name")) or f"Part {n + 1}", start=offset)
                )
            else:
                for i, mark in enumerate(marks):
                    start = _ticks(mark.get("StartPositionTicks"))
                    if start is not None:
                        chapters.append(
                            Chapter(title=text(mark.get("Name")) or f"Chapter {i + 1}", start=start)
                        )
            offset += _ticks(item.get("RunTimeTicks")) or 0.0
        duration = None
        if is_audio:
            runs = [_ticks(item.get("RunTimeTicks")) for item in files]
            duration = sum(r for r in runs if r) or None

        cover = None
        for item in files:
            if as_dict(item.get("ImageTags")).get("Primary"):
                cover = Asset(
                    kind=AssetKind.COVER,
                    name="cover.jpg",
                    url=self.http.url(f"/Items/{_seg(str(item['Id']))}/Images/Primary"),
                )
                break

        rating = number(first.get("CommunityRating"))
        studios = [text(as_dict(s).get("Name")) for s in as_list(first.get("Studios"))]
        premiere = text(first.get("PremiereDate"), limit=64)
        year = integer(first.get("ProductionYear"))
        changed = [c for c in (_changed(f) for f in files) if c is not None]
        kind = (
            MediaKind.AUDIOBOOK
            if is_audio
            else MediaKind.COMIC
            if assets and assets[0].kind == AssetKind.COMIC
            else MediaKind.EBOOK
        )
        return Book(
            source_id=source_id,
            title=title,
            library_id=library_id,
            kind=kind,
            sort_title=None if grouped else text(first.get("SortName")),
            contributors=contributors,
            series=series,
            description=text(first.get("Overview")),
            publisher=next((s for s in studios if s), None),
            published=premiere[:10] if premiere else str(year) if year else None,
            tags=tuple(t for t in (text(x) for x in as_list(first.get("Tags"))) if t),
            genres=tuple(g for g in (text(x) for x in as_list(first.get("Genres"))) if g),
            identifiers=tuple(identifiers),
            rating=rating / 2 if rating is not None and 0 <= rating <= 10 else None,
            duration=duration,
            chapters=tuple(chapters),
            assets=tuple(assets),
            cover=cover,
            added_at=min(
                (d for d in (iso_datetime(f.get("DateCreated")) for f in files) if d),
                default=None,
            ),
            updated_at=max(changed) if changed else None,
        )

    # -- progress ------------------------------------------------------------------------------

    async def _users_for_progress(self) -> list[str]:
        me = await self._user_id()
        if not await self._is_admin():
            return [me]
        try:
            data = await self.http.get_json("/Users")
        except AuthenticationFailed:
            return [me]
        ids = [i for i in (_id(as_dict(u).get("Id")) for u in as_list(data)) if i]
        return ids or [me]

    async def progress(self) -> AsyncIterator[Progress]:
        """Each user's place in every book they have started or finished. Every book is listed
        for each user: Jellyfin can't filter by "has a percentage", which is all an ebook keeps.
        """
        libraries = await self._library_ids(None)
        for user in await self._users_for_progress():
            groups: dict[str, list[dict[str, Any]]] = {}
            for lib in libraries:
                async for raw in self._items(
                    user, {"ParentId": lib, "Fields": PROGRESS_FIELDS}, "progress"
                ):
                    item_id = _id(raw.get("Id"))
                    if item_id is None:
                        continue
                    if key := _group_key(raw):
                        groups.setdefault(key, []).append(raw)
                    elif (record := _single_progress(user, item_id, raw)) is not None:
                        yield record
            for key, files in groups.items():
                if (record := _group_progress(user, key, files)) is not None:
                    yield record

    async def users(self) -> AsyncIterator[User]:
        if not await self._is_admin():
            return
        try:
            data = await self.http.get_json("/Users")
        except AuthenticationFailed:
            return
        for raw in as_list(data):
            raw = as_dict(raw)
            source_id, name = _id(raw.get("Id")), text(raw.get("Name"))
            if source_id is None or name is None:
                continue
            policy = as_dict(raw.get("Policy"))
            yield User(
                source_id=source_id,
                username=name,
                is_admin=policy.get("IsAdministrator") is True,
                disabled=policy.get("IsDisabled") is True,
            )


def _people(files: Iterable[dict[str, Any]], *, audio: bool) -> tuple[Contributor, ...]:
    out: list[Contributor] = []
    seen: set[tuple[str, str]] = set()

    def add(name: str | None, role: str, source_id: str | None = None) -> None:
        if name and (name.casefold(), role) not in seen:
            seen.add((name.casefold(), role))
            out.append(Contributor(name, role, source_id=source_id))

    for item in files:
        for person in as_list(item.get("People")):
            person = as_dict(person)
            kind = (text(person.get("Type")) or text(person.get("Role")) or "").casefold()
            role = PEOPLE_ROLES.get(kind) or ("narrator" if audio and kind == "composer" else None)
            if role:
                add(text(person.get("Name")), role, _id(person.get("Id")))
        if audio:
            for artist in as_list(item.get("AlbumArtists")):
                add(text(as_dict(artist).get("Name")), "author", _id(as_dict(artist).get("Id")))
    if audio and not any(c.role == "author" for c in out):
        for item in files:
            for artist in as_list(item.get("Artists")):
                add(text(artist), "author")
    return tuple(out)


def _single_progress(user: str, item_id: str, raw: dict[str, Any]) -> Progress | None:
    data = as_dict(raw.get("UserData"))
    played = data.get("Played") is True
    audio = text(raw.get("Type")) == "AudioBook"
    seconds = _ticks(data.get("PlaybackPositionTicks")) if audio else None
    percent = number(data.get("PlayedPercentage"))
    fraction = 1.0 if played else (percent / 100 if percent is not None else None)
    if fraction is None and seconds and (total := _ticks(raw.get("RunTimeTicks"))):
        fraction = min(seconds / total, 1.0)
    if fraction is not None:
        fraction = max(0.0, min(fraction, 1.0))
    if not played and not seconds and not fraction:
        return None
    return Progress(
        user_id=user,
        book_id=item_id,
        position=Position(seconds=seconds or None, asset_id=item_id),
        fraction=fraction,
        finished=played,
        updated_at=iso_datetime(data.get("LastPlayedDate")),
    )


def _played(item: Mapping[str, Any]) -> bool:
    return as_dict(item.get("UserData")).get("Played") is True


def _last_played(item: Mapping[str, Any]) -> datetime | None:
    return iso_datetime(as_dict(item.get("UserData")).get("LastPlayedDate"))


def _group_progress(user: str, key: str, files: list[dict[str, Any]]) -> Progress | None:
    """A joined audiobook: the time into the whole book at the file last played (the earlier
    files' run times plus the position in it); finished when every file is played."""
    files = sorted(files, key=_track_order)
    started = [
        f
        for f in files
        if _played(f) or _ticks(as_dict(f.get("UserData")).get("PlaybackPositionTicks"))
    ]
    if not started:
        return None
    runs = [_ticks(f.get("RunTimeTicks")) for f in files]
    total = sum(r for r in runs if r) if all(runs) else None
    finished = all(_played(f) for f in files)
    current = max(
        started,
        key=lambda f: (_last_played(f) or datetime.min.replace(tzinfo=UTC), _track_order(f)),
    )
    at = files.index(current)
    within = _ticks(as_dict(current.get("UserData")).get("PlaybackPositionTicks")) or 0.0
    if _played(current) and not within:
        within = runs[at] or 0.0
    seconds = sum(r or 0.0 for r in runs[:at]) + within
    updated = [d for d in (_last_played(f) for f in files) if d is not None]
    return Progress(
        user_id=user,
        book_id=key,
        position=Position(seconds=seconds or None, asset_id=str(current["Id"])),
        fraction=1.0 if finished else (min(seconds / total, 1.0) if total else None),
        finished=finished,
        updated_at=max(updated) if updated else None,
    )
