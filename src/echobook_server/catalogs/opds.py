"""A shared parser for OPDS 1.2 (Atom XML) and OPDS 2.0 (JSON) acquisition feeds.

XML goes through defusedxml with DTDs forbidden, so entity expansion and external entities are
refused. Relative links are resolved against the feed's URL; links that are not http(s) are
dropped.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from html import unescape
from typing import Any
from urllib.parse import urljoin
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from .models import Acquisition, CatalogEntry, CatalogError

ATOM = "{http://www.w3.org/2005/Atom}"
DCTERMS = "{http://purl.org/dc/terms/}"
DC = "{http://purl.org/dc/elements/1.1/}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
MEDIA = "{http://search.yahoo.com/mrss/}"

ACQUISITION = "http://opds-spec.org/acquisition"
# Links that need payment, a loan or an account are not downloads we can make.
NOT_FREE = ("/buy", "/borrow", "/subscribe", "/sample", "/preview")
IMAGE = "http://opds-spec.org/image"
THUMBNAIL = "http://opds-spec.org/image/thumbnail"


@dataclass(frozen=True, slots=True)
class OpdsFeed:
    title: str | None
    entries: tuple[CatalogEntry, ...]
    next_url: str | None = None
    search_url: str | None = None
    total: int | None = None


def parse_feed(body: bytes, base_url: str, catalog: str, content_type: str = "") -> OpdsFeed:
    """Parse an OPDS 1.2 or 2.0 feed; the format is taken from the content, not the header."""
    head = body.lstrip()[:1]
    if head in (b"{", b"[") or "json" in content_type:
        return _parse_json(body, base_url, catalog)
    return _parse_atom(body, base_url, catalog)


def _http_url(href: str | None, base_url: str) -> str | None:
    if not href:
        return None
    url = urljoin(base_url, href.strip())
    return url if url.startswith(("http://", "https://")) else None


def _is_free_acquisition(rel: str) -> bool:
    if rel == "enclosure":
        return True
    return rel.startswith(ACQUISITION) and not rel.endswith(NOT_FREE)


def _int(value: Any) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


# -- OPDS 1.2 (Atom) -----------------------------------------------------------------------------


def parse_xml(body: bytes) -> Element:
    try:
        return SafeET.fromstring(body, forbid_dtd=True)
    except (DefusedXmlException, SafeET.ParseError) as exc:
        raise CatalogError(f"unreadable XML: {type(exc).__name__}") from exc


def element_text(element: Element | None) -> str | None:
    if element is None:
        return None
    text = "".join(element.itertext()).strip()
    return text or None


def _parse_atom(body: bytes, base_url: str, catalog: str) -> OpdsFeed:
    root = parse_xml(body)
    if root.tag != f"{ATOM}feed":
        raise CatalogError("not an Atom feed")
    next_url = search_url = None
    for link in root.findall(f"{ATOM}link"):
        rel = link.get("rel", "")
        if rel == "next":
            next_url = _http_url(link.get("href"), base_url)
        elif rel == "search":
            search_url = _http_url(link.get("href"), base_url)
    entries = tuple(
        entry
        for element in root.findall(f"{ATOM}entry")
        if (entry := _atom_entry(element, base_url, catalog)) is not None
    )
    return OpdsFeed(
        title=element_text(root.find(f"{ATOM}title")),
        entries=entries,
        next_url=next_url,
        search_url=search_url,
        total=_int(element_text(root.find(f"{OPENSEARCH}totalResults"))),
    )


def _atom_entry(element: Element, base_url: str, catalog: str) -> CatalogEntry | None:
    entry_id = element_text(element.find(f"{ATOM}id"))
    title = element_text(element.find(f"{ATOM}title"))
    if not entry_id or not title:
        return None
    authors = tuple(
        name
        for author in element.findall(f"{ATOM}author")
        if (name := element_text(author.find(f"{ATOM}name")))
    )
    language = element_text(element.find(f"{DCTERMS}language")) or element_text(
        element.find(f"{DC}language")
    )
    subjects = tuple(
        dict.fromkeys(
            label
            for category in element.findall(f"{ATOM}category")
            if (label := (category.get("label") or category.get("term") or "").strip())
        )
    )
    description = element_text(element.find(f"{ATOM}summary")) or html_text(
        element_text(element.find(f"{ATOM}content"))
    )
    rights = element_text(element.find(f"{ATOM}rights")) or element_text(
        element.find(f"{DCTERMS}rights")
    )

    acquisitions: list[Acquisition] = []
    cover = thumbnail = source = None
    for link in element.findall(f"{ATOM}link"):
        rel = link.get("rel", "")
        url = _http_url(link.get("href"), base_url)
        if url is None:
            continue
        if _is_free_acquisition(rel):
            acquisitions.append(
                Acquisition(
                    url=url,
                    media_type=link.get("type") or "application/octet-stream",
                    size=_int(link.get("length")),
                    title=link.get("title"),
                )
            )
        elif rel == IMAGE:
            cover = cover or url
        elif rel == THUMBNAIL:
            thumbnail = thumbnail or url
        elif rel == "alternate" and link.get("type", "") in ("text/html", "application/xhtml+xml"):
            source = source or url
    if thumbnail is None:
        media = element.find(f"{MEDIA}thumbnail")
        if media is not None:
            thumbnail = _http_url(media.get("url"), base_url)
    return CatalogEntry(
        catalog=catalog,
        id=entry_id,
        title=title,
        authors=authors,
        language=language,
        subjects=subjects,
        description=description,
        cover_url=cover or thumbnail,
        acquisitions=tuple(acquisitions),
        source_url=source,
        rights=rights,
    )


_BLOCK_TAG = re.compile(r"</?(?:p|br|div|li|ul|ol|h[1-6]|blockquote)\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


def html_text(html: str | None) -> str | None:
    """Plain text from an escaped-HTML description. Good enough for a blurb, not a renderer."""
    if not html:
        return None
    text = _SPACE.sub(" ", unescape(_TAG.sub("", _BLOCK_TAG.sub(" ", html)))).strip()
    return text or None


# -- OPDS 2.0 (JSON) -----------------------------------------------------------------------------


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _names(value: Any) -> tuple[str, ...]:
    names = []
    for item in _as_list(value):
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, dict):  # a localized string
            name = next(iter(name.values()), None)
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return tuple(names)


def _parse_json(body: bytes, base_url: str, catalog: str) -> OpdsFeed:
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogError("unreadable OPDS 2.0 JSON") from exc
    if not isinstance(document, dict):
        raise CatalogError("not an OPDS 2.0 feed")
    metadata = document.get("metadata") or {}
    publications: list[Any] = list(_as_list(document.get("publications")))
    for group in _as_list(document.get("groups")):
        if isinstance(group, dict):
            publications.extend(_as_list(group.get("publications")))
    next_url = search_url = None
    for link in _links(document.get("links")):
        rels = _as_list(link.get("rel"))
        if "next" in rels:
            next_url = _http_url(link.get("href"), base_url)
        elif "search" in rels:
            search_url = link.get("href")  # templated; resolved by the caller
    entries = tuple(
        entry
        for publication in publications
        if isinstance(publication, dict)
        and (entry := _json_entry(publication, base_url, catalog)) is not None
    )
    title = metadata.get("title") if isinstance(metadata, dict) else None
    total = _int(metadata.get("numberOfItems")) if isinstance(metadata, dict) else None
    return OpdsFeed(
        title=title if isinstance(title, str) else None,
        entries=entries,
        next_url=next_url,
        search_url=search_url,
        total=total,
    )


def _links(value: Any) -> Iterable[dict[str, Any]]:
    return (link for link in _as_list(value) if isinstance(link, dict))


def _json_entry(publication: dict[str, Any], base_url: str, catalog: str) -> CatalogEntry | None:
    metadata = publication.get("metadata")
    if not isinstance(metadata, dict):
        return None
    title = metadata.get("title")
    if isinstance(title, dict):
        title = next(iter(title.values()), None)
    self_link = next(
        (
            link.get("href")
            for link in _links(publication.get("links"))
            if link.get("rel") == "self"
        ),
        None,
    )
    entry_id = metadata.get("identifier") or self_link
    if not isinstance(title, str) or not isinstance(entry_id, str):
        return None
    language = next((x for x in _as_list(metadata.get("language")) if isinstance(x, str)), None)
    description = metadata.get("description")

    acquisitions: list[Acquisition] = []
    source = None
    for link in _links(publication.get("links")):
        url = _http_url(link.get("href"), base_url)
        if url is None:
            continue
        rels = [r for r in _as_list(link.get("rel")) if isinstance(r, str)]
        properties = link.get("properties") if isinstance(link.get("properties"), dict) else {}
        if any(_is_free_acquisition(rel) for rel in rels) and not (properties or {}).get("price"):
            acquisitions.append(
                Acquisition(
                    url=url,
                    media_type=link.get("type") or "application/octet-stream",
                    size=_int((properties or {}).get("size") or link.get("size")),
                    title=link.get("title") if isinstance(link.get("title"), str) else None,
                )
            )
        elif "alternate" in rels and link.get("type") in ("text/html", "application/xhtml+xml"):
            source = source or url
    images = [
        (_int(image.get("width")) or 0, url)
        for image in _links(publication.get("images"))
        if (url := _http_url(image.get("href"), base_url))
    ]
    cover = max(images)[1] if images else None
    return CatalogEntry(
        catalog=catalog,
        id=entry_id,
        title=title.strip(),
        authors=_names(metadata.get("author")),
        narrators=_names(metadata.get("narrator")),
        language=language,
        subjects=tuple(dict.fromkeys(_names(metadata.get("subject")))),
        description=html_text(description) if isinstance(description, str) else None,
        cover_url=cover,
        acquisitions=tuple(acquisitions),
        source_url=source,
        rights=metadata.get("rights") if isinstance(metadata.get("rights"), str) else None,
    )
