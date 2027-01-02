"""From a source's neutral records to what EchoBook keeps: the proposal for a book, the files
worth importing, and a fingerprint of them for re-syncs."""

import hashlib
import posixpath
from typing import Any

from pydantic import ValidationError

from ..ingest.paths import safe_relpath, with_suffix_number
from ..library.metadata import BookMetadata, Contributor, RoleName
from ..metadata import text
from .models import Asset, AssetKind, Book

# The files a book is made of. Supplements (a PDF booklet) are left out: ingest would take one
# for the book itself. Covers come separately.
IMPORTED_KINDS = frozenset(
    {AssetKind.EBOOK, AssetKind.AUDIO, AssetKind.COMIC, AssetKind.READ_ALONG}
)
ROLES: dict[str, RoleName] = {
    "author": "author",
    "narrator": "narrator",
    "editor": "editor",
    "illustrator": "illustrator",
    "translator": "translator",
    "writer": "author",
    "reader": "narrator",
    "penciller": "illustrator",
    "artist": "illustrator",
    "colorist": "illustrator",
    "inker": "illustrator",
}
IMAGE_EXTENSIONS = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}


def asset_key(asset: Asset) -> str:
    """A stable name for one of the source's files."""
    return f"{asset.kind}:{asset.source_id or asset.name}"


def book_assets(book: Book) -> list[Asset]:
    """The files to import, audio in playing order."""
    wanted = [a for a in book.assets if a.kind in IMPORTED_KINDS and (a.url or a.path)]
    return sorted(wanted, key=lambda a: (a.kind != AssetKind.AUDIO, a.index or 0))


def fingerprint(assets: list[Asset]) -> str:
    digest = hashlib.sha256()
    for key in sorted(f"{asset_key(a)}\x00{a.size or ''}\x00{a.sha256 or ''}" for a in assets):
        digest.update(key.encode("utf-8", "surrogatepass") + b"\x01")
    return digest.hexdigest()


def file_names(assets: list[Asset], cover: Asset | None) -> list[str]:
    """A safe, unique relative path for each asset (and the cover last), within the item."""
    names: list[str] = []
    seen: set[str] = set()
    items: list[tuple[Asset, str]] = [(a, a.name) for a in assets]
    if cover is not None:
        ext = IMAGE_EXTENSIONS.get((cover.media_type or "").split(";")[0].strip(), "jpg")
        items.append((cover, f"cover.{ext}"))
    for asset, raw in items:
        name = posixpath.basename(safe_relpath(raw, asset.kind.value))
        candidate, n = name, 2
        while candidate.casefold() in seen:
            candidate = with_suffix_number(name, n)
            n += 1
        seen.add(candidate.casefold())
        names.append(candidate)
    return names


def _index(value: str | None) -> float | None:
    if not value:
        return None
    try:
        number = float(value.split("-")[0].strip())
    except ValueError:
        return None
    return number if 0 <= number <= 100_000 else None


def _clean(value: str | None, limit: int) -> str | None:
    cleaned = text.clean(value)
    return cleaned[:limit] if cleaned else None


def proposal(book: Book) -> BookMetadata:
    """The source's metadata as an ingest proposal. Values that don't fit are dropped, never
    the whole proposal."""
    people: list[Contributor] = []
    seen: set[tuple[str, str]] = set()
    for person in book.contributors:
        role = ROLES.get(person.role.lower())
        name = _clean(person.name, 255)
        if role is None or name is None or (name.casefold(), role) in seen:
            continue
        seen.add((name.casefold(), role))
        people.append(Contributor(name=name, sort_name=_clean(person.sort_name, 255), role=role))
    series = book.series[0] if book.series else None
    published, _ = text.date(book.published) if book.published else (None, None)
    identifiers: dict[str, str] = {}
    for ident in book.identifiers:
        if len(identifiers) < 20 and ident.scheme and ident.value:
            identifiers.setdefault(ident.scheme.lower()[:32], ident.value[:128])
    values: dict[str, Any] = {
        "title": _clean(book.title, 512) or "Untitled",
        "subtitle": _clean(book.subtitle, 512),
        "sort_title": _clean(book.sort_title, 512),
        "contributors": people[:100],
        "series": _clean(series.name, 255) if series else None,
        "series_index": _index(series.index) if series else None,
        "language": _clean(book.language, 35),
        "publisher": _clean(book.publisher, 255),
        "published": published,
        "description": (book.description or "")[:20_000] or None,
        "identifiers": identifiers,
        "subjects": [s for s in (*book.genres, *book.tags) if s][:100],
    }
    try:
        return BookMetadata.model_validate(values)
    except ValidationError as exc:
        bad = {str(err["loc"][0]) for err in exc.errors() if err["loc"]}
        kept = {k: v for k, v in values.items() if k not in bad or k == "title"}
        if "title" in bad:
            kept["title"] = "Untitled"
        return BookMetadata.model_validate(kept)


def merge(found: BookMetadata, hint: BookMetadata) -> BookMetadata:
    """The source's metadata, with what the files say filling its gaps."""
    merged = found.model_dump()
    for key, value in hint.model_dump().items():
        if value not in (None, "", [], {}):
            merged[key] = value
    if not hint.identifiers:
        merged["identifiers"] = found.identifiers
    else:
        both = {**found.identifiers, **hint.identifiers}
        merged["identifiers"] = dict(list(both.items())[:20])
    return BookMetadata.model_validate(merged)
