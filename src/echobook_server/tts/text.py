"""Chapter input and text preparation: whitespace normalisation and chunking.

Chunks never cross the provider's input limit and break at paragraph or sentence boundaries where
they can (then at clauses, then at spaces, then anywhere, for text such as CJK without spaces).
Each chunk keeps the character offsets of the text it came from, so read-along can map audio time
back to the book.

Offsets are into ``Chapter.source_text``: the ``text`` as given, or the ``paragraphs`` joined with a
blank line. They are Python string indices (Unicode code points).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal

DEFAULT_MAX_CHARS = 4096

_PARAGRAPH_BREAK = re.compile(r"\n[ \t\r\f\v\u00a0\u2028\u2029]*\n\s*|[\u2029]\s*")
_WHITESPACE = re.compile(r"\s+")
# End of a sentence: terminal punctuation, optional closing quotes or brackets, then whitespace.
# CJK full stops end a sentence without any space after them.
_SENTENCE_END = re.compile(
    r"(?:[.!?\u2026\u203c\u2047-\u2049]+[\"'\u2019\u201d\u00bb)\]]*(?=\s))"
    r"|(?:[\u3002\uff01\uff1f\uff0e\u0964\u06d4][\u300d\u300f\uff09\u3011\"'\u2019\u201d]*)"
)
# Inside a sentence that is too long: after a comma, semicolon, colon or dash.
_CLAUSE_END = re.compile(r"(?:[,;:\u2013\u2014](?=\s))|[\u3001\uff0c\uff1b\uff1a]")


@dataclass(frozen=True)
class Chapter:
    """One chapter of a book, as the text extractor hands it over.

    Give either ``text`` (paragraphs separated by blank lines) or ``paragraphs``. ``href`` is an
    optional pointer to where the text lives in the ebook (an EPUB spine item, say); the engine
    copies it into the alignment so read-along can find the text again.
    """

    title: str = ""
    text: str = ""
    paragraphs: Sequence[str] = ()
    href: str | None = None

    def __post_init__(self) -> None:
        if self.text and self.paragraphs:
            raise ValueError("give a chapter either text or paragraphs, not both")

    @property
    def source_text(self) -> str:
        """The text that alignment offsets point into."""
        if self.paragraphs:
            return "\n\n".join(self.paragraphs)
        return self.text


@dataclass(frozen=True)
class Chunk:
    """A piece of text sent to the provider in one request.

    ``kind`` is ``"title"`` for the spoken chapter title (offsets then point into the title) and
    ``"text"`` for body text (offsets into ``Chapter.source_text``). ``text`` is what is sent:
    whitespace collapsed, paragraphs separated by a blank line.
    """

    text: str
    start: int
    end: int
    kind: Literal["title", "text"] = "text"


@dataclass(frozen=True)
class PreparedChapter:
    index: int
    chapter: Chapter
    chunks: tuple[Chunk, ...] = field(default_factory=tuple)

    @property
    def characters(self) -> int:
        return sum(len(c.text) for c in self.chunks)

    @property
    def is_empty(self) -> bool:
        return not self.chunks


def normalize(text: str) -> str:
    """Collapse whitespace inside paragraphs to single spaces; separate paragraphs with a blank
    line; drop leading and trailing whitespace."""
    paragraphs = (_WHITESPACE.sub(" ", p).strip() for p in _PARAGRAPH_BREAK.split(text))
    return "\n\n".join(p for p in paragraphs if p)


def _paragraph_spans(text: str) -> Iterator[tuple[int, int]]:
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        yield from _strip_span(text, start, match.start())
        start = match.end()
    yield from _strip_span(text, start, len(text))


def _strip_span(text: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start < end:
        yield start, end


def _split_at(pattern: re.Pattern[str], text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split ``text[start:end]`` after each match of ``pattern``; spans are whitespace-stripped."""
    spans: list[tuple[int, int]] = []
    piece_start = start
    for match in pattern.finditer(text, start, end):
        spans.extend(_strip_span(text, piece_start, match.end()))
        piece_start = match.end()
    spans.extend(_strip_span(text, piece_start, end))
    return spans


def _norm_len(text: str, start: int, end: int) -> int:
    return len(_WHITESPACE.sub(" ", text[start:end]))


def _fit(text: str, start: int, end: int, limit: int) -> list[tuple[int, int]]:
    """Break one sentence that is longer than ``limit`` into pieces that fit."""
    if _norm_len(text, start, end) <= limit:
        return [(start, end)]
    for pattern in (_CLAUSE_END, _WHITESPACE):
        pieces = _split_at(pattern, text, start, end)
        if len(pieces) > 1:
            return [span for a, b in pieces for span in _fit(text, a, b, limit)]
    # No spaces or punctuation left to break at (CJK, a very long word): cut by length.
    spans: list[tuple[int, int]] = []
    while start < end:
        cut = min(end, start + limit)
        # Don't cut between a base character and the combining marks that follow it.
        while start + 1 < cut < end and _is_combining(text[cut]):
            cut -= 1
        spans.append((start, cut))
        start = cut
    return spans


def _is_combining(char: str) -> bool:
    return unicodedata.combining(char) != 0 or 0xFE00 <= ord(char) <= 0xFE0F or char == "\u200d"


def split_into_chunks(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> list[Chunk]:
    """Split text into chunks of at most ``max_chars`` (after normalisation) at the best
    available boundary. Empty or whitespace-only text gives no chunks."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    # Units: sentences (split further when too long), each tagged with whether it starts a
    # paragraph, so the joined text keeps the paragraph breaks.
    units: list[tuple[int, int, bool]] = []
    for p_start, p_end in _paragraph_spans(text):
        first = True
        for s_start, s_end in _split_at(_SENTENCE_END, text, p_start, p_end):
            for a, b in _fit(text, s_start, s_end, max_chars):
                units.append((a, b, first))
                first = False

    chunks: list[Chunk] = []
    parts: list[str] = []
    chunk_start = chunk_end = 0
    length = 0
    for start, end, new_paragraph in units:
        piece = _WHITESPACE.sub(" ", text[start:end])
        # Keep the source's spacing: a space only where the source had whitespace (none between
        # CJK sentences, or between the pieces of a word cut by length).
        separator = "\n\n" if new_paragraph else (" " if start > chunk_end else "")
        if parts and length + len(separator) + len(piece) > max_chars:
            chunks.append(Chunk("".join(parts), chunk_start, chunk_end))
            parts = []
        if not parts:
            parts = [piece]
            chunk_start = start
            length = len(piece)
        else:
            parts += [separator, piece]
            length += len(separator) + len(piece)
        chunk_end = end
    if parts:
        chunks.append(Chunk("".join(parts), chunk_start, chunk_end))
    return chunks


def prepare_chapter(
    index: int, chapter: Chapter, *, max_chars: int = DEFAULT_MAX_CHARS, read_title: bool = True
) -> PreparedChapter:
    """Chunk a chapter, optionally with its title spoken first as a chunk of its own."""
    chunks: list[Chunk] = []
    if read_title and chapter.title.strip():
        chunks += [
            Chunk(c.text, c.start, c.end, kind="title")
            for c in split_into_chunks(chapter.title, max_chars)
        ]
    chunks += split_into_chunks(chapter.source_text, max_chars)
    return PreparedChapter(index=index, chapter=chapter, chunks=tuple(chunks))
