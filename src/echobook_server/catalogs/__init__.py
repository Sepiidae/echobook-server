"""Clients for public-domain catalogs (ARCHITECTURE.md §2.12).

A library only: the job queue and ingest call it. Every catalog shares one `CatalogHttp`, which
sets EchoBook's User-Agent, rate-limits per host, retries 429/5xx with backoff, caps response sizes,
follows only http(s) URLs and can cache responses.

ManyBooks and Feedbooks are not here: neither offers an official public-domain feed or API any
more (Sepiidae/echobook-server#20 and #21 record why).
"""

from .base import Catalog
from .download import Download, Writer, download
from .gutenberg import GutenbergCatalog
from .http import USER_AGENT, CatalogHttp, MemoryCache, ResponseCache
from .librivox import LibriVoxCatalog
from .models import (
    Acquisition,
    CatalogEntry,
    CatalogError,
    Kind,
    NotFound,
    RateLimited,
    ResponseTooLarge,
    SearchPage,
    UnsafeURL,
)
from .opds import OpdsFeed, parse_feed
from .standard_ebooks import StandardEbooksCatalog


def default_catalogs(
    http: CatalogHttp, *, standard_ebooks_patron: str | None = None
) -> dict[str, Catalog]:
    """Every supported catalog with its default settings, keyed by slug."""
    catalogs: list[Catalog] = [
        GutenbergCatalog(http),
        StandardEbooksCatalog(http, patron_email=standard_ebooks_patron),
        LibriVoxCatalog(http),
    ]
    return {catalog.slug: catalog for catalog in catalogs}


__all__ = [
    "USER_AGENT",
    "Acquisition",
    "Catalog",
    "CatalogEntry",
    "CatalogError",
    "CatalogHttp",
    "Download",
    "GutenbergCatalog",
    "Kind",
    "LibriVoxCatalog",
    "MemoryCache",
    "NotFound",
    "OpdsFeed",
    "RateLimited",
    "ResponseCache",
    "ResponseTooLarge",
    "SearchPage",
    "StandardEbooksCatalog",
    "UnsafeURL",
    "Writer",
    "default_catalogs",
    "download",
    "parse_feed",
]
