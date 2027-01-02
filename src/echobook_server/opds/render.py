"""Writing a Feed out: OPDS 1.2 is Atom (RFC 4287) with the OPDS, Dublin Core, OpenSearch and
threading namespaces; OPDS 2.0 is JSON. Links are root-relative, so a reverse proxy that keeps
the path works without configuration."""

from datetime import UTC, datetime
from typing import Any
from xml.etree.ElementTree import Element, SubElement, register_namespace, tostring
from xml.sax.saxutils import escape, quoteattr

from ..library.metadata import CONTROL
from .feed import (
    ACQUISITION,
    ATOM_ACQUISITION,
    ATOM_ENTRY,
    ATOM_NAVIGATION,
    IMAGE,
    OPDS2,
    PSE_NS,
    THUMBNAIL,
    Feed,
    FeedKind,
    Link,
    Publication,
)

ATOM_NS = "http://www.w3.org/2005/Atom"
DCTERMS_NS = "http://purl.org/dc/terms/"
OPDS_NS = "http://opds-spec.org/2010/catalog"
OPENSEARCH_NS = "http://a9.com/-/spec/opensearch/1.1/"
THREAD_NS = "http://purl.org/syndication/thread/1.0"

for _prefix, _uri in (
    ("", ATOM_NS),
    ("dcterms", DCTERMS_NS),
    ("opds", OPDS_NS),
    ("opensearch", OPENSEARCH_NS),
    ("thr", THREAD_NS),
    ("pse", PSE_NS),
):
    register_namespace(_prefix, _uri)

GENERATOR = "EchoBook"


def _a(tag: str) -> str:
    return f"{{{ATOM_NS}}}{tag}"


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atom_type(kind: FeedKind) -> str:
    return ATOM_NAVIGATION if kind == "navigation" else ATOM_ACQUISITION


def _clean(value: str) -> str:
    """XML 1.0 can't carry control characters even escaped, and titles, names and descriptions
    come from untrusted files: drop them (as DLNA's DIDL does)."""
    return CONTROL.sub("", value)


def _attrs(values: dict[str, str]) -> dict[str, str]:
    return {key: _clean(value) for key, value in values.items()}


def _text(parent: Element, tag: str, value: str, **attrs: str) -> Element:
    child = SubElement(parent, tag, _attrs(attrs))
    child.text = _clean(value)
    return child


def _link(parent: Element, link: Link) -> Element:
    attrs = {"rel": link.rel, "href": link.href, "type": link.type}
    if link.title:
        attrs["title"] = link.title
    if link.length is not None:
        attrs["length"] = str(link.length)
    if link.pse_count is not None:
        attrs[f"{{{PSE_NS}}}count"] = str(link.pse_count)
    return SubElement(parent, _a("link"), _attrs(attrs))


# -- OPDS 1.2 ----------------------------------------------------------------------------------


def atom(feed: Feed) -> bytes:
    """The feed as OPDS 1.2. Besides the OpenSearch description, a templated search link
    ({searchTerms}) serves apps that don't read descriptions."""
    root = Element(_a("feed"))
    _text(root, _a("id"), feed.id)
    _text(root, _a("title"), feed.title)
    _text(root, _a("updated"), _stamp(feed.updated))
    author = SubElement(root, _a("author"))
    _text(author, _a("name"), GENERATOR)
    _text(root, _a("generator"), GENERATOR)
    own = _atom_type(feed.kind)
    _link(root, Link(feed.self_href, "self", own))
    _link(root, Link(feed.start_href, "start", ATOM_NAVIGATION))
    if feed.up_href:
        _link(root, Link(feed.up_href, "up", ATOM_NAVIGATION))
    if feed.search_href:
        _link(root, Link(feed.search_href, "search", "application/opensearchdescription+xml"))
    if feed.search_template:
        template = feed.search_template.replace("{?query}", "?q={searchTerms}")
        _link(root, Link(template, "search", ATOM_ACQUISITION))
    if feed.page:
        page = feed.page
        _link(root, Link(page.first, "first", own))
        if page.previous:
            _link(root, Link(page.previous, "previous", own))
        if page.next:
            _link(root, Link(page.next, "next", own))
        _link(root, Link(page.last, "last", own))
        _text(root, f"{{{OPENSEARCH_NS}}}totalResults", str(page.total))
        _text(root, f"{{{OPENSEARCH_NS}}}itemsPerPage", str(page.size))
        _text(root, f"{{{OPENSEARCH_NS}}}startIndex", str((page.number - 1) * page.size + 1))
    for item in feed.navigation:
        entry = SubElement(root, _a("entry"))
        _text(entry, _a("title"), item.title)
        _text(entry, _a("id"), item.id)
        _text(entry, _a("updated"), _stamp(feed.updated))
        _text(entry, _a("content"), item.summary or "", type="text")
        link = _link(entry, Link(item.href, item.rel, _atom_type(item.kind)))
        if item.count is not None:
            link.set(f"{{{THREAD_NS}}}count", str(item.count))
    for publication in feed.publications:
        root.append(_atom_entry(publication))
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + tostring(root, encoding="unicode").encode()


def atom_entry(book: Publication) -> bytes:
    """One publication as a standalone OPDS 1.2 entry document."""
    body = tostring(_atom_entry(book), encoding="unicode")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + body.encode()


def _atom_entry(book: Publication) -> Element:
    entry = Element(_a("entry"))
    title = f"{book.title}: {book.subtitle}" if book.subtitle else book.title
    _text(entry, _a("title"), title)
    _text(entry, _a("id"), book.id)
    _text(entry, _a("updated"), _stamp(book.updated))
    _text(entry, _a("published"), _stamp(book.added))
    for person in book.authors:
        author = SubElement(entry, _a("author"))
        _text(author, _a("name"), person.name)
        if person.href:
            _text(author, _a("uri"), person.href)
    for person in book.narrators:
        contributor = SubElement(entry, _a("contributor"))
        _text(contributor, _a("name"), person.name)
    if book.language:
        _text(entry, f"{{{DCTERMS_NS}}}language", book.language)
    if book.publisher:
        _text(entry, f"{{{DCTERMS_NS}}}publisher", book.publisher)
    if book.published:
        _text(entry, f"{{{DCTERMS_NS}}}issued", book.published)
    for subject in book.subjects:
        SubElement(entry, _a("category"), _attrs({"term": subject, "label": subject}))
    if book.description:
        _text(entry, _a("summary"), book.description, type="text")
    _text(entry, _a("content"), book.description or "", type="text")
    if book.entry_href:
        _link(entry, Link(book.entry_href, "alternate", ATOM_ENTRY))
    for image in (book.cover, book.thumbnail):
        if image is not None:
            _link(entry, image)
    for acquisition in book.acquisitions:
        _link(entry, acquisition)
    if book.series and book.series_href:
        number = f" {book.series_index:g}" if book.series_index is not None else ""
        _link(entry, Link(book.series_href, "related", ATOM_ACQUISITION, f"{book.series}{number}"))
    return entry


def opensearch(title: str, template: str) -> bytes:
    """An OpenSearch 1.1 description whose one URL answers with an acquisition feed. Written by
    hand: readers expect OpenSearch as the default namespace, which ElementTree won't give
    elements that carry unprefixed attributes."""
    title, template = _clean(title), _clean(template)
    name = escape(title[:16])
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<OpenSearchDescription xmlns="{OPENSEARCH_NS}">'
        f"<ShortName>{name}</ShortName>"
        f"<Description>Search {escape(title)}</Description>"
        "<InputEncoding>UTF-8</InputEncoding><OutputEncoding>UTF-8</OutputEncoding>"
        f"<Url type={quoteattr(ATOM_ACQUISITION)} template={quoteattr(template)}/>"
        "</OpenSearchDescription>"
    )
    return body.encode()


# -- OPDS 2.0 ----------------------------------------------------------------------------------


def _json_link(link: Link) -> dict[str, Any]:
    out: dict[str, Any] = {"rel": link.rel, "href": link.href, "type": link.type}
    if link.title:
        out["title"] = link.title
    if link.length is not None:
        out["properties"] = {"size": link.length}
    return out


def json_feed(feed: Feed) -> dict[str, Any]:
    """The feed as OPDS 2.0. Every link in it points at the OPDS 2.0 feeds."""
    metadata: dict[str, Any] = {"title": feed.title, "modified": _stamp(feed.updated)}
    links: list[dict[str, Any]] = [
        {"rel": "self", "href": feed.self_href, "type": OPDS2},
        {"rel": "start", "href": feed.start_href, "type": OPDS2},
    ]
    if feed.up_href:
        links.append({"rel": "up", "href": feed.up_href, "type": OPDS2})
    if feed.search_template:
        links.append(
            {"rel": "search", "href": feed.search_template, "type": OPDS2, "templated": True}
        )
    if feed.page:
        page = feed.page
        metadata |= {
            "numberOfItems": page.total,
            "itemsPerPage": page.size,
            "currentPage": page.number,
        }
        links.append({"rel": "first", "href": page.first, "type": OPDS2})
        if page.previous:
            links.append({"rel": "previous", "href": page.previous, "type": OPDS2})
        if page.next:
            links.append({"rel": "next", "href": page.next, "type": OPDS2})
        links.append({"rel": "last", "href": page.last, "type": OPDS2})
    out: dict[str, Any] = {"metadata": metadata, "links": links}
    if feed.kind == "navigation":
        navigation = []
        for item in feed.navigation:
            entry: dict[str, Any] = {
                "href": item.href,
                "title": item.title,
                "type": OPDS2,
                "rel": item.rel,
            }
            if item.count is not None:
                entry["properties"] = {"numberOfItems": item.count}
            navigation.append(entry)
        out["navigation"] = navigation
    else:
        out["publications"] = [publication_json(book) for book in feed.publications]
    return out


def publication_json(book: Publication) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "@type": "http://schema.org/Audiobook" if book.audio else "http://schema.org/Book",
        "identifier": book.id,
        "title": book.title,
        "modified": _stamp(book.updated),
    }
    if book.subtitle:
        metadata["subtitle"] = book.subtitle
    for key, people in (("author", book.authors), ("narrator", book.narrators)):
        if people:
            metadata[key] = [
                {"name": p.name} | ({"links": [{"href": p.href, "type": OPDS2}]} if p.href else {})
                for p in people
            ]
    for key, value in (
        ("language", book.language),
        ("publisher", book.publisher),
        ("published", book.published),
        ("description", book.description),
    ):
        if value:
            metadata[key] = value
    if book.subjects:
        metadata["subject"] = [{"name": s} for s in book.subjects]
    if book.series:
        series: dict[str, Any] = {"name": book.series}
        if book.series_index is not None:
            series["position"] = book.series_index
        if book.series_href:
            series["links"] = [{"href": book.series_href, "type": OPDS2}]
        metadata["belongsTo"] = {"series": [series]}
    if book.duration_ms:
        metadata["duration"] = round(book.duration_ms / 1000)
    images = []
    for image in (book.cover, book.thumbnail):
        if image is not None:
            images.append({"href": image.href, "type": image.type})
    return {
        "metadata": metadata,
        "links": (
            [{"rel": "self", "href": book.entry_href, "type": OPDS2}] if book.entry_href else []
        )
        + [_json_link(a) for a in book.acquisitions if a.rel == ACQUISITION],
        "images": images,
    }


__all__ = [
    "IMAGE",
    "THUMBNAIL",
    "atom",
    "atom_entry",
    "json_feed",
    "opensearch",
    "publication_json",
]
