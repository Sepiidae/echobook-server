"""The result of extraction: metadata proposed for review, with where each field came from."""

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Format(StrEnum):
    EPUB = "epub"
    PDF = "pdf"
    CBZ = "cbz"
    CBR = "cbr"
    CB7 = "cb7"
    M4B = "m4b"
    M4A = "m4a"
    MP3 = "mp3"
    FLAC = "flac"
    OGG = "ogg"
    OPUS = "opus"
    MOBI = "mobi"
    UNKNOWN = "unknown"


MEDIA_TYPES: dict[Format, str] = {
    Format.EPUB: "application/epub+zip",
    Format.PDF: "application/pdf",
    Format.CBZ: "application/vnd.comicbook+zip",
    Format.CBR: "application/vnd.comicbook-rar",
    Format.CB7: "application/x-cb7",
    Format.M4B: "audio/mp4",
    Format.M4A: "audio/mp4",
    Format.MP3: "audio/mpeg",
    Format.FLAC: "audio/flac",
    Format.OGG: "audio/ogg",
    Format.OPUS: "audio/ogg; codecs=opus",
    Format.MOBI: "application/x-mobipocket-ebook",
    Format.UNKNOWN: "application/octet-stream",
}

AUDIO_FORMATS = frozenset(
    {Format.M4B, Format.M4A, Format.MP3, Format.FLAC, Format.OGG, Format.OPUS}
)
COMIC_FORMATS = frozenset({Format.CBZ, Format.CBR, Format.CB7})


class Confidence:
    """Conventional confidence scores, so sources compare consistently."""

    EMBEDDED = 0.9  # structured metadata written for the purpose (OPF, ComicInfo, tags)
    EMBEDDED_WEAK = 0.7  # structured but often wrong (PDF info dictionary)
    DERIVED = 0.6  # inferred from a related field (title from album, narrator from composer)
    FILENAME = 0.35  # guessed from the file or folder name


class FieldSource(BaseModel):
    source: str
    confidence: float


class Person(BaseModel):
    name: str
    sort_name: str
    role: str | None = None


class Chapter(BaseModel):
    title: str
    start: float  # seconds
    end: float | None = None


class TocEntry(BaseModel):
    title: str
    level: int = 0  # 0 is top level
    href: str | None = None  # EPUB: path inside the book, with any #fragment
    page: int | None = None  # PDF: 1-based page number
    start: float | None = None  # audio: seconds


class Cover(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")

    data: bytes
    media_type: str
    source: str


class Extracted(BaseModel):
    """Proposed metadata. Fields are empty when nothing was found; `sources` says, per field
    name, where the value came from and how far to trust it."""

    model_config = ConfigDict(ser_json_bytes="base64", val_json_bytes="base64")

    format: Format = Format.UNKNOWN
    media_type: str = MEDIA_TYPES[Format.UNKNOWN]

    title: str | None = None
    subtitle: str | None = None
    authors: list[Person] = Field(default_factory=list)
    narrators: list[Person] = Field(default_factory=list)
    contributors: list[Person] = Field(default_factory=list)
    series: str | None = None
    series_index: float | None = None
    language: str | None = None
    publisher: str | None = None
    date: str | None = None  # YYYY, YYYY-MM or YYYY-MM-DD
    year: int | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)  # isbn, asin, uuid, ...
    description: str | None = None
    subjects: list[str] = Field(default_factory=list)

    duration: float | None = None  # seconds, audio only
    chapters: list[Chapter] = Field(default_factory=list)
    page_count: int | None = None  # PDF and comics
    toc: list[TocEntry] = Field(default_factory=list)
    cover: Cover | None = None
    media_overlays: bool = False  # EPUB 3 Media Overlays (exact read-along sync)

    sources: dict[str, FieldSource] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    def offer(self, field: str, value: Any, source: str, confidence: float) -> bool:
        """Set `field` to `value` unless it is empty or a more trusted source already set it.
        Returns whether the value was taken."""
        if value is None or value == "" or value == [] or value == {}:
            return False
        current = self.sources.get(field)
        if current is not None and current.confidence >= confidence:
            return False
        setattr(self, field, value)
        self.sources[field] = FieldSource(source=source, confidence=confidence)
        return True

    def offer_identifier(self, scheme: str, value: str, source: str, confidence: float) -> None:
        """Identifiers are merged per scheme, the first value for a scheme wins."""
        if not value or scheme in self.identifiers:
            return
        self.identifiers[scheme] = value
        self.sources.setdefault(
            f"identifiers.{scheme}", FieldSource(source=source, confidence=confidence)
        )

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)
