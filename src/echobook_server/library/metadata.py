"""Book metadata as people review and edit it: the proposal an ingest item carries, and what a
book's rows and `metadata.opf` hold."""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ..metadata import Extracted, text

RoleName = Literal["author", "narrator", "editor", "illustrator", "translator"]
# MARC relator codes, as EPUB and Calibre write them.
MARC = {
    "author": "aut",
    "narrator": "nrt",
    "editor": "edt",
    "illustrator": "ill",
    "translator": "trl",
}
FROM_MARC: dict[str, RoleName] = {
    "aut": "author",
    "nrt": "narrator",
    "edt": "editor",
    "ill": "illustrator",
    "art": "illustrator",
    "trl": "translator",
}


# Characters XML 1.0 can't hold and PostgreSQL text can't store (NUL). Tabs and newlines stay.
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]")


def scrub(value: Any) -> Any:
    """Drop control characters from every string in a value (strings, lists, dicts), so
    metadata from untrusted files can go into the database and into XML."""
    if isinstance(value, str):
        return CONTROL.sub("", value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub(v) for v in value)
    if isinstance(value, dict):
        return {scrub(k): scrub(v) for k, v in value.items()}
    return value


def _clean(value: str | None, limit: int) -> str | None:
    cleaned = text.clean(value)
    return cleaned[:limit] if cleaned else None


class Contributor(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    sort_name: str | None = Field(default=None, max_length=255)  # "Le Guin, Ursula K."
    role: RoleName = "author"

    @field_validator("*", mode="before")
    @classmethod
    def _scrub(cls, value: Any) -> Any:
        return scrub(value)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        cleaned = text.clean(value)
        if not cleaned:
            raise ValueError("a name can't be blank")
        return cleaned


class BookMetadata(BaseModel):
    """Everything a reviewer can set. `contributors` lists every person in order, each with a
    role; the first authors lead."""

    title: str = Field(default="", max_length=512)
    subtitle: str | None = Field(default=None, max_length=512)
    sort_title: str | None = Field(default=None, max_length=512)  # default: the title
    contributors: list[Contributor] = Field(default_factory=list, max_length=100)
    series: str | None = Field(default=None, max_length=255)
    series_index: float | None = Field(default=None, ge=0, le=100_000)
    language: str | None = Field(default=None, max_length=35)
    publisher: str | None = Field(default=None, max_length=255)
    published: str | None = Field(default=None, max_length=10)  # YYYY, YYYY-MM or YYYY-MM-DD
    description: str | None = Field(default=None, max_length=20_000)
    identifiers: dict[str, str] = Field(default_factory=dict, max_length=20)  # isbn, asin, ...
    subjects: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("*", mode="before")
    @classmethod
    def _scrub(cls, value: Any) -> Any:
        return scrub(value)

    @field_validator("published")
    @classmethod
    def _date(cls, value: str | None) -> str | None:
        if not value:
            return None
        parsed, _ = text.date(value)
        if parsed is None:
            raise ValueError("use YYYY, YYYY-MM or YYYY-MM-DD")
        return parsed

    @field_validator("identifiers")
    @classmethod
    def _identifiers(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for scheme, raw in value.items():
            key = scheme.strip().lower()[:32]
            item = (raw or "").strip()[:128]
            if key and item:
                out[key] = item
        return out

    @field_validator("subjects")
    @classmethod
    def _subjects(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for raw in value:
            item = _clean(raw, 255)
            if item and item not in out:
                out.append(item)
        return out

    def people(self, role: RoleName) -> list[Contributor]:
        return [c for c in self.contributors if c.role == role]

    def display_title(self) -> str:
        return self.title.strip() or "Untitled"

    def template_values(self) -> dict[str, str | int | None]:
        """The inputs of a repo's path template (services.repos.render_path)."""
        authors = self.people("author")
        first = authors[0] if authors else None
        year = None
        if self.published:
            year = int(self.published[:4])
        return {
            "author": first.name if first else "Unknown",
            "author_sort": (first.sort_name or text.sort_name(first.name)) if first else "Unknown",
            "series": self.series,
            "series_index": int(self.series_index) if self.series_index is not None else None,
            "title": self.display_title(),
            "year": year,
            "language": self.language,
        }


def from_extracted(found: Extracted, fallback_title: str) -> BookMetadata:
    """The proposal for an extraction, trimmed to what the library keeps."""
    people: list[Contributor] = []
    seen: set[tuple[str, str]] = set()

    def add(name: str, sort_name: str | None, role: RoleName) -> None:
        cleaned = _clean(name, 255)
        if cleaned and (cleaned.casefold(), role) not in seen:
            seen.add((cleaned.casefold(), role))
            people.append(Contributor(name=cleaned, sort_name=_clean(sort_name, 255), role=role))

    for person in found.authors:
        add(person.name, person.sort_name, "author")
    for person in found.narrators:
        add(person.name, person.sort_name, "narrator")
    for person in found.contributors:
        role = FROM_MARC.get((person.role or "").lower())
        if role is not None:
            add(person.name, person.sort_name, role)
    published, _ = text.date(found.date) if found.date else (None, None)
    return BookMetadata(
        title=_clean(found.title, 512) or fallback_title[:512] or "Untitled",
        subtitle=_clean(found.subtitle, 512),
        contributors=people[:100],
        series=_clean(found.series, 255),
        series_index=found.series_index
        if found.series_index is not None and 0 <= found.series_index <= 100_000
        else None,
        language=_clean(found.language, 35),
        publisher=_clean(found.publisher, 255),
        published=published,
        description=(found.description or "")[:20_000] or None,
        identifiers={k: v for k, v in list(found.identifiers.items())[:20]},
        subjects=found.subjects[:100],
    )
