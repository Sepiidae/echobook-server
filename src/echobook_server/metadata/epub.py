"""EPUB 2 and 3: the OPF package document, the NCX or nav table of contents, and the cover."""

import mimetypes
import posixpath
import re
from typing import IO
from xml.etree.ElementTree import Element

from . import text
from .model import Confidence, Cover, Extracted, FieldSource, TocEntry
from .safety import (
    Budget,
    Deadline,
    ExtractionError,
    Limits,
    SafeZip,
    attr,
    local,
    resolve_href,
    text_of,
)

SOURCE = "opf"
HIGH = Confidence.EMBEDDED
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/svg+xml", "image/avif")


def _opf_path(archive: SafeZip) -> str:
    name = archive.find("META-INF/container.xml")
    if name is not None:
        root = archive.read_xml(name)
        for element in root.iter():
            if local(element.tag) != "rootfile":
                continue
            media_type = element.get("media-type", "application/oebps-package+xml")
            path = resolve_href("", element.get("full-path", ""))
            if path and media_type == "application/oebps-package+xml":
                found = archive.find(path)
                if found:
                    return found
    # A broken container: fall back to the first .opf in the archive.
    for candidate in archive.names:
        if candidate.lower().endswith(".opf"):
            return candidate
    raise ExtractionError("EPUB has no package document (OPF)")


class _Manifest:
    def __init__(self, package: Element, opf_dir: str) -> None:
        self.by_id: dict[str, dict[str, str]] = {}
        for element in package.iter():
            if local(element.tag) != "item":
                continue
            item = {local(k): v for k, v in element.attrib.items()}
            href = resolve_href(opf_dir, item.get("href", ""))
            if href is None:
                continue
            item["path"] = href
            self.by_id[item.get("id", href)] = item

    def with_property(self, prop: str) -> dict[str, str] | None:
        for item in self.by_id.values():
            if prop in item.get("properties", "").split():
                return item
        return None


def _refines(metadata: Element) -> dict[str, dict[str, str]]:
    """EPUB 3 `<meta refines="#id" property="...">` values, grouped by the id they refine."""
    result: dict[str, dict[str, str]] = {}
    for element in metadata:
        if local(element.tag) == "meta" and element.get("refines", "").startswith("#"):
            prop = element.get("property")
            if prop:
                result.setdefault(element.get("refines", "")[1:], {})[prop] = text_of(element)
    return result


def _metadata(out: Extracted, package: Element) -> None:
    metadata = next((e for e in package if local(e.tag) == "metadata"), None)
    if metadata is None:
        out.warn("EPUB package has no metadata")
        return
    refines = _refines(metadata)
    metas: dict[str, str] = {}
    for element in metadata.iter():
        if local(element.tag) != "meta":
            continue
        name = element.get("name")
        if name:
            metas.setdefault(name, element.get("content", ""))
        prop = element.get("property")
        if prop and not element.get("refines"):
            metas.setdefault(prop, text_of(element))

    titles: list[tuple[str, str]] = []  # (type, value)
    authors, narrators, contributors = [], [], []
    subjects: list[str] = []
    for element in metadata:
        name = local(element.tag)
        value = text.clean(text_of(element))
        if not value:
            continue
        ident = element.get("id", "")
        extra = refines.get(ident, {})
        if name == "title":
            titles.append((extra.get("title-type", ""), value))
        elif name in ("creator", "contributor"):
            role = (
                attr(element, "role") or extra.get("role") or ("aut" if name == "creator" else "")
            )
            file_as = attr(element, "file-as") or extra.get("file-as")
            person = text.person(value, role or None, file_as)
            if role == "aut":
                authors.append(person)
            elif role == "nrt":
                narrators.append(person)
            else:
                contributors.append(person)
        elif name == "language":
            out.offer("language", text.language(value), SOURCE, HIGH)
        elif name == "publisher":
            out.offer("publisher", value, SOURCE, HIGH)
        elif name == "date":
            event = attr(element, "event")
            if event in (None, "publication", "original-publication"):
                date, year = text.date(value)
                out.offer("date", date, SOURCE, HIGH)
                out.offer("year", year, SOURCE, HIGH)
        elif name == "description":
            out.offer("description", text.strip_html(value), SOURCE, HIGH)
        elif name == "subject":
            subjects.append(value)
        elif name == "identifier":
            _identifier(out, value, (attr(element, "scheme") or "").lower())

    main = [v for t, v in titles if t == "main"] or [v for t, v in titles if t != "subtitle"]
    subtitles = [v for t, v in titles if t == "subtitle"]
    if main:
        out.offer("title", main[0], SOURCE, HIGH)
    if subtitles:
        out.offer("subtitle", subtitles[0], SOURCE, HIGH)
    out.offer("authors", authors, SOURCE, HIGH)
    out.offer("narrators", narrators, SOURCE, HIGH)
    out.offer("contributors", contributors, SOURCE, HIGH)
    out.offer("subjects", list(dict.fromkeys(subjects)), SOURCE, HIGH)

    # Series: EPUB 3 collections first, then Calibre's meta tags.
    for element in metadata:
        if local(element.tag) == "meta" and element.get("property") == "belongs-to-collection":
            extra = refines.get(element.get("id", ""), {})
            if extra.get("collection-type", "series") == "series":
                out.offer("series", text.clean(text_of(element)), SOURCE, HIGH)
                out.offer("series_index", text.number(extra.get("group-position")), SOURCE, HIGH)
                break
    out.offer("series", text.clean(metas.get("calibre:series")), "opf-calibre", HIGH)
    out.offer("series_index", text.number(metas.get("calibre:series_index")), "opf-calibre", HIGH)


def _identifier(out: Extracted, value: str, scheme: str) -> None:
    lowered = value.lower()
    if scheme == "isbn" or lowered.startswith("urn:isbn:") or lowered.startswith("isbn"):
        found = text.isbn(value.split(":", 1)[-1] if ":" in value else value)
        if found:
            out.offer_identifier("isbn", found, SOURCE, HIGH)
            return
    if scheme in ("amazon", "asin", "mobi-asin") or lowered.startswith(("urn:asin:", "asin:")):
        found = text.asin(value.rsplit(":", 1)[-1])
        if found:
            out.offer_identifier("asin", found, SOURCE, HIGH)
            return
    if lowered.startswith("urn:uuid:") or scheme == "uuid":
        out.offer_identifier("uuid", value.rsplit(":", 1)[-1], SOURCE, HIGH)
        return
    if scheme in ("calibre", "google", "goodreads", "doi", "openlibrary"):
        out.offer_identifier(scheme, value, SOURCE, HIGH)
        return
    if lowered.startswith("doi:") or lowered.startswith("urn:doi:"):
        out.offer_identifier("doi", value.split(":", 1)[-1].removeprefix("doi:"), SOURCE, HIGH)
        return
    found = text.isbn(value)
    if found and re.fullmatch(r"[\d\- Xx]+", value.strip()):
        out.offer_identifier("isbn", found, SOURCE, HIGH)


def _nav_toc(archive: SafeZip, path: str, limits: Limits) -> list[TocEntry]:
    root = archive.read_xml(path)
    base = posixpath.dirname(path)
    navs = [e for e in root.iter() if local(e.tag) == "nav"]
    toc_nav = next((n for n in navs if attr(n, "type") == "toc"), navs[0] if navs else None)
    if toc_nav is None:
        return []
    entries: list[TocEntry] = []

    def walk(ol: Element, level: int) -> None:
        if level >= limits.max_depth:
            return
        for li in ol:
            if local(li.tag) != "li" or len(entries) >= limits.max_toc_entries:
                continue
            label = next((c for c in li if local(c.tag) in ("a", "span")), None)
            title = text.clean(text_of(label))
            if title:
                href = label.get("href") if label is not None else None
                entries.append(TocEntry(title=title, level=level, href=_href(base, href)))
            for child in li:
                if local(child.tag) == "ol":
                    walk(child, level + 1)

    for child in toc_nav:
        if local(child.tag) == "ol":
            walk(child, 0)
    return entries


def _href(base: str, href: str | None) -> str | None:
    if not href:
        return None
    fragment = "#" + href.split("#", 1)[1] if "#" in href else ""
    path = resolve_href(base, href)
    return (path + fragment) if path else None


def _ncx_toc(archive: SafeZip, path: str, limits: Limits) -> list[TocEntry]:
    root = archive.read_xml(path)
    base = posixpath.dirname(path)
    nav_map = next((e for e in root.iter() if local(e.tag) == "navMap"), None)
    if nav_map is None:
        return []
    entries: list[TocEntry] = []

    def walk(parent: Element, level: int) -> None:
        if level >= limits.max_depth:
            return
        for point in parent:
            if local(point.tag) != "navPoint" or len(entries) >= limits.max_toc_entries:
                continue
            label = next((c for c in point if local(c.tag) == "navLabel"), None)
            content = next((c for c in point if local(c.tag) == "content"), None)
            title = text.clean(text_of(label))
            if title:
                src = content.get("src") if content is not None else None
                entries.append(TocEntry(title=title, level=level, href=_href(base, src)))
            walk(point, level + 1)

    walk(nav_map, 0)
    return entries


def _cover(archive: SafeZip, package: Element, manifest: _Manifest, opf_dir: str) -> Cover | None:
    item = manifest.with_property("cover-image")  # EPUB 3
    source = "opf:cover-image"
    if item is None:  # EPUB 2: <meta name="cover" content="item-id"/>
        for element in package.iter():
            if local(element.tag) == "meta" and element.get("name") == "cover":
                item = manifest.by_id.get(element.get("content", ""))
                if item is None:  # some books put the href there instead
                    wanted = resolve_href(opf_dir, element.get("content", ""))
                    item = next((i for i in manifest.by_id.values() if i["path"] == wanted), None)
                source = "opf:meta-cover"
                break
    if item is None:  # Guessing: an image whose id or file name says cover
        for candidate in manifest.by_id.values():
            haystack = (candidate.get("id", "") + " " + candidate["path"]).lower()
            if "cover" in haystack and candidate.get("media-type", "") in IMAGE_TYPES:
                item, source = candidate, "opf:guessed"
                break
    if item is None:  # EPUB 2 guide: the cover page, then its first image
        for element in package.iter():
            if local(element.tag) == "reference" and element.get("type") == "cover":
                page = resolve_href(opf_dir, element.get("href", ""))
                found = archive.find(page) if page else None
                if found:
                    item = _image_in_page(archive, found)
                    source = "opf:guide-cover"
                break
    if item is None:
        return None
    path = archive.find(item["path"])
    if path is None:
        return None
    media_type = item.get("media-type") or mimetypes.guess_type(path)[0] or ""
    if not media_type.startswith("image/"):
        page_image = _image_in_page(archive, path)
        if page_image is None:
            return None
        path = archive.find(page_image["path"]) or ""
        if not path:
            return None
        media_type = page_image["media-type"]
    return Cover(data=archive.read(path), media_type=media_type, source=source)


def _image_in_page(archive: SafeZip, page: str) -> dict[str, str] | None:
    """The first image referenced by an XHTML page. A regex, because cover pages are often not
    well-formed XML."""
    markup = archive.read(page, 1024 * 1024).decode("utf-8", "replace")
    match = re.search(
        r"<(?:\w+:)?(?:img|image)\b[^>]*?\b(?:src|xlink:href|href)\s*=\s*[\"']([^\"']+)",
        markup,
        re.IGNORECASE,
    )
    if not match:
        return None
    path = resolve_href(posixpath.dirname(page), match.group(1))
    if path is None:
        return None
    media_type = mimetypes.guess_type(path)[0] or "image/jpeg"
    return {"path": path, "media-type": media_type}


def extract_epub(
    out: Extracted, fh: IO[bytes], limits: Limits, budget: Budget, deadline: Deadline
) -> None:
    archive = SafeZip(fh, limits, budget, deadline)
    if archive.skipped:
        out.warn(f"ignored {len(archive.skipped)} archive entries with unsafe names")
    first = archive.first_name()
    if first != "mimetype":
        out.warn("EPUB does not start with its mimetype entry")
    opf = _opf_path(archive)
    opf_dir = posixpath.dirname(opf)
    package = archive.read_xml(opf)
    version = package.get("version", "")
    manifest = _Manifest(package, opf_dir)
    _metadata(out, package)
    out.media_overlays = any("media-overlay" in i for i in manifest.by_id.values())

    toc: list[TocEntry] = []
    nav = manifest.with_property("nav")
    spine = next((e for e in package if local(e.tag) == "spine"), None)
    ncx_id = spine.get("toc") if spine is not None else None
    ncx = manifest.by_id.get(ncx_id or "") or next(
        (i for i in manifest.by_id.values() if i.get("media-type") == "application/x-dtbncx+xml"),
        None,
    )
    for kind, item in (("nav", nav), ("ncx", ncx)):
        if toc or item is None:
            continue
        path = archive.find(item["path"])
        if path is None:
            out.warn(f"EPUB {kind} table of contents is missing")
            continue
        try:
            toc = (
                _nav_toc(archive, path, limits)
                if kind == "nav"
                else _ncx_toc(archive, path, limits)
            )
            if toc:
                out.sources["toc"] = _source(kind)
        except ExtractionError as exc:
            out.warn(f"EPUB {kind}: {exc}")
    out.toc = toc
    if version.startswith("3") and nav is None:
        out.warn("EPUB 3 without a navigation document")

    try:
        cover = _cover(archive, package, manifest, opf_dir)
    except ExtractionError as exc:
        out.warn(f"EPUB cover: {exc}")
        cover = None
    if cover is not None:
        out.cover = cover
        out.sources["cover"] = _source(cover.source)


def _source(name: str) -> FieldSource:
    return FieldSource(source=name, confidence=HIGH)
