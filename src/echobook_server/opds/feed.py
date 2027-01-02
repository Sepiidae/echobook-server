"""What a feed says, independent of how it is written out."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

ATOM_NAVIGATION = "application/atom+xml;profile=opds-catalog;kind=navigation"
ATOM_ACQUISITION = "application/atom+xml;profile=opds-catalog;kind=acquisition"
ATOM_ENTRY = "application/atom+xml;type=entry;profile=opds-catalog"
OPDS2 = "application/opds+json"
OPENSEARCH_TYPE = "application/opensearchdescription+xml"

ACQUISITION = "http://opds-spec.org/acquisition"
IMAGE = "http://opds-spec.org/image"
THUMBNAIL = "http://opds-spec.org/image/thumbnail"
SORT_NEW = "http://opds-spec.org/sort/new"
# OPDS Page Streaming Extension 1.2: comic pages one by one, for apps that don't download CBZs.
PSE_STREAM = "http://vaemendis.net/opds-pse/stream"
PSE_NS = "http://vaemendis.net/opds-pse/ns"

FeedKind = Literal["navigation", "acquisition"]


@dataclass(frozen=True)
class Link:
    href: str
    rel: str
    type: str
    title: str | None = None
    length: int | None = None  # bytes, for acquisitions
    pse_count: int | None = None  # pages, for an OPDS-PSE stream link


@dataclass(frozen=True)
class NavItem:
    """An entry of a navigation feed: a link to another feed."""

    id: str
    title: str
    href: str
    kind: FeedKind  # what the target feed is
    rel: str = "subsection"
    summary: str | None = None
    count: int | None = None  # items behind the link, when known


@dataclass(frozen=True)
class Contributor:
    name: str
    href: str | None = None  # the acquisition feed of their books


@dataclass(frozen=True)
class Publication:
    id: str  # urn:uuid:<book id>
    title: str
    updated: datetime
    added: datetime
    audio: bool = False
    subtitle: str | None = None
    authors: list[Contributor] = field(default_factory=list)
    narrators: list[Contributor] = field(default_factory=list)
    language: str | None = None
    published: str | None = None
    publisher: str | None = None
    description: str | None = None
    subjects: list[str] = field(default_factory=list)
    series: str | None = None
    series_index: float | None = None
    series_href: str | None = None
    duration_ms: int | None = None
    acquisitions: list[Link] = field(default_factory=list)
    entry_href: str | None = None  # its own entry document (OPDS 1.2) or publication (2.0)
    cover: Link | None = None
    thumbnail: Link | None = None


@dataclass(frozen=True)
class Page:
    number: int  # from 1
    size: int
    total: int
    first: str
    previous: str | None
    next: str | None
    last: str


@dataclass
class Feed:
    id: str
    title: str
    updated: datetime
    kind: FeedKind
    self_href: str
    start_href: str
    up_href: str | None = None
    search_href: str | None = None  # Atom: the OpenSearch description
    search_template: str | None = None  # OPDS 2.0: a URI template with {?query}
    navigation: list[NavItem] = field(default_factory=list)
    publications: list[Publication] = field(default_factory=list)
    page: Page | None = None
