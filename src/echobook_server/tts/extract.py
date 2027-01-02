"""Text and chapters out of an ebook, for audiobook generation.

EPUB: the spine documents in reading order, cut into chapters where the table of contents (nav
or NCX, any level) points; without a table of contents each spine document is a chapter, named
after its first heading. PDF: the outline's entries (by page); without an outline, lines that
look like chapter headings ("Chapter 12", "CHAPTER XII", "Part Two"); failing that, groups of
pages. Everything runs under the metadata extractors' limits (zip bombs, XML entities, time).

Chapters the listener probably doesn't want (contents, copyright, index...) and empty ones are
marked ``include=False``, so the review screen can show them unticked.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import IO, Literal

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from ..metadata import text as meta_text
from ..metadata.epub import _Manifest, _nav_toc, _ncx_toc, _opf_path
from ..metadata.model import TocEntry
from ..metadata.safety import Budget, Deadline, ExtractionError, Limits, SafeZip, local
from .text import Chapter, normalize

Detection = Literal["toc", "spine", "outline", "headings", "pages"]
SUPPORTED = ("epub", "pdf")
PAGES_PER_CHAPTER = 10
MAX_TEXT_CHARS = 20_000_000  # a very long book is ~5M characters
_SKIP_TITLES = re.compile(
    r"^\s*(table of contents|contents|copyright|copyright page|index|also by .*|"
    r"other books by .*|about the publisher|cover|title page|half title|imprint|colophon)\s*$",
    re.IGNORECASE,
)
_HEADING_LINE = re.compile(
    r"^\s*(chapter|part|book|prologue|epilogue|kapitel|chapitre|cap[ií]tulo)\b[^\n]{0,60}$",
    re.IGNORECASE,
)
_BLOCKS = frozenset(
    {
        "p", "div", "section", "article", "aside", "header", "footer", "blockquote", "li", "ul",
        "ol", "dl", "dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "pre", "br",
        "hr", "figure", "figcaption", "body", "nav",
    }
)  # fmt: skip
_SKIP = frozenset({"head", "script", "style", "title", "svg", "math", "rt", "rp"})
_HEADINGS = ("h1", "h2", "h3")


class UnsupportedBook(Exception):
    """The file's format can't be read aloud (yet), or it holds no text."""


@dataclass
class DetectedChapter:
    title: str
    text: str
    href: str | None = None
    include: bool = True

    def as_chapter(self, title: str | None = None) -> Chapter:
        return Chapter(title=self.title if title is None else title, text=self.text, href=self.href)


@dataclass
class Detected:
    format: str
    method: Detection
    chapters: list[DetectedChapter] = field(default_factory=list)


# -- HTML to text ------------------------------------------------------------------------------


class _TextParser(HTMLParser):
    """Body text of an XHTML document with paragraph breaks, the offset of every element id, and
    the first heading."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.length = 0
        self.ids: dict[str, int] = {}
        self._skip = 0
        self._heading: list[str] | None = None
        self.heading = ""

    def _add(self, value: str) -> None:
        self.parts.append(value)
        self.length += len(value)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower().rsplit(":", 1)[-1]
        for key, value in attrs:
            if key in ("id", "name") and value and value not in self.ids:
                self.ids[value] = self.length
        if name in _SKIP:
            self._skip += 1
        elif name in _BLOCKS:
            self._add("\n\n")
        if name in _HEADINGS and not self.heading and self._heading is None:
            self._heading = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        name = tag.lower().rsplit(":", 1)[-1]
        if name in _SKIP:
            self._skip -= 1

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower().rsplit(":", 1)[-1]
        if name in _SKIP:
            self._skip = max(0, self._skip - 1)
        elif name in _BLOCKS:
            self._add("\n\n")
        if name in _HEADINGS and self._heading is not None:
            self.heading = " ".join("".join(self._heading).split())
            self._heading = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self._add(data)
        if self._heading is not None:
            self._heading.append(data)

    @property
    def text(self) -> str:
        return "".join(self.parts)


def html_text(data: bytes) -> _TextParser:
    parser = _TextParser()
    parser.feed(data.decode("utf-8", "replace"))
    parser.close()
    return parser


# -- EPUB --------------------------------------------------------------------------------------


def _spine(package: object, manifest: _Manifest) -> list[str]:
    paths: list[str] = []
    spine = next((e for e in package if local(e.tag) == "spine"), None)  # type: ignore[attr-defined]
    if spine is None:
        return paths
    for ref in spine:
        if local(ref.tag) != "itemref" or ref.get("linear", "yes") == "no":
            continue
        item = manifest.by_id.get(ref.get("idref", ""))
        if item is None or "html" not in item.get("media-type", ""):
            continue
        paths.append(item["path"])
    return paths


def _epub(fh: IO[bytes], limits: Limits) -> Detected:
    deadline = Deadline(limits.timeout)
    archive = SafeZip(fh, limits, Budget(limits), deadline)
    opf = _opf_path(archive)
    package = archive.read_xml(opf)
    manifest = _Manifest(package, posixpath.dirname(opf))
    spine = _spine(package, manifest)
    docs: dict[str, _TextParser] = {}
    total = 0
    for path in spine:
        found = archive.find(path)
        if found is None:
            continue
        parsed = html_text(archive.read(found))
        total += parsed.length
        if total > MAX_TEXT_CHARS:
            raise ExtractionError("the book has too much text to read aloud")
        docs[path] = parsed
    order = [p for p in spine if p in docs]

    toc: list[TocEntry] = []
    nav = manifest.with_property("nav")
    ncx = next(
        (i for i in manifest.by_id.values() if i.get("media-type") == "application/x-dtbncx+xml"),
        None,
    )
    for kind, item in (("nav", nav), ("ncx", ncx)):
        if toc or item is None:
            continue
        found = archive.find(item["path"])
        if found is None:
            continue
        try:
            toc = (_nav_toc if kind == "nav" else _ncx_toc)(archive, found, limits)
        except ExtractionError:
            toc = []

    # Where each TOC entry starts: (spine position, offset in that document).
    starts: dict[tuple[int, int], tuple[str, str]] = {}
    for entry in toc:
        if not entry.href:
            continue
        path, _, fragment = entry.href.partition("#")
        if path not in order:
            continue
        offset = docs[path].ids.get(fragment, 0) if fragment else 0
        starts.setdefault((order.index(path), offset), (entry.title, entry.href))
    if len(starts) >= 2 or (starts and len(order) == 1):
        return Detected("epub", "toc", _cut(order, docs, sorted(starts.items())))
    chapters = []
    for path in order:
        doc = docs[path]
        chapters.append(DetectedChapter(doc.heading, normalize(doc.text), path))
    return Detected("epub", "spine", chapters)


def _cut(
    order: list[str],
    docs: dict[str, _TextParser],
    starts: list[tuple[tuple[int, int], tuple[str, str]]],
) -> list[DetectedChapter]:
    chapters: list[DetectedChapter] = []
    first = starts[0][0]
    if first != (0, 0):  # text before the first entry (title page, dedication...)
        chapters.append(DetectedChapter("", _span(order, docs, (0, 0), first), order[0]))
    for i, ((position, (title, href))) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else (len(order), 0)
        chapters.append(DetectedChapter(title, _span(order, docs, position, end), href))
    return chapters


def _span(
    order: list[str], docs: dict[str, _TextParser], start: tuple[int, int], end: tuple[int, int]
) -> str:
    pieces: list[str] = []
    for index in range(start[0], min(end[0], len(order) - 1) + 1):
        text = docs[order[index]].text
        a = start[1] if index == start[0] else 0
        b = end[1] if index == end[0] else len(text)
        pieces.append(text[a:b])
    return normalize("\n\n".join(pieces))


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
