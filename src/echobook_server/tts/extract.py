"""Text and chapters out of an ebook, for audiobook generation.

EPUB: the spine items in reading order, each read as the clients read it
(`readalong.text.spine_text`), cut into chapters where the table of contents (nav or NCX, any
level) points; without a table of contents each spine item is a chapter, named after its first
heading. A chapter remembers which spine items, and which character range of each, it was made
from (`Piece`), so the read-along alignment can point into the spine items' own text. PDF: the
outline's entries (by page); without an outline, lines that look like chapter headings
("Chapter 12", "CHAPTER XII", "Part Two"); failing that, groups of pages. Everything runs under
the metadata extractors' limits (zip bombs, XML entities, time).

Chapters the listener probably doesn't want (contents, copyright, index...) and empty ones are
marked ``include=False``, so the review screen can show them unticked.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ..metadata import text as meta_text
from ..metadata.epub import _Manifest, _nav_toc, _ncx_toc
from ..metadata.model import TocEntry
from ..metadata.safety import Budget, Deadline, ExtractionError, Limits, SafeZip
from ..readalong.package import Package, read_package
from ..readalong.text import SpineText, spine_text
from .text import Chapter, normalize

Detection = Literal["toc", "spine", "outline", "headings", "pages"]
SUPPORTED = ("epub", "pdf")
PAGES_PER_CHAPTER = 10
MAX_TEXT_CHARS = 20_000_000  # a very long book is ~5M characters
PIECE_SEPARATOR = "\n\n"  # between a chapter's pieces in its text
_SKIP_TITLES = re.compile(
    r"^\s*(table of contents|contents|copyright|copyright page|index|also by .*|"
    r"other books by .*|about the publisher|cover|title page|half title|imprint|colophon)\s*$",
    re.IGNORECASE,
)
_HEADING_LINE = re.compile(
    r"^\s*(chapter|part|book|prologue|epilogue|kapitel|chapitre|cap[ií]tulo)\b[^\n]{0,60}$",
    re.IGNORECASE,
)


class UnsupportedBook(Exception):
    """The file's format can't be read aloud (yet), or it holds no text."""


@dataclass(frozen=True)
class Piece:
    """Part of a chapter: characters ``start``..``end`` of spine item ``spine`` (its index in the
    package's spine, as the read-along builder counts), whose plain text is ``length`` long."""

    spine: int
    href: str
    start: int
    end: int
    length: int

    def to_json(self) -> dict[str, Any]:
        return {
            "spine": self.spine,
            "href": self.href,
            "start": self.start,
            "end": self.end,
            "length": self.length,
        }


@dataclass
class DetectedChapter:
    title: str
    text: str
    href: str | None = None
    include: bool = True
    # EPUB: where the text came from. The text is the pieces' text joined by PIECE_SEPARATOR.
    pieces: list[Piece] = field(default_factory=list)

    def as_chapter(self, title: str | None = None) -> Chapter:
        return Chapter(title=self.title if title is None else title, text=self.text, href=self.href)


@dataclass
class Detected:
    format: str
    method: Detection
    chapters: list[DetectedChapter] = field(default_factory=list)


# -- EPUB --------------------------------------------------------------------------------------


def _epub(fh: IO[bytes], limits: Limits) -> Detected:
    deadline = Deadline(limits.timeout)
    archive = SafeZip(fh, limits, Budget(limits), deadline)
    package = read_package(archive)
    docs: dict[int, SpineText] = {}
    total = 0
    for index, item in enumerate(package.spine):
        media_type = package.media_types().get(item.href, "")
        if not item.linear or "html" not in media_type:
            continue
        found = archive.find(item.href)
        if found is None:
            continue
        parsed = spine_text(archive.read(found))
        total += len(parsed.text)
        if total > MAX_TEXT_CHARS:
            raise ExtractionError("the book has too much text to read aloud")
        docs[index] = parsed
    order = sorted(docs)

    toc = _toc(archive, package, limits)
    # Where each TOC entry starts: (spine index, offset in that item's text).
    starts: dict[tuple[int, int], tuple[str, str]] = {}
    for entry in toc:
        if not entry.href:
            continue
        path, _, fragment = entry.href.partition("#")
        spine = package.spine_index(path)
        if spine is None or spine not in docs:
            continue
        offset = docs[spine].ids.get(fragment, 0) if fragment else 0
        starts.setdefault((spine, offset), (entry.title, entry.href))
    if len(starts) >= 2 or (starts and len(order) == 1):
        chapters = _cut(package, order, docs, sorted(starts.items()))
        _fill(chapters, docs)
        return Detected("epub", "toc", chapters)
    chapters = []
    for spine in order:
        doc = docs[spine]
        href = package.spine[spine].href
        chapters.append(
            DetectedChapter(
                doc.heading or doc.title, "", href, pieces=[_piece(package, docs, spine, 0, None)]
            )
        )
    _fill(chapters, docs)
    return Detected("epub", "spine", chapters)


def _toc(archive: SafeZip, package: Package, limits: Limits) -> list[TocEntry]:
    manifest = _Manifest.__new__(_Manifest)
    manifest.by_id = package.items
    nav = manifest.with_property("nav")
    ncx = next(
        (i for i in package.items.values() if i.get("media-type") == "application/x-dtbncx+xml"),
        None,
    )
    for kind, item in (("nav", nav), ("ncx", ncx)):
        if item is None:
            continue
        found = archive.find(item["path"])
        if found is None:
            continue
        try:
            toc = (_nav_toc if kind == "nav" else _ncx_toc)(archive, found, limits)
        except ExtractionError:
            continue
        if toc:
            return toc
    return []


def _piece(
    package: Package, docs: dict[int, SpineText], spine: int, start: int, end: int | None
) -> Piece:
    length = len(docs[spine].text)
    return Piece(spine, package.spine[spine].href, start, length if end is None else end, length)


def _cut(
    package: Package,
    order: list[int],
    docs: dict[int, SpineText],
    starts: list[tuple[tuple[int, int], tuple[str, str]]],
) -> list[DetectedChapter]:
    bounds: list[tuple[tuple[int, int], str, str | None]] = []
    first = starts[0][0]
    if first > (order[0], 0):  # text before the first entry (title page, dedication...)
        bounds.append(((order[0], 0), "", package.spine[order[0]].href))
    bounds += [(position, title, href) for position, (title, href) in starts]
    chapters = []
    for i, (start, title, href) in enumerate(bounds):
        end = bounds[i + 1][0] if i + 1 < len(bounds) else (order[-1] + 1, 0)
        pieces = []
        for spine in order:
            if spine < start[0] or spine > end[0] or (spine == end[0] and end[1] == 0):
                continue
            a = start[1] if spine == start[0] else 0
            b = end[1] if spine == end[0] else None
            pieces.append(_piece(package, docs, spine, a, b))
        chapters.append(DetectedChapter(title, "", href, pieces=pieces))
    return chapters


def _fill(chapters: list[DetectedChapter], docs: dict[int, SpineText]) -> None:
    """Set each EPUB chapter's text from its pieces, dropping pieces with no text."""
    for chapter in chapters:
        kept = [p for p in chapter.pieces if docs[p.spine].text[p.start : p.end].strip()]
        chapter.pieces = kept
        chapter.text = PIECE_SEPARATOR.join(docs[p.spine].text[p.start : p.end] for p in kept)


# -- PDF ---------------------------------------------------------------------------------------


def _pdf(fh: IO[bytes], limits: Limits) -> Detected:
    deadline = Deadline(limits.timeout)
    try:
        reader = PdfReader(fh)
        if reader.is_encrypted:
            raise ExtractionError("the PDF is encrypted")
        pages: list[str] = []
        total = 0
        for pdf_page in reader.pages:
            deadline.check()
            content = pdf_page.extract_text() or ""
            total += len(content)
            if total > MAX_TEXT_CHARS:
                raise ExtractionError("the book has too much text to read aloud")
            pages.append(content)
        outline = _outline_starts(reader, limits)
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        raise ExtractionError(f"the PDF can't be read ({exc})") from exc
    if len(outline) >= 2:
        chapters = []
        if outline[0][0] > 0:
            chapters.append(DetectedChapter("", _pages(pages, 0, outline[0][0])))
        for i, (page, title) in enumerate(outline):
            end = outline[i + 1][0] if i + 1 < len(outline) else len(pages)
            chapters.append(DetectedChapter(title, _pages(pages, page, end), f"page={page + 1}"))
        return Detected("pdf", "outline", chapters)
    headings = [
        (i, line.strip())
        for i, content in enumerate(pages)
        for line in content.splitlines()[:5]
        if _HEADING_LINE.match(line)
    ]
    starts: dict[int, str] = {}
    for page, title in headings:
        starts.setdefault(page, title)
    if len(starts) >= 2:
        marks = sorted(starts.items())
        chapters = []
        if marks[0][0] > 0:
            chapters.append(DetectedChapter("", _pages(pages, 0, marks[0][0])))
        for i, (page, title) in enumerate(marks):
            end = marks[i + 1][0] if i + 1 < len(marks) else len(pages)
            chapters.append(DetectedChapter(title, _pages(pages, page, end), f"page={page + 1}"))
        return Detected("pdf", "headings", chapters)
    chapters = [
        DetectedChapter(
            f"Pages {start + 1}-{min(start + PAGES_PER_CHAPTER, len(pages))}",
            _pages(pages, start, start + PAGES_PER_CHAPTER),
            f"page={start + 1}",
        )
        for start in range(0, len(pages), PAGES_PER_CHAPTER)
    ]
    return Detected("pdf", "pages", chapters)


def _outline_starts(reader: PdfReader, limits: Limits) -> list[tuple[int, str]]:
    found: dict[int, str] = {}

    def walk(items: Iterable[object], depth: int) -> None:
        if depth >= limits.max_depth:
            return
        for item in items:
            if isinstance(item, list):
                walk(item, depth + 1)
                continue
            try:
                page = reader.get_destination_page_number(item)  # type: ignore[arg-type]
            except Exception:
                continue
            title = meta_text.clean(getattr(item, "title", None))
            if title and page is not None and page >= 0:
                found.setdefault(page, title)

    try:
        walk(reader.outline, 0)
    except Exception:
        return []
    return sorted(found.items())


def _pages(pages: list[str], start: int, end: int) -> str:
    # PDF text has a line break at the end of every line: paragraphs are lost, so join lines.
    return normalize("\n\n".join(" ".join(p.split()) for p in pages[start:end] if p.strip()))


# -- entry point -------------------------------------------------------------------------------


def detect_chapters(path: Path, fmt: str, limits: Limits | None = None) -> Detected:
    """Chapters of the book at ``path`` (an EPUB or PDF). Blocking: run it in a thread. Raises
    UnsupportedBook for other formats, unreadable files, and books without text."""
    limits = limits or Limits(timeout=120.0)
    if fmt not in SUPPORTED:
        raise UnsupportedBook(f"{fmt.upper()} books can't be read aloud yet (EPUB and PDF can)")
    try:
        with path.open("rb") as fh:
            found = _epub(fh, limits) if fmt == "epub" else _pdf(fh, limits)
    except ExtractionError as exc:
        raise UnsupportedBook(f"the book can't be read: {exc}") from None
    for chapter in found.chapters:
        chapter.include = bool(chapter.text.strip()) and not _SKIP_TITLES.match(chapter.title)
    if not any(c.text.strip() for c in found.chapters):
        raise UnsupportedBook("the book has no text to read aloud (a scanned PDF, say)")
    return found
