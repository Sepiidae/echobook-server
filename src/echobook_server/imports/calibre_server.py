"""Reading a Calibre content server (`calibre-server`, or "Connect/share" in the desktop app).

Targets the AJAX JSON API of Calibre 9.x (checked against the 9.22 source: `src/calibre/srv/
ajax.py`, `content.py`, `books.py`, `auth.py`); the endpoints used have been stable since 3.0:

- `/ajax/library-info`: the libraries (`library_map`, id -> name).
- `/ajax/search/{library}?num=&offset=&sort=id`: book ids, page by page. A re-sync asks for
  `last_modified:>=<date>` (two days early, because Calibre compares dates in its local time
  zone) and then keeps only books changed after `since`.
- `/ajax/books/{library}?ids=1,2,3&category_urls=false`: metadata for a batch of ids, including
  custom columns (`user_metadata`) and per-format sizes (`format_metadata`).
- `/get/{FMT}/{book}/{library}` and `/get/cover/{book}/{library}`: the files and the cover.
- `/book-get-annotations/{library}/{book}-{FMT}_...`: the logged-in user's reading positions and
  bookmarks/highlights from Calibre's web viewer. The server only returns them for the user whose
  credentials are used, so progress and bookmarks are that one user's.

Calibre has no collections or users to list over the API, and no audio. OPDS (`/opds`) carries
less than the AJAX API (no custom columns, identifiers or sizes), so it is not used.

Authentication: Calibre sends a Digest challenge (MD5, qop=auth) unless it prefers Basic (the
default over HTTPS). Both are answered from the challenge. Basic is refused over plain HTTP so a
password never crosses the network in the clear. No credential is sent before the server asks.

Book ids are per library, so a `Book.source_id` is `<library id>:<book id>`.
"""

import base64
import hashlib
import json
import re
import secrets
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..catalogs.download import extension_for
from ..catalogs.http import CatalogHttp, declared_length, read_capped
from ..catalogs.opds import html_text
from .base import HttpImportSource, after
from .http import Download, Secret, SourceHttp, Writer
from .models import (
    Asset,
    AssetKind,
    AuthenticationFailed,
    Book,
    Bookmark,
    Capability,
    Contributor,
    Identifier,
    ImportSourceError,
    Library,
    MalformedResponse,
    MediaKind,
    Position,
    Progress,
    ResponseTooLarge,
    SeriesRef,
    SourceInfo,
)
from .paging import Page, paginate
from .values import as_dict, as_list, fraction, integer, iso_datetime, number, text

PAGE_SIZE = 100
ANNOTATION_BATCH = 25
"""Book/format pairs per annotations request (they go in the URL path)."""

EBOOK_FORMATS = {
    "epub": "application/epub+zip",
    "kepub": "application/kepub+zip",
    "azw3": "application/vnd.amazon.ebook",
    "azw": "application/vnd.amazon.ebook",
    "mobi": "application/x-mobipocket-ebook",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "txtz": "application/zip",
    "htmlz": "application/zip",
    "fb2": "application/x-fictionbook+xml",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "rtf": "application/rtf",
    "odt": "application/vnd.oasis.opendocument.text",
    "djvu": "image/vnd.djvu",
    "lit": "application/x-ms-reader",
    "pdb": "application/vnd.palm",
}
COMIC_FORMATS = {
    "cbz": "application/vnd.comicbook+zip",
    "cbr": "application/vnd.comicbook-rar",
    "cb7": "application/x-cb7",
    "cbc": "application/vnd.comicbook+zip",
}
AUDIO_FORMATS = {
    "m4b": "audio/mp4",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg; codecs=opus",
}
VIEWER_FORMATS = frozenset(
    {"epub", "kepub", "azw3", "azw", "mobi", "pdf", "txt", "fb2", "docx", "htmlz", "txtz"}
)
"""Formats Calibre's web viewer opens, and so may hold reading positions for."""

_FORMAT = re.compile(r"^[a-z0-9_]{1,16}$")
_CHALLENGE_PARAM = re.compile(r'([A-Za-z-]+)\s*=\s*("(?:[^"\\]|\\.)*"|[^,\s]*)')
_SAFE_PARAM = re.compile(r'^[^"\\\x00-\x1f\x7f]*$')


class _Challenge:
    """What a `WWW-Authenticate` header asked for."""

    def __init__(self, header: str) -> None:
        scheme, _, rest = header.strip().partition(" ")
        self.scheme = scheme.lower()
        self.params: dict[str, str] = {}
        for key, value in _CHALLENGE_PARAM.findall(rest):
            if value.startswith('"'):
                value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            self.params[key.lower()] = value


class CalibreServerSource(HttpImportSource):
    slug = "calibre-server"
    name = "Calibre content server"
    capabilities = frozenset(
        {
            Capability.LIBRARIES,
            Capability.BOOKS,
            Capability.PROGRESS,
            Capability.BOOKMARKS,
            Capability.DOWNLOADS,
        }
    )

    def __init__(
        self,
        http: CatalogHttp,
        base_url: str,
        username: str | None = None,
        password: Secret | None = None,
    ) -> None:
        super().__init__(SourceHttp(http, base_url))
        if username is not None and (
            not username or ":" in username or not _SAFE_PARAM.match(username)
        ):
            raise ValueError("a Calibre username cannot contain ':', quotes or control characters")
        if (username is None) != (password is None):
            raise ValueError("give both a username and a password, or neither")
        self.username = username
        self._password = password
        self._scheme: str | None = None
        self._realm = ""
        self._nonce = ""
        self._opaque: str | None = None
        self._algorithm = "MD5"
        self._qop: str | None = None
        self._nc = 0

    # -- authentication ---------------------------------------------------------------------

    def _accept(self, header: str) -> bool:
        """Take a challenge; False if it cannot be answered."""
        if self.username is None or self._password is None:
            raise AuthenticationFailed(f"{self.http.host} needs a username and password")
        challenge = _Challenge(header)
        if challenge.scheme == "basic":
            if httpx.URL(self.http.base_url).scheme != "https":
                raise AuthenticationFailed(
                    f"{self.http.host} asked for Basic authentication over plain HTTP; "
                    "refusing to send the password in the clear"
                )
            fresh = self._scheme != "basic"
            self._scheme = "basic"
            return fresh
        if challenge.scheme != "digest":
            return False
        params = challenge.params
        nonce = params.get("nonce", "")
        realm = params.get("realm", "")
        algorithm = params.get("algorithm", "MD5").upper()
        qops = {q.strip().lower() for q in params.get("qop", "").split(",") if q.strip()}
        opaque = params.get("opaque")
        if algorithm not in ("MD5", "MD5-SESS") or (qops and "auth" not in qops):
            return False
        if not nonce or not all(
            _SAFE_PARAM.match(v) for v in (nonce, realm, opaque or "") if v is not None
        ):
            return False
        stale = params.get("stale", "").lower() == "true"
        fresh = self._scheme != "digest" or nonce != self._nonce
        if self._scheme == "digest" and not stale and nonce == self._nonce:
            return False
        self._scheme = "digest"
        self._realm, self._nonce, self._opaque = realm, nonce, opaque
        self._algorithm = algorithm
        self._qop = "auth" if qops else None
        self._nc = 0
        return fresh or stale

    def _authorization(self, method: str, url: httpx.URL) -> dict[str, str]:
        if self._scheme is None or self.username is None or self._password is None:
            return {}
        password = self._password.reveal()
        if self._scheme == "basic":
            pair = f"{self.username}:{password}".encode()
            return {"Authorization": "Basic " + base64.b64encode(pair).decode("ascii")}
        uri = url.raw_path.decode("ascii")

        def h(value: str) -> str:
            return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()

        self._nc += 1
        nc = f"{self._nc:08x}"
        cnonce = secrets.token_hex(8)
        ha1 = h(f"{self.username}:{self._realm}:{password}")
        if self._algorithm == "MD5-SESS":
            ha1 = h(f"{ha1}:{self._nonce}:{cnonce}")
        ha2 = h(f"{method}:{uri}")
        if self._qop:
            response = h(f"{ha1}:{self._nonce}:{nc}:{cnonce}:{self._qop}:{ha2}")
        else:
            response = h(f"{ha1}:{self._nonce}:{ha2}")
        parts = [
            f'username="{self.username}"',
            f'realm="{self._realm}"',
            f'nonce="{self._nonce}"',
            f'uri="{uri}"',
            f"algorithm={self._algorithm}",
            f'response="{response}"',
        ]
        if self._qop:
            parts += [f"qop={self._qop}", f"nc={nc}", f'cnonce="{cnonce}"']
        if self._opaque:
            parts.append(f'opaque="{self._opaque}"')
        return {"Authorization": "Digest " + ", ".join(parts)}

    def _url(self, path: str, params: Mapping[str, str | int] | None = None) -> httpx.URL:
        url = httpx.URL(self.http.url(path))
        if params:
            url = url.copy_merge_params(dict(params))
        return url

    @asynccontextmanager
    async def _open(
        self,
        path: str,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """An open 200 response, answering the server's authentication challenge once."""
        url = self._url(path, params)
        for attempt in range(2):
            async with self.http.stream(
                str(url),
                headers={**(headers or {}), **self._authorization("GET", url)},
                ok_statuses=(200, 401),
            ) as response:
                if response.status_code == 200:
                    yield response
                    return
                challenge = response.headers.get("WWW-Authenticate", "")
            if attempt or not self._accept(challenge):
                break
        raise AuthenticationFailed(f"{self.http.host} refused the credentials (401)")

    async def _json(self, path: str, params: Mapping[str, str | int] | None = None) -> Any:
        async with self._open(path, params, {"Accept": "application/json"}) as response:
            body = await read_capped(response, self.http.max_json_bytes)
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise MalformedResponse(f"{self.http.host} did not answer with JSON") from None

    # -- listings ---------------------------------------------------------------------------

    async def check(self) -> SourceInfo:
        info = as_dict(await self._json("ajax/library-info"))
        if not isinstance(info.get("library_map"), dict):
            raise MalformedResponse(f"{self.http.host} is not a Calibre content server")
        return SourceInfo(
            name=self.name,
            user=self.username if self._scheme else None,
            capabilities=self.capabilities,
        )

    async def libraries(self) -> AsyncIterator[Library]:
        info = as_dict(await self._json("ajax/library-info"))
        library_map = info.get("library_map")
        if not isinstance(library_map, dict):
            raise MalformedResponse(f"{self.http.host} is not a Calibre content server")
        for library_id, name in library_map.items():
            lib = text(library_id, limit=256)
            if lib is None:
                continue
            yield Library(source_id=lib, name=text(name, limit=256) or lib, kind=MediaKind.EBOOK)

    async def _library_ids(self, library_id: str | None) -> list[str]:
        if library_id is not None:
            return [library_id]
        return [library.source_id async for library in self.libraries()]

    def _book_ids(self, library_id: str, since: datetime | None) -> AsyncIterator[int]:
        params: dict[str, str | int] = {"num": PAGE_SIZE, "sort": "id", "sort_order": "asc"}
        if since is not None:
            params["query"] = f"last_modified:>={(since - timedelta(days=2)).date().isoformat()}"

        async def fetch(number: int, _cursor: str | None) -> Page[int]:
            offset = number * PAGE_SIZE
            data = as_dict(
                await self._json(
                    f"ajax/search/{quote(library_id, safe='')}", {**params, "offset": offset}
                )
            )
            if "book_ids" not in data:
                raise MalformedResponse(f"{self.http.host} sent a search result without ids")
            ids = [i for i in (integer(v) for v in as_list(data["book_ids"])) if i is not None]
            total = integer(data.get("total_num"))
            return Page(
                items=ids,
                keys=[str(i) for i in ids],
                total=total,
                has_more=None if total is None else offset + len(ids) < total,
            )

        return paginate(fetch, what="Calibre books")

    async def _metadata(self, library_id: str, ids: list[int]) -> list[Book]:
        data = as_dict(
            await self._json(
                f"ajax/books/{quote(library_id, safe='')}",
                {"ids": ",".join(str(i) for i in ids), "category_urls": "false"},
            )
        )
        books = []
        for book_id in ids:
            entry = data.get(str(book_id))
            if isinstance(entry, dict):
                book = self._book(library_id, book_id, entry)
                if book is not None:
                    books.append(book)
        return books

    async def books(
        self, library_id: str | None = None, *, since: datetime | None = None
    ) -> AsyncIterator[Book]:
        for lib in await self._library_ids(library_id):
            batch: list[int] = []
            async for book_id in self._book_ids(lib, since):
                batch.append(book_id)
                if len(batch) >= PAGE_SIZE:
                    for book in await self._metadata(lib, batch):
                        if after(book.updated_at, since):
                            yield book
                    batch = []
            if batch:
                for book in await self._metadata(lib, batch):
                    if after(book.updated_at, since):
                        yield book

    def _book(self, library_id: str, book_id: int, data: dict[str, Any]) -> Book | None:
        title = text(data.get("title"), limit=1024)
        if title is None:
            return None
        sort_map = as_dict(data.get("author_sort_map"))
        contributors = tuple(
            Contributor(name=name, role="author", sort_name=text(sort_map.get(name), limit=1024))
            for name in (text(a, limit=1024) for a in as_list(data.get("authors")))
            if name is not None
        )
        series: tuple[SeriesRef, ...] = ()
        series_name = text(data.get("series"), limit=1024)
        if series_name:
            series = (SeriesRef(name=series_name, index=_index(data.get("series_index"))),)
        identifiers = [
            Identifier(scheme=scheme.lower(), value=value)
            for scheme, value in (
                (text(k, limit=64), text(v, limit=1024))
                for k, v in as_dict(data.get("identifiers")).items()
            )
            if scheme and value
        ]
        uuid = text(data.get("uuid"), limit=64)
        if uuid:
            identifiers.append(Identifier(scheme="uuid", value=uuid))
        languages = [text(v, limit=16) for v in as_list(data.get("languages"))]
        rating = number(data.get("rating"))
        pages = integer(data.get("pages"))
        published = iso_datetime(data.get("pubdate"))
        assets = self._assets(library_id, book_id, title, data)
        kinds = {asset.kind for asset in assets}
        if kinds == {AssetKind.AUDIO}:
            kind = MediaKind.AUDIOBOOK
        elif AssetKind.AUDIO in kinds:
            kind = MediaKind.MIXED
        elif kinds == {AssetKind.COMIC}:
            kind = MediaKind.COMIC
        elif kinds:
            kind = MediaKind.EBOOK
        else:
            kind = MediaKind.UNKNOWN
        lib = quote(library_id, safe="")
        return Book(
            source_id=f"{library_id}:{book_id}",
            title=title,
            library_id=library_id,
            kind=kind,
            sort_title=text(data.get("title_sort"), limit=1024),
            contributors=contributors,
            series=series,
            description=html_text(text(data.get("comments"))),
            publisher=text(data.get("publisher"), limit=1024),
            published=published.date().isoformat() if published else None,
            language=next((lang for lang in languages if lang), None),
            tags=tuple(t for t in (text(v, limit=256) for v in as_list(data.get("tags"))) if t),
            identifiers=tuple(identifiers),
            rating=rating if rating and 0 < rating <= 5 else None,
            page_count=pages if pages and pages > 0 else None,
            assets=assets,
            cover=Asset(
                kind=AssetKind.COVER,
                name="cover.jpg",
                media_type="image/jpeg",
                url=self.http.url(f"get/cover/{book_id}/{lib}"),
            ),
            added_at=iso_datetime(data.get("timestamp")),
            updated_at=iso_datetime(data.get("last_modified")),
            extra=_custom_columns(as_dict(data.get("user_metadata"))),
        )

    def _assets(
        self, library_id: str, book_id: int, title: str, data: dict[str, Any]
    ) -> tuple[Asset, ...]:
        sizes = {
            str(k).lower(): integer(as_dict(v).get("size"))
            for k, v in as_dict(data.get("format_metadata")).items()
        }
        assets = []
        lib = quote(library_id, safe="")
        for fmt in _formats(data):
            media_type: str | None
            if fmt in AUDIO_FORMATS:
                kind, media_type = AssetKind.AUDIO, AUDIO_FORMATS[fmt]
            elif fmt in COMIC_FORMATS:
                kind, media_type = AssetKind.COMIC, COMIC_FORMATS[fmt]
            else:
                kind, media_type = AssetKind.EBOOK, EBOOK_FORMATS.get(fmt)
            assets.append(
                Asset(
                    kind=kind,
                    name=f"{book_id}.{fmt}",
                    media_type=media_type,
                    size=sizes.get(fmt),
                    url=self.http.url(f"get/{fmt.upper()}/{book_id}/{lib}"),
                    source_id=fmt.upper(),
                )
            )
        return tuple(assets)

    # -- the logged-in user's reading state ---------------------------------------------------

    async def _annotations(self) -> AsyncIterator[tuple[str, str, dict[str, Any]]]:
        """(book source id, format, {last_read_positions, annotations_map}) for every book
        format the web viewer can open."""
        if self.username is None:
            return
        for lib in await self._library_ids(None):
            pending: list[tuple[str, str]] = []
            async for book in self.books(lib):
                book_id = book.source_id.rpartition(":")[2]
                for asset in book.assets:
                    fmt = (asset.source_id or "").lower()
                    if fmt in VIEWER_FORMATS:
                        pending.append((book_id, fmt.upper()))
                if len(pending) >= ANNOTATION_BATCH:
                    # Whole books per batch, so one book's formats arrive together.
                    async for item in self._annotation_batch(lib, pending):
                        yield item
                    pending = []
            if pending:
                async for item in self._annotation_batch(lib, pending):
                    yield item

    async def _annotation_batch(
        self, lib: str, pairs: list[tuple[str, str]]
    ) -> AsyncIterator[tuple[str, str, dict[str, Any]]]:
        which = "_".join(f"{book_id}-{fmt}" for book_id, fmt in pairs)
        data = as_dict(
            await self._json(f"book-get-annotations/{quote(lib, safe='')}/{quote(which)}")
        )
        for book_id, fmt in pairs:
            entry = data.get(f"{book_id}:{fmt}")
            if isinstance(entry, dict):
                yield f"{lib}:{book_id}", fmt, entry

    async def progress(self) -> AsyncIterator[Progress]:
        if self.username is None:
            return
        user = self.username
        latest: tuple[str, Progress] | None = None
        async for book_id, fmt, entry in self._annotations():
            for pos in as_list(entry.get("last_read_positions")):
                pos = as_dict(pos)
                when = _epoch(pos.get("epoch"))
                item = Progress(
                    user_id=user,
                    book_id=book_id,
                    position=Position(locator=text(pos.get("cfi"), limit=4096), asset_id=fmt),
                    fraction=fraction(pos.get("pos_frac")),
                    updated_at=when,
                )
                if latest is not None and latest[0] != book_id:
                    yield latest[1]
                    latest = None
                if latest is None or _newer(item.updated_at, latest[1].updated_at):
                    latest = (book_id, item)
        if latest is not None:
            yield latest[1]

    async def bookmarks(self) -> AsyncIterator[Bookmark]:
        if self.username is None:
            return
        user = self.username
        async for book_id, fmt, entry in self._annotations():
            annotations = as_dict(entry.get("annotations_map"))
            for raw in as_list(annotations.get("bookmark")):
                mark = as_dict(raw)
                pos = text(mark.get("pos"), limit=4096)
                if mark.get("removed") or pos is None:
                    continue
                yield Bookmark(
                    user_id=user,
                    book_id=book_id,
                    position=Position(locator=pos, asset_id=fmt),
                    title=text(mark.get("title"), limit=1024),
                    created_at=iso_datetime(mark.get("timestamp")),
                )
            for raw in as_list(annotations.get("highlight")):
                mark = as_dict(raw)
                start = text(mark.get("start_cfi"), limit=4096)
                if mark.get("removed") or start is None:
                    continue
                yield Bookmark(
                    user_id=user,
                    book_id=book_id,
                    position=Position(locator=start, asset_id=fmt),
                    title=text(mark.get("highlighted_text"), limit=4096),
                    note=text(mark.get("notes")),
                    created_at=iso_datetime(mark.get("timestamp")),
                    source_id=text(mark.get("uuid"), limit=64),
                )

    # -- files --------------------------------------------------------------------------------

    async def download(self, asset: Asset, write: Writer, *, max_bytes: int) -> Download:
        if asset.url is None:
            raise ImportSourceError("this asset has no URL to download")
        async with self._open(asset.url, headers={"Accept-Encoding": "identity"}) as response:
            declared = declared_length(response)
            if declared is not None and declared > max_bytes:
                raise ResponseTooLarge(f"{declared} bytes is over the {max_bytes}-byte limit")
            digest = hashlib.sha256()
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ResponseTooLarge(f"download is over the {max_bytes}-byte limit")
                digest.update(chunk)
                await write(chunk)
            served = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            final_url = str(response.url.copy_with(query=None))
        chosen = served
        if asset.media_type and (not served or extension_for(served) == ".bin"):
            chosen = asset.media_type.split(";")[0].strip().lower()
        return Download(
            url=final_url,
            media_type=chosen or "application/octet-stream",
            size=size,
            sha256=digest.hexdigest(),
            extension=extension_for(chosen),
        )


def _formats(data: dict[str, Any]) -> list[str]:
    seen: dict[str, None] = {}
    names: Iterable[Any] = as_list(data.get("formats")) or list(
        as_dict(data.get("format_metadata"))
    )
    for name in names:
        fmt = text(name, limit=16)
        if fmt and _FORMAT.match(fmt.lower()):
            seen.setdefault(fmt.lower(), None)
    return list(seen)


def _index(value: Any) -> str | None:
    index = number(value)
    if index is None:
        return None
    return str(int(index)) if index.is_integer() else f"{index:g}"


def _epoch(value: Any) -> datetime | None:
    seconds = number(value)
    if seconds is None or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _newer(a: datetime | None, b: datetime | None) -> bool:
    if b is None:
        return True
    return a is not None and a > b


def _custom_columns(user_metadata: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Calibre custom columns as (column label, value) pairs; multi-valued ones joined."""
    extra: list[tuple[str, str]] = []
    for key, raw in user_metadata.items():
        column = as_dict(raw)
        label = text(key, limit=64)
        value = column.get("#value#")
        if label is None or value is None or value == "None":
            continue
        datatype = column.get("datatype")
        if isinstance(value, list):
            rendered = ", ".join(v for v in (text(x, limit=1024) for x in value) if v)
        elif datatype == "bool" and isinstance(value, bool):
            rendered = "true" if value else "false"
        elif datatype == "rating":
            stars = number(value)
            rendered = f"{stars / 2:g}" if stars else ""
        elif datatype == "comments":
            rendered = html_text(text(value)) or ""
        else:
            rendered = text(value, limit=4096) or ""
        if datatype == "series" and rendered:
            index = _index(column.get("#extra#"))
            if index is not None:
                rendered = f"{rendered} [{index}]"
        if rendered:
            extra.append((label, rendered))
    return tuple(extra)
