"""Standard Ebooks.

Standard Ebooks' full OPDS and Atom feeds (catalog, search) are a benefit of its Patrons Circle:
a patron's email address is the HTTP Basic user name, with an empty password
(https://standardebooks.org/feeds). Only the New Releases feeds (the 15 latest books) are open to
everyone. So:

- With `patron_email`, search uses the OPDS catalog's OpenSearch template
  (`/feeds/opds/all?query=…&per-page=…&page=…`, from https://standardebooks.org/opensearch).
- Without it, search and details are limited to the open New Releases Atom feed.

Its robots.txt disallows `/honeypot` (following it bans the IP for 24 hours) for everyone, and
disallows downloads only for named AI and SEO crawlers. This client only requests feed URLs and
the download links the feeds list, and drops any link that leads to the honeypot.
"""

import base64
import re
from dataclasses import replace

from .base import Catalog, check_page
from .http import CatalogHttp
from .models import Acquisition, CatalogEntry, NotFound, SearchPage
from .opds import parse_feed

DEFAULT_BASE_URL = "https://standardebooks.org"
_ID = re.compile(r"^[a-z0-9][a-z0-9\-_]*(/[a-z0-9][a-z0-9\-_]*)+$")


class StandardEbooksCatalog(Catalog):
    slug = "standard-ebooks"
    name = "Standard Ebooks"
    homepage = "https://standardebooks.org/"
    download_hosts = ("standardebooks.org",)
    browsable = True

    def __init__(
        self,
        http: CatalogHttp,
        *,
        patron_email: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        page_size: int = 24,
        cache_ttl: float = 3600,
    ) -> None:
        super().__init__(http)
        self.base_url = base_url.rstrip("/")
        self.page_size = page_size
        self.cache_ttl = cache_ttl
        self._headers: dict[str, str] = {}
        if patron_email:
            token = base64.b64encode(f"{patron_email}:".encode()).decode("ascii")
            self._headers["Authorization"] = f"Basic {token}"

    @property
    def has_full_catalog(self) -> bool:
        return bool(self._headers)

    def _entry(self, entry: CatalogEntry) -> CatalogEntry | None:
        prefix = f"{self.base_url}/ebooks/"
        if not entry.id.startswith(prefix):
            return None
        book_id = entry.id.removeprefix(prefix).strip("/")
        if not _ID.match(book_id):
            return None
        acquisitions = self._allowed(
            a for a in entry.acquisitions if "/honeypot" not in a.url and _is_book(a)
        )
        return replace(
            entry,
            catalog=self.slug,
            id=book_id,
            acquisitions=acquisitions,
            source_url=entry.source_url or entry.id,
        )

    async def _feed(
        self, url: str, params: dict[str, str | int] | None = None
    ) -> tuple[list[CatalogEntry], bool, int | None]:
        fetched = await self.http.get(
            url,
            params=params,
            headers=self._headers,
            allowed_hosts=self.download_hosts,
            cache_ttl=self.cache_ttl,
        )
        feed = parse_feed(fetched.body, fetched.url, self.slug, fetched.content_type)
        entries = [e for raw in feed.entries if (e := self._entry(raw)) is not None]
        return entries, feed.next_url is not None, feed.total

    async def _new_releases(self) -> list[CatalogEntry]:
        entries, _, _ = await self._feed(f"{self.base_url}/feeds/atom/new-releases")
        return entries

    async def search(self, query: str, page: int = 1) -> SearchPage:
        check_page(page)
        if self.has_full_catalog:
            entries, has_next, total = await self._feed(
                f"{self.base_url}/feeds/opds/all",
                {"query": query.strip(), "per-page": self.page_size, "page": page},
            )
            has_more = has_next or (total is not None and page * self.page_size < total)
            return SearchPage(tuple(entries), page, has_more, total)
        words = query.casefold().split()
        matches = [e for e in await self._new_releases() if _matches(e, words)]
        start = (page - 1) * self.page_size
        return SearchPage(
            entries=tuple(matches[start : start + self.page_size]),
            page=page,
            has_more=len(matches) > start + self.page_size,
            total=len(matches),
        )

    async def browse(self, page: int = 1) -> SearchPage:
        """The newest releases (the open feed, so patrons and everyone else see the same)."""
        check_page(page)
        entries = await self._new_releases()
        start = (page - 1) * self.page_size
        return SearchPage(
            entries=tuple(entries[start : start + self.page_size]),
            page=page,
            has_more=len(entries) > start + self.page_size,
            total=len(entries),
        )

    async def get(self, id: str) -> CatalogEntry:
        if not _ID.match(id):
            raise NotFound(f"not a Standard Ebooks id: {id!r}")
        if self.has_full_catalog:
            # There is no per-book feed; search for the words of the id and pick the exact one.
            query = " ".join(id.split("/")[1].split("-"))
            entries, _, _ = await self._feed(
                f"{self.base_url}/feeds/opds/all",
                {"query": query, "per-page": 48, "page": 1},
            )
        else:
            entries = await self._new_releases()
        for entry in entries:
            if entry.id == id:
                return entry
        if not self.has_full_catalog:
            raise NotFound(
                f"{id!r} is not among the newest releases; the full catalog needs "
                "Standard Ebooks Patrons Circle access"
            )
        raise NotFound(f"Standard Ebooks has no ebook {id!r}")


def _is_book(acquisition: Acquisition) -> bool:
    # The single-page XHTML is a reading view, not a file to keep.
    return acquisition.media_type != "application/xhtml+xml"


def _matches(entry: CatalogEntry, words: list[str]) -> bool:
    haystack = " ".join((entry.title, *entry.authors, *entry.subjects)).casefold()
    return all(word in haystack for word in words)
