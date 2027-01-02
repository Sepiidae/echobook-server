"""Project Gutenberg's offline catalog, searched in memory.

Gutenberg publishes its whole catalog for machines as `pg_catalog.csv.gz` (public domain, about
5 MB compressed, 20 MB as CSV; https://www.gutenberg.org/cache/epub/feeds/), and its robot policy
points automated users there instead of at the website. The index downloads it from a mirror at
most once per `ttl`, keeps one compact string per book, and searches those.

With `cache_path`, the downloaded catalog is also kept on disk (the server keeps it in its data
directory), so a restart doesn't download it again and every process that shares the directory
sees the same copy. Then only `refresh` downloads it (the server runs that as a periodic job);
searches read the file, and read it again when it changes.
"""

import asyncio
import contextlib
import csv
import io
import os
import re
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .http import CatalogHttp
from .models import CatalogError, ResponseTooLarge

KINDS = ("Text", "Sound")  # datasets, images and DVD collections are not books
_LIFESPAN = re.compile(r",\s*(?:-?\d{1,4}\??|\d{1,4}\??-\d{0,4}\??|fl\. [^,;]+|active [^,;]+)\s*$")
_ROLE = re.compile(r"\s*\[([^\]]+)\]\s*$")
_SEP = "\x1f"


@dataclass(frozen=True, slots=True)
class IndexedBook:
    id: int
    kind: str
    title: str
    languages: tuple[str, ...]
    authors: tuple[str, ...]
    subjects: tuple[str, ...]


def split_people(field: str) -> tuple[str, ...]:
    """Creators without their life dates; editors, illustrators and other roles left out."""
    people: list[str] = []
    for person in field.split(";"):
        person = person.strip()
        if not person or _ROLE.search(person):
            continue
        people.append(_LIFESPAN.sub("", person).strip())
    return tuple(people)


def _gunzip(data: bytes, limit: int) -> bytes:
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    chunk = inflater.decompress(data, limit + 1)
    out += chunk
    if len(out) > limit or inflater.unconsumed_tail:
        raise ResponseTooLarge(f"Gutenberg catalog expands past {limit} bytes")
    out += inflater.flush()
    if len(out) > limit:
        raise ResponseTooLarge(f"Gutenberg catalog expands past {limit} bytes")
    return bytes(out)


def parse_catalog(data: bytes, limit: int) -> list[str]:
    """One record per book, fields joined by a unit separator, sorted by ebook number."""
    if data[:2] == b"\x1f\x8b":
        data = _gunzip(data, limit)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CatalogError("Gutenberg catalog is not UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text))
    required = {"Text#", "Type", "Title", "Language", "Authors", "Subjects"}
    if not reader.fieldnames or not required <= set(reader.fieldnames):
        raise CatalogError("Gutenberg catalog has unexpected columns")
    records: list[tuple[int, str]] = []
    for row in reader:
        number = (row.get("Text#") or "").strip()
        kind = (row.get("Type") or "").strip()
        if not number.isdigit() or kind not in KINDS:
            continue
        fields = (
            number,
            kind,
            " ".join((row.get("Title") or "").split()),
            row.get("Language") or "",
            row.get("Authors") or "",
            row.get("Subjects") or "",
        )
        records.append((int(number), _SEP.join(f.replace(_SEP, " ") for f in fields)))
    records.sort()
    return [record for _, record in records]


def _book(record: str) -> IndexedBook:
    number, kind, title, languages, authors, subjects = record.split(_SEP)
    return IndexedBook(
        id=int(number),
        kind=kind,
        title=title,
        languages=tuple(x.strip() for x in languages.split(";") if x.strip()),
        authors=split_people(authors),
        subjects=tuple(x.strip() for x in subjects.split(";") if x.strip()),
    )


class GutenbergIndex:
    def __init__(
        self,
        http: CatalogHttp,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        ttl: float = 24 * 3600,
        max_download_bytes: int = 32 * 1024 * 1024,
        max_catalog_bytes: int = 128 * 1024 * 1024,
        clock: Callable[[], float] = time.monotonic,
        cache_path: Path | None = None,
    ) -> None:
        self.http = http
        self.cache_path = cache_path
        self._loaded_mtime: int | None = None
        self.url = url
        self.allowed_hosts = allowed_hosts
        self.ttl = ttl
        self.max_download_bytes = max_download_bytes
        self.max_catalog_bytes = max_catalog_bytes
        self._clock = clock
        self._records: list[str] | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    def _cached_mtime(self) -> int | None:
        if self.cache_path is None:
            return None
        try:
            return self.cache_path.stat().st_mtime_ns
        except OSError:
            return None

    async def _load(self) -> list[str]:
        async with self._lock:
            mtime = await asyncio.to_thread(self._cached_mtime)
            if mtime is not None:
                if self._records is not None and mtime == self._loaded_mtime:
                    return self._records
                assert self.cache_path is not None
                data = await asyncio.to_thread(self.cache_path.read_bytes)
                self._records = await asyncio.to_thread(parse_catalog, data, self.max_catalog_bytes)
                self._loaded_mtime = mtime
                self._loaded_at = self._clock()
                return self._records
            fresh = self._records is not None and self._clock() - self._loaded_at < self.ttl
            if self._records is not None and fresh:
                return self._records
            return await self._download()

    async def _download(self) -> list[str]:
        fetched = await self.http.get(
            self.url,
            allowed_hosts=self.allowed_hosts,
            max_bytes=self.max_download_bytes,
            timeout=120.0,
            deadline=self.http.download_deadline,  # tens of megabytes, not a page
        )
        records = await asyncio.to_thread(parse_catalog, fetched.body, self.max_catalog_bytes)
        if self.cache_path is not None:
            self._loaded_mtime = await asyncio.to_thread(_save, self.cache_path, fetched.body)
        self._records = records
        self._loaded_at = self._clock()
        return records

    async def refresh(self) -> int:
        """Download the catalog now (keeping it on disk with `cache_path`); the number of books.
        A download that fails or can't be read leaves the copy in use as it was."""
        async with self._lock:
            return len(await self._download())

    async def loaded(self) -> bool:
        """Whether a copy is in memory or on disk (so a search won't wait for a download)."""
        return self._records is not None or await asyncio.to_thread(self._cached_mtime) is not None

    async def search(self, query: str, page: int, page_size: int) -> tuple[list[IndexedBook], int]:
        """Books whose title, authors or subjects contain every word; title matches first."""
        words = query.casefold().split()
        if not words:
            return [], 0
        records = await self._load()

        def scan() -> list[str]:
            in_title: list[str] = []
            elsewhere: list[str] = []
            for record in records:
                searchable = record.split(_SEP, 2)[2].casefold()  # not the number or type
                if all(word in searchable for word in words):
                    title = searchable.split(_SEP, 1)[0]
                    (in_title if all(w in title for w in words) else elsewhere).append(record)
            return in_title + elsewhere

        matches = await asyncio.to_thread(scan)
        start = (page - 1) * page_size
        return [_book(r) for r in matches[start : start + page_size]], len(matches)

    async def newest(self, page: int, page_size: int) -> tuple[list[IndexedBook], int]:
        """Books by ebook number, highest (the most recently added) first."""
        records = await self._load()
        end = len(records) - (page - 1) * page_size
        start = max(0, end - page_size)
        chosen = records[start:end] if end > 0 else []
        return [_book(r) for r in reversed(chosen)], len(records)


def _save(path: Path, data: bytes) -> int:
    """Replace the file at once (never half-written, even for another process); its mtime."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink()
    return path.stat().st_mtime_ns
