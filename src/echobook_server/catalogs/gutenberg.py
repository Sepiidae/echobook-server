"""Project Gutenberg.

Gutenberg's robot policy (https://www.gutenberg.org/policy/robot_access.html) says
www.gutenberg.org is for human users only and blocks automated access; its robots.txt also
disallows `/ebooks/search`, which is where its OPDS search lives. So this client never touches
www.gutenberg.org:

- **Search** uses Gutenberg's offline catalog (`pg_catalog.csv.gz`, fetched from the mirror at
  most once a day and searched in memory; see `gutenberg_index`). Alternatively, `search_url` can
  name a Gutendex-compatible JSON API (https://github.com/garethbjohnson/gutendex, MIT), such as
  a self-hosted instance. The public gutendex.com is not the default: on 2027-01-01 searches it had
  not cached took from 90 seconds to minutes.
- **Details and formats** come from the book's official RDF record (the catalog data Gutenberg
  publishes for machines, public domain) on a Gutenberg mirror.
- **Downloads** come from that mirror too: Gutenberg's `/ebooks/<id>.<format>` links are rewritten
  to the mirror's `cache/epub/<id>/` files.
"""

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from xml.etree.ElementTree import Element

import httpx

from .base import Catalog, check_page
from .gutenberg_index import GutenbergIndex, IndexedBook
from .http import CatalogHttp
from .models import Acquisition, CatalogEntry, CatalogError, Kind, NotFound, SearchPage
from .opds import element_text, parse_xml

RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
DCTERMS = "{http://purl.org/dc/terms/}"
PGTERMS = "{http://www.gutenberg.org/2009/pgterms/}"
DCAM = "{http://purl.org/dc/dcam/}"

DEFAULT_MIRROR = "https://gutenberg.pglaf.org/"
RIGHTS = (
    "Public domain in the USA. From Project Gutenberg (https://www.gutenberg.org/); "
    "check the laws of your country before using it."
)

# Gutenberg's format links, as the mirror names the same files; best first.
FORMATS: tuple[tuple[str, str, str, str], ...] = (
    ("epub3.images", "pg{id}-images-3.epub", "application/epub+zip", "EPUB3 (with images)"),
    ("epub.images", "pg{id}-images.epub", "application/epub+zip", "EPUB (older readers)"),
    ("epub.noimages", "pg{id}.epub", "application/epub+zip", "EPUB (no images)"),
    ("kf8.images", "pg{id}-images-kf8.mobi", "application/x-mobipocket-ebook", "Kindle (KF8)"),
    ("kindle.images", "pg{id}-images.mobi", "application/x-mobipocket-ebook", "Kindle (older)"),
    ("html.images", "pg{id}-images.html", "text/html", "HTML"),
    ("txt.utf-8", "pg{id}.txt", "text/plain; charset=utf-8", "Plain text (UTF-8)"),
)
_FORMAT_ORDER = {suffix: index for index, (suffix, *_) in enumerate(FORMATS)}
_LINK = re.compile(r"^/ebooks/(\d+)\.([a-z0-9.\-]+)$")
_CACHE = re.compile(r"^/cache/epub/(\d+)/[A-Za-z0-9._\-]+$")


def _display_name(name: str) -> str:
    """Gutenberg writes "Austen, Jane"; show "Jane Austen". Leave anything else alone."""
    parts = [part.strip() for part in name.split(",")]
    if len(parts) == 2 and all(parts):
        return f"{parts[1]} {parts[0]}"
    return name.strip()


class GutenbergCatalog(Catalog):
    slug = "gutenberg"
    name = "Project Gutenberg"
    homepage = "https://www.gutenberg.org/"
    browsable = True

    def __init__(
        self,
        http: CatalogHttp,
        *,
        mirror: str = DEFAULT_MIRROR,
        search_url: str | None = None,
        page_size: int = 32,
        cache_ttl: float = 6 * 3600,
        search_timeout: float = 90.0,
        index_path: Path | None = None,
    ) -> None:
        super().__init__(http)
        self.search_url = search_url
        self.search_timeout = search_timeout
        self.page_size = page_size
        self.mirror = mirror if mirror.endswith("/") else mirror + "/"
        host = httpx.URL(self.mirror).host
        if not host:
            raise ValueError("mirror must be an absolute URL")
        self.download_hosts = (host,)
        self.cache_ttl = cache_ttl
        self.index = GutenbergIndex(
            http,
            urljoin(self.mirror, "cache/epub/feeds/pg_catalog.csv.gz"),
            allowed_hosts=self.download_hosts,
            cache_path=index_path,
        )

    def mirror_url(self, url: str) -> tuple[str, str | None] | None:
        """The mirror URL for a Gutenberg file link, and its format key; None if unknown."""
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL:
            return None
        if parsed.host not in ("gutenberg.org", "www.gutenberg.org", *self.download_hosts):
            return None
        path = parsed.path
        if match := _LINK.match(path):
            book, suffix = match.groups()
            for known, name, *_ in FORMATS:
                if suffix == known:
                    return urljoin(self.mirror, f"cache/epub/{book}/{name.format(id=book)}"), known
            return None
        if _CACHE.match(path):
            return urljoin(self.mirror, path.lstrip("/")), None
        return None

    def _acquisition(self, url: str, size: int | None) -> Acquisition | None:
        mapped = self.mirror_url(url)
        key = mapped[1] if mapped else None
        if mapped is None or key is None:
            return None
        _, _, media_type, title = FORMATS[_FORMAT_ORDER[key]]
        mirror = mapped[0]
        return Acquisition(url=mirror, media_type=media_type, size=size, title=title)

    def _sorted(self, acquisitions: list[tuple[str, Acquisition]]) -> tuple[Acquisition, ...]:
        acquisitions.sort(key=lambda pair: _FORMAT_ORDER[pair[0]])
        return self._allowed(a for _, a in acquisitions)

    # -- search -----------------------------------------------------------------------------------

    async def search(self, query: str, page: int = 1) -> SearchPage:
        check_page(page)
        if self.search_url is None:
            books, total = await self.index.search(query, page, self.page_size)
            return SearchPage(
                entries=tuple(self._from_index(book) for book in books),
                page=page,
                has_more=page * self.page_size < total,
                total=total,
            )
        return await self._search_gutendex(self.search_url, query, page)

    async def browse(self, page: int = 1) -> SearchPage:
        """The most recently added books (from the offline catalog)."""
        check_page(page)
        books, total = await self.index.newest(page, self.page_size)
        return SearchPage(
            entries=tuple(self._from_index(book) for book in books),
            page=page,
            has_more=page * self.page_size < total,
            total=total,
        )

    def _from_index(self, book: IndexedBook) -> CatalogEntry:
        number = book.id
        return CatalogEntry(
            catalog=self.slug,
            id=str(number),
            title=book.title,
            kind=Kind.AUDIOBOOK if book.kind == "Sound" else Kind.EBOOK,
            authors=tuple(_display_name(a) for a in book.authors),
            language=book.languages[0] if book.languages else None,
            subjects=book.subjects,
            # Gutenberg generates a cover for every text; formats (and sizes) come from `get`.
            cover_url=urljoin(self.mirror, f"cache/epub/{number}/pg{number}.cover.medium.jpg"),
            source_url=f"https://www.gutenberg.org/ebooks/{number}",
            rights=RIGHTS,
        )

    async def _search_gutendex(self, search_url: str, query: str, page: int) -> SearchPage:
        fetched = await self.http.get(
            search_url,
            params={"search": query.strip(), "page": page},
            cache_ttl=self.cache_ttl,
            timeout=self.search_timeout,
            ok_statuses=(200, 404),  # Gutendex answers 404 past the last page
        )
        if fetched.status == 404:
            return SearchPage(entries=(), page=page, has_more=False)
        try:
            document = json.loads(fetched.body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise CatalogError("Gutendex sent unreadable JSON") from exc
        results = document.get("results") if isinstance(document, dict) else None
        if not isinstance(results, list):
            raise CatalogError("Gutendex sent an unexpected document")
        entries = tuple(
            entry
            for item in results
            if isinstance(item, dict) and (entry := self._from_gutendex(item)) is not None
        )
        count = document.get("count")
        return SearchPage(
            entries=entries,
            page=page,
            has_more=bool(document.get("next")),
            total=count if isinstance(count, int) else None,
        )

    def _from_gutendex(self, item: dict[str, Any]) -> CatalogEntry | None:
        book = item.get("id")
        title = item.get("title")
        if not isinstance(book, int) or not isinstance(title, str) or item.get("copyright"):
            return None  # still in copyright in the USA: not ours to offer
        formats = item.get("formats") if isinstance(item.get("formats"), dict) else {}
        pairs = []
        cover = None
        for media_type, url in (formats or {}).items():
            if not isinstance(url, str):
                continue
            if media_type.startswith("image/"):
                mapped = self.mirror_url(url)
                cover = mapped[0] if mapped else None
            elif (acquisition := self._acquisition(url, None)) is not None:
                key = self.mirror_url(url)
                if key and key[1]:
                    pairs.append((key[1], acquisition))
        summaries = [s for s in item.get("summaries") or [] if isinstance(s, str)]
        languages = [x for x in item.get("languages") or [] if isinstance(x, str)]
        return CatalogEntry(
            catalog=self.slug,
            id=str(book),
            title=title.strip(),
            kind=Kind.AUDIOBOOK if item.get("media_type") == "Sound" else Kind.EBOOK,
            authors=tuple(
                _display_name(a["name"])
                for a in item.get("authors") or []
                if isinstance(a, dict) and isinstance(a.get("name"), str)
            ),
            language=languages[0] if languages else None,
            subjects=tuple(s for s in item.get("subjects") or [] if isinstance(s, str)),
            description=summaries[0] if summaries else None,
            cover_url=cover,
            acquisitions=self._sorted(pairs),
            source_url=f"https://www.gutenberg.org/ebooks/{book}",
            rights=RIGHTS,
        )

    # -- details (official RDF on the mirror) ---------------------------------------------------

    async def get(self, id: str) -> CatalogEntry:
        if not id.isdigit():
            raise NotFound(f"not a Gutenberg ebook number: {id!r}")
        book = str(int(id))
        fetched = await self.http.get(
            urljoin(self.mirror, f"cache/epub/{book}/pg{book}.rdf"),
            allowed_hosts=self.download_hosts,
            cache_ttl=self.cache_ttl,
            ok_statuses=(200, 404),
        )
        if fetched.status == 404:
            raise NotFound(f"Gutenberg has no ebook #{book}")
        root = parse_xml(fetched.body)
        ebook = root.find(f"{PGTERMS}ebook")
        title = element_text(ebook.find(f"{DCTERMS}title")) if ebook is not None else None
        if ebook is None or title is None:
            raise CatalogError(f"Gutenberg's record for #{book} has no title")
        return self._from_rdf(book, ebook, title)

    def _from_rdf(self, book: str, ebook: Element, title: str) -> CatalogEntry:
        def values(tag: str, vocabulary: str | None = None) -> list[str]:
            found = []
            for holder in ebook.findall(tag):
                for description in holder.findall(f"{RDF}Description"):
                    member = description.find(f"{DCAM}memberOf")
                    scheme = member.get(f"{RDF}resource", "") if member is not None else ""
                    if vocabulary and not scheme.endswith(vocabulary):
                        continue
                    if value := element_text(description.find(f"{RDF}value")):
                        found.append(value)
            return found

        authors = tuple(
            _display_name(name)
            for creator in ebook.findall(f"{DCTERMS}creator")
            for agent in creator.findall(f"{PGTERMS}agent")
            if (name := element_text(agent.find(f"{PGTERMS}name")))
        )
        pairs: list[tuple[str, Acquisition]] = []
        cover = None
        for holder in ebook.findall(f"{DCTERMS}hasFormat"):
            file = holder.find(f"{PGTERMS}file")
            if file is None:
                continue
            url = file.get(f"{RDF}about", "")
            size_text = element_text(file.find(f"{DCTERMS}extent"))
            size = int(size_text) if size_text and size_text.isdigit() else None
            if url.endswith(".cover.medium.jpg"):
                mapped = self.mirror_url(url)
                cover = mapped[0] if mapped else cover
                continue
            mapped = self.mirror_url(url)
            acquisition = self._acquisition(url, size)
            if mapped and mapped[1] and acquisition:
                pairs.append((mapped[1], acquisition))
        if cover is None:
            cover = urljoin(self.mirror, f"cache/epub/{book}/pg{book}.cover.medium.jpg")
        languages = values(f"{DCTERMS}language")
        types = values(f"{DCTERMS}type")
        description = element_text(ebook.find(f"{PGTERMS}marc520"))
        return CatalogEntry(
            catalog=self.slug,
            id=book,
            title=title,
            kind=Kind.AUDIOBOOK if "Sound" in types else Kind.EBOOK,
            authors=authors,
            language=languages[0] if languages else None,
            subjects=tuple(dict.fromkeys(values(f"{DCTERMS}subject", "LCSH"))),
            description=description,
            cover_url=cover,
            acquisitions=self._sorted(pairs),
            source_url=f"https://www.gutenberg.org/ebooks/{book}",
            rights=RIGHTS,
        )
