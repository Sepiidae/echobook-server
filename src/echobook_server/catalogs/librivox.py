"""LibriVox audiobooks.

Search and details use the LibriVox API (https://librivox.org/api/info). Its `title` filter is an
exact match unless anchored with `^` (prefix match), and `author` matches a last name, so a search
asks for both and merges them. The recordings are public domain and hosted by the Internet
Archive; `acquisitions` reads the item's file list from the Archive's metadata API
(https://archive.org/metadata/<identifier>) for M4B files and exact sizes, and falls back to the
LibriVox links alone if the Archive does not answer.
"""

import json
import re
from html import unescape
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from .base import Catalog, check_page
from .http import CatalogHttp
from .models import Acquisition, CatalogEntry, CatalogError, Kind, NotFound, SearchPage
from .opds import html_text

API_URL = "https://librivox.org/api/feed/audiobooks/"
ARCHIVE = "https://archive.org"
RIGHTS = "Public domain. A LibriVox recording (https://librivox.org/); LibriVox is not affiliated."
# Extended records without their (long) section lists: enough for a results page.
SEARCH_FIELDS = (
    "{id,title,description,url_text_source,language,url_zip_file,url_librivox,"
    "totaltimesecs,authors,url_iarchive,genres}"
)
_IDENTIFIER = re.compile(r"^[A-Za-z0-9._\-]+$")
LANGUAGES = {
    "English": "en",
    "German": "de",
    "French": "fr",
    "Spanish": "es",
    "Italian": "it",
    "Dutch": "nl",
    "Portuguese": "pt",
    "Russian": "ru",
    "Chinese": "zh",
    "Japanese": "ja",
    "Latin": "la",
    "Greek": "el",
    "Ancient Greek": "grc",
    "Polish": "pl",
    "Finnish": "fi",
    "Swedish": "sv",
    "Danish": "da",
    "Hebrew": "he",
}


def _str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def archive_identifier(url: str | None) -> str | None:
    """The Internet Archive item behind a `https://archive.org/details/<id>` link."""
    if not url:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    segments = [s for s in parts.path.split("/") if s]
    if (host == "archive.org" or host.endswith(".archive.org")) and len(segments) >= 2:
        identifier = segments[1] if segments[0] in ("details", "download", "compress") else None
        if identifier and _IDENTIFIER.match(identifier):
            return identifier
    return None


class LibriVoxCatalog(Catalog):
    slug = "librivox"
    name = "LibriVox"
    homepage = "https://librivox.org/"
    download_hosts = ("archive.org", "librivox.org")

    def __init__(
        self,
        http: CatalogHttp,
        *,
        api_url: str = API_URL,
        page_size: int = 25,
        cache_ttl: float = 6 * 3600,
    ) -> None:
        super().__init__(http)
        self.api_url = api_url
        self.page_size = page_size
        self.cache_ttl = cache_ttl

    async def _books(self, params: dict[str, str | int]) -> list[dict[str, Any]]:
        fetched = await self.http.get(
            self.api_url,
            params={"format": "json", **params},
            cache_ttl=self.cache_ttl,
            ok_statuses=(200, 404),  # 404 {"error": "Audiobooks could not be found"}
        )
        if fetched.status == 404:
            return []
        try:
            document = json.loads(fetched.body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CatalogError("LibriVox sent unreadable JSON") from exc
        books = document.get("books") if isinstance(document, dict) else None
        if not isinstance(books, list):
            raise CatalogError("LibriVox sent an unexpected document")
        return [b for b in books if isinstance(b, dict)]

    async def search(self, query: str, page: int = 1) -> SearchPage:
        check_page(page)
        query = " ".join(query.replace("^", " ").split())
        if not query:
            return SearchPage((), page, False)
        paging: dict[str, str | int] = {
            "limit": self.page_size,
            "offset": (page - 1) * self.page_size,
            "extended": 1,
            "fields": SEARCH_FIELDS,
        }
        by_title = await self._books({"title": f"^{query}", **paging})
        by_author = await self._books({"author": query.split()[-1], **paging})
        entries: dict[str, CatalogEntry] = {}
        for book in (*by_title, *by_author):
            entry = self._entry(book)
            if entry is not None:
                entries.setdefault(entry.id, entry)
        full = self.page_size
        return SearchPage(
            entries=tuple(entries.values()),
            page=page,
            has_more=len(by_title) >= full or len(by_author) >= full,
        )

    async def get(self, id: str) -> CatalogEntry:
        if not id.isdigit():
            raise NotFound(f"not a LibriVox id: {id!r}")
        books = await self._books({"id": int(id), "extended": 1})
        entry = self._entry(books[0]) if books else None
        if entry is None:
            raise NotFound(f"LibriVox has no audiobook {id!r}")
        return entry

    def _entry(self, book: dict[str, Any]) -> CatalogEntry | None:
        book_id = _str(book.get("id"))
        title = _str(book.get("title"))
        if not book_id or not book_id.isdigit() or not title:
            return None
        authors = tuple(
            " ".join(p for p in (_str(a.get("first_name")), _str(a.get("last_name"))) if p)
            for a in book.get("authors") or []
            if isinstance(a, dict)
        )
        sections = [s for s in book.get("sections") or [] if isinstance(s, dict)]
        narrators = tuple(
            dict.fromkeys(
                name
                for section in sections
                for reader in section.get("readers") or []
                if isinstance(reader, dict) and (name := _str(reader.get("display_name")))
            )
        )
        acquisitions: list[Acquisition] = []
        if zip_url := _str(book.get("url_zip_file")):
            acquisitions.append(
                Acquisition(url=zip_url, media_type="application/zip", title="MP3 files (zip)")
            )
        for section in sorted(sections, key=lambda s: _int(s.get("section_number")) or 0):
            if listen := _str(section.get("listen_url")):
                number = _str(section.get("section_number")) or "?"
                name = unescape(_str(section.get("title")) or "")
                acquisitions.append(
                    Acquisition(
                        url=listen,
                        media_type="audio/mpeg",
                        title=f"{number}: {name}" if name else f"Section {number}",
                    )
                )
        identifier = archive_identifier(_str(book.get("url_iarchive")))
        language = _str(book.get("language"))
        description = _str(book.get("description"))
        text_source = _str(book.get("url_text_source"))
        return CatalogEntry(
            catalog=self.slug,
            id=book_id,
            title=unescape(title),
            kind=Kind.AUDIOBOOK,
            authors=tuple(a for a in authors if a),
            narrators=narrators,
            language=LANGUAGES.get(language, language) if language else None,
            subjects=tuple(
                name
                for genre in book.get("genres") or []
                if isinstance(genre, dict) and (name := _str(genre.get("name")))
            ),
            description=html_text(description) if description else None,
            cover_url=f"{ARCHIVE}/services/img/{identifier}" if identifier else None,
            acquisitions=self._allowed(acquisitions),
            source_url=_str(book.get("url_librivox")),
            rights=RIGHTS,
            duration_seconds=_int(book.get("totaltimesecs")),
            related_urls=(text_source,) if text_source else (),
        )

    async def acquisitions(self, id: str) -> tuple[Acquisition, ...]:
        """M4B files first (when the Archive has them), then the zip, then each section's MP3."""
        entry = await self.get(id)
        identifier = next(
            (archive_identifier(a.url) for a in entry.acquisitions if archive_identifier(a.url)),
            None,
        )
        if identifier is None:
            return entry.acquisitions
        try:
            files = await self._archive_files(identifier)
        except CatalogError:
            return entry.acquisitions
        sizes = {name: size for name, (size, _) in files.items()}
        audiobooks = [
            Acquisition(
                url=f"{ARCHIVE}/download/{identifier}/{quote(name)}",
                media_type="audio/mp4",
                size=size,
                title=f"M4B audiobook ({name})",
            )
            for name, (size, fmt) in sorted(files.items())
            if fmt == "Audiobook" and name.lower().endswith((".m4b", ".m4a"))
        ]

        def size_of(url: str) -> int | None:
            return sizes.get(_file_name(url, identifier) or "")

        sized = [
            Acquisition(a.url, a.media_type, size_of(a.url), a.title) for a in entry.acquisitions
        ]
        return self._allowed([*audiobooks, *sized])

    async def _archive_files(self, identifier: str) -> dict[str, tuple[int | None, str]]:
        fetched = await self.http.get(
            f"{ARCHIVE}/metadata/{identifier}",
            allowed_hosts=self.download_hosts,
            cache_ttl=self.cache_ttl,
        )
        try:
            document = json.loads(fetched.body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CatalogError("the Internet Archive sent unreadable JSON") from exc
        files = document.get("files") if isinstance(document, dict) else None
        if not isinstance(files, list):
            raise CatalogError("the Internet Archive has no file list for this item")
        return {
            name: (_int(f.get("size")), _str(f.get("format")) or "")
            for f in files
            if isinstance(f, dict) and (name := _str(f.get("name"))) and "/" not in name
        }


def _file_name(url: str, identifier: str) -> str | None:
    segments = [unquote(s) for s in urlsplit(url).path.split("/") if s]
    if len(segments) == 3 and segments[0] == "download" and segments[1] == identifier:
        return segments[2]
    return None
