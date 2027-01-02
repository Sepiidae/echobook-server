"""The interface every public-domain catalog implements."""

from abc import ABC, abstractmethod
from collections.abc import Iterable

from .download import Download, Writer, download
from .http import CatalogHttp, check_url
from .models import Acquisition, CatalogEntry, SearchPage, UnsafeURL


class Catalog(ABC):
    """A public-domain source EchoBook can search and download from.

    Implementations use only the site's official API, feed or catalog data (never scraping), go
    through the shared `CatalogHttp` (User-Agent, rate limits, retries, caps, cache), and keep the
    site's rights statement on every entry for attribution.
    """

    slug: str
    """Stable identifier, e.g. `gutenberg`; used in settings and stored with imported books."""
    name: str
    homepage: str
    download_hosts: tuple[str, ...]
    """Hosts (and their subdomains) that acquisitions may point at. Others are dropped."""
    browsable: bool = False
    """Whether `browse` lists anything (newest books, say) before anyone searches."""

    def __init__(self, http: CatalogHttp) -> None:
        self.http = http

    @abstractmethod
    async def search(self, query: str, page: int = 1) -> SearchPage:
        """Books matching `query`; `page` counts from 1."""

    async def browse(self, page: int = 1) -> SearchPage:
        """Books to show before anyone searches; nothing unless the catalog has such a list."""
        return SearchPage((), check_page(page), False)

    @abstractmethod
    async def get(self, id: str) -> CatalogEntry:
        """One book by its catalog-local id. Raises NotFound."""

    async def acquisitions(self, id: str) -> tuple[Acquisition, ...]:
        """Every downloadable format of a book, best first. Raises NotFound."""
        return (await self.get(id)).acquisitions

    async def download(
        self, acquisition: Acquisition, write: Writer, *, max_bytes: int
    ) -> Download:
        """Stream one acquisition into `write`; see `catalogs.download.download`."""
        return await download(
            self.http,
            acquisition.url,
            write,
            max_bytes=max_bytes,
            allowed_hosts=self.download_hosts,
            media_type_hint=acquisition.media_type,
        )

    def _allowed(self, acquisitions: Iterable[Acquisition]) -> tuple[Acquisition, ...]:
        """Keep acquisitions on this catalog's download hosts, in order, without duplicates."""
        kept: dict[str, Acquisition] = {}
        for acquisition in acquisitions:
            try:
                check_url(acquisition.url, self.download_hosts)
            except UnsafeURL:
                continue
            kept.setdefault(acquisition.url, acquisition)
        return tuple(kept.values())


def check_page(page: int) -> int:
    if page < 1:
        raise ValueError("page counts from 1")
    return page
