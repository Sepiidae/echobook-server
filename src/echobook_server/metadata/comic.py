"""Comic archives (CBZ, CBR, CB7): page images, the cover, and ComicInfo.xml when present."""

import mimetypes
from pathlib import Path
from typing import IO, Protocol
from xml.etree.ElementTree import Element

from . import text
from .archive_tool import ToolArchive, find_tool
from .detect import IMAGE_EXTENSIONS
from .model import Confidence, Cover, Extracted, FieldSource, Format, Person, TocEntry
from .safety import Budget, Deadline, ExtractionError, Limits, SafeZip, local, text_of

SOURCE = "comicinfo"
HIGH = Confidence.EMBEDDED
_ROLES = {
    "Penciller": "art",
    "Inker": "ink",
    "Colorist": "clr",
    "Letterer": "ltr",
    "CoverArtist": "cov",
    "Editor": "edt",
    "Translator": "trl",
}


class Archive(Protocol):
    skipped: list[str]

    @property
    def names(self) -> list[str]: ...

    def read(self, name: str, max_bytes: int | None = None) -> bytes: ...

    def read_xml(self, name: str) -> Element: ...


def _pages(archive: Archive) -> list[str]:
    pages = [
        n
        for n in archive.names
        if n.lower().endswith(IMAGE_EXTENSIONS)
        and not any(part.startswith(".") or part == "__MACOSX" for part in n.split("/"))
    ]
    return sorted(pages, key=text.natural_key)


def _comicinfo(out: Extracted, root: Element) -> list[tuple[int, str, str]]:
    """Apply ComicInfo fields; returns (page index, type, bookmark) for each <Page>."""
    fields: dict[str, str] = {}
    pages: list[tuple[int, str, str]] = []
    for element in root:
        name = local(element.tag)
        if name == "Pages":
            for page in element:
                index = text.number(page.get("Image"))
                if index is not None:
                    pages.append((int(index), page.get("Type", ""), page.get("Bookmark", "")))
        else:
            value = text.clean(text_of(element))
            if value:
                fields[name] = value

    out.offer("series", fields.get("Series"), SOURCE, HIGH)
    index = text.number(fields.get("Number")) or text.number(fields.get("Volume"))
    if fields.get("Series"):
        out.offer("series_index", index, SOURCE, HIGH)
    title = fields.get("Title")
    if title:
        out.offer("title", title, SOURCE, HIGH)
    elif fields.get("Series"):
        number = fields.get("Number")
        derived = f"{fields['Series']} #{number}" if number else fields["Series"]
        out.offer("title", derived, SOURCE, Confidence.DERIVED)
    out.offer(
        "authors",
        [text.person(n, "aut") for n in text.split_people(fields.get("Writer", ""))],
        SOURCE,
        HIGH,
    )
    contributors: list[Person] = []
    for field, role in _ROLES.items():
        contributors.extend(text.person(n, role) for n in text.split_people(fields.get(field, "")))
    out.offer("contributors", contributors, SOURCE, HIGH)
    out.offer("publisher", fields.get("Publisher") or fields.get("Imprint"), SOURCE, HIGH)
    out.offer("description", text.strip_html(fields.get("Summary")), SOURCE, HIGH)
    out.offer("language", text.language(fields.get("LanguageISO")), SOURCE, HIGH)
    year = fields.get("Year")
    if year and year.isdigit():
        parts = [year.zfill(4)]
        for key in ("Month", "Day"):
            value = fields.get(key, "")
            if not value.isdigit() or len(parts) < (2 if key == "Day" else 1):
                break
            parts.append(value.zfill(2))
        date, parsed_year = text.date("-".join(parts))
        out.offer("date", date, SOURCE, HIGH)
        out.offer("year", parsed_year, SOURCE, HIGH)
    subjects: list[str] = []
    for key in ("Genre", "Tags"):
        subjects.extend(s.strip() for s in fields.get(key, "").split(",") if s.strip())
    out.offer("subjects", list(dict.fromkeys(subjects)), SOURCE, HIGH)
    gtin = fields.get("GTIN") or fields.get("ISBN")
    found = text.isbn(gtin) if gtin else None
    if found:
        out.offer_identifier("isbn", found, SOURCE, HIGH)
    return pages


def _read_comic(out: Extracted, archive: Archive) -> None:
    if archive.skipped:
        out.warn(f"ignored {len(archive.skipped)} archive entries with unsafe names")
    pages = _pages(archive)
    info_name = min(
        (n for n in archive.names if n.rsplit("/", 1)[-1].lower() == "comicinfo.xml"),
        key=lambda n: n.count("/"),
        default=None,
    )
    page_info: list[tuple[int, str, str]] = []
    if info_name is not None:
        try:
            page_info = _comicinfo(out, archive.read_xml(info_name))
        except ExtractionError as exc:
            out.warn(f"ComicInfo.xml: {exc}")

    if not pages:
        out.warn("comic archive has no page images")
        return
    out.page_count = len(pages)
    out.sources["page_count"] = FieldSource(source="archive", confidence=1.0)

    toc = [
        TocEntry(title=bookmark, page=index + 1)
        for index, _type, bookmark in page_info
        if bookmark and 0 <= index < len(pages)
    ]
    if toc:
        out.toc = toc
        out.sources["toc"] = FieldSource(source=SOURCE, confidence=HIGH)

    cover_index = next(
        (i for i, kind, _ in page_info if kind == "FrontCover" and 0 <= i < len(pages)), 0
    )
    cover_page = pages[cover_index]
    try:
        data = archive.read(cover_page)
    except ExtractionError as exc:
        out.warn(f"comic cover: {exc}")
        return
    media_type = mimetypes.guess_type(cover_page)[0] or "application/octet-stream"
    source = "comicinfo:front-cover" if cover_index else "archive:first-page"
    out.cover = Cover(data=data, media_type=media_type, source=source)
    out.sources["cover"] = FieldSource(source=source, confidence=HIGH)


def extract_cbz(
    out: Extracted, fh: IO[bytes], limits: Limits, budget: Budget, deadline: Deadline
) -> None:
    _read_comic(out, SafeZip(fh, limits, budget, deadline))


def extract_tool_archive(
    out: Extracted, path: Path, limits: Limits, budget: Budget, deadline: Deadline
) -> None:
    tool = find_tool()
    if tool is None:
        kind = "RAR" if out.format == Format.CBR else "7z"
        out.warn(f"{kind} archives need bsdtar (libarchive) or 7-Zip installed; contents not read")
        return
    _read_comic(out, ToolArchive(path, tool, limits, budget, deadline))
