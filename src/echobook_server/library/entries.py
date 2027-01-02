"""Serving single entries from inside a book's EPUB or CBZ, for readers in the browser.

Books are untrusted zips. Entry names are normalised and must stay inside the archive (the same
rules as extraction, `metadata.safety.safe_member_name`); an entry is found only by its name in
the zip's directory, never by a path on disk. Sizes and compression ratios are capped and
checked while streaming, whatever the headers claim. Media types come from the EPUB's manifest
or the extension and must be on an allow-list: anything else (scripts included) goes out as a
download of application/octet-stream. Documents carry a CSP sandbox, so no script in a book ever
runs on the server's origin."""

import asyncio
import hashlib
import logging
import mimetypes
import posixpath
import zipfile
import zlib
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import IO, Any, cast

import opendal

from ..metadata import text
from ..metadata.detect import IMAGE_EXTENSIONS
from ..metadata.safety import (
    Budget,
    Deadline,
    ExtractionError,
    Limits,
    SafeZip,
    safe_member_name,
)
from ..readalong.package import read_package

MiB = 1024 * 1024
# Stored entries seek cheaply, so they may be big (audio in Media Overlays). A Range request
# into a compressed entry inflates everything before it, so those are kept smaller.
MAX_STORED_BYTES = 256 * MiB
MAX_COMPRESSED_BYTES = 32 * MiB
MAX_RATIO = 200  # decompressed:compressed, for every entry over RATIO_FLOOR
RATIO_FLOOR = 64 * 1024
COMPRESSIONS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
# Entry work (zip directories, inflating) runs on its own few threads, so many readers at once
# can't starve the default pool the rest of the server uses.
WORKERS = 4
_executor = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="entries")
STREAM_ERRORS = (zipfile.BadZipFile, EOFError, OSError, ValueError, zlib.error, NotImplementedError)
log = logging.getLogger(__name__)
BLOCK = 256 * 1024

DOCUMENT_TYPES = {
    "application/xhtml+xml",
    "image/svg+xml",
    "application/xml",
    "application/oebps-package+xml",
    "application/x-dtbncx+xml",
    "application/smil+xml",
}
ALLOWED_TYPES = DOCUMENT_TYPES | {
    "text/css",
    "text/plain",
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/avif",
    "font/otf",
    "font/ttf",
    "font/woff",
    "font/woff2",
    "audio/mpeg",
    "audio/mp4",
    "audio/ogg",
    "audio/aac",
    "video/mp4",
    "video/webm",
}
# Declared types that mean an allowed one.
ALIASES = {
    "text/html": "application/xhtml+xml",
    "text/xml": "application/xml",
    "image/jpg": "image/jpeg",
    "application/font-woff": "font/woff",
    "application/font-woff2": "font/woff2",
    "application/x-font-woff": "font/woff",
    "application/vnd.ms-opentype": "font/otf",
    "application/font-sfnt": "font/otf",
    "application/x-font-otf": "font/otf",
    "application/x-font-opentype": "font/otf",
    "application/x-font-ttf": "font/ttf",
    "application/x-font-truetype": "font/ttf",
    "font/opentype": "font/otf",
    "audio/mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
}
EXTENSIONS = {
    ".xhtml": "application/xhtml+xml",
    ".html": "application/xhtml+xml",
    ".htm": "application/xhtml+xml",
    ".xml": "application/xml",
    ".opf": "application/oebps-package+xml",
    ".ncx": "application/x-dtbncx+xml",
    ".smil": "application/smil+xml",
    ".css": "text/css",
    ".txt": "text/plain",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".aac": "audio/aac",
}
FALLBACK = "application/octet-stream"
DOCUMENT_CSP = (
    "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "font-src 'self' data:; media-src 'self'; sandbox"
)
STRICT_CSP = "default-src 'none'; sandbox"


class BadPath(ValueError):
    """The requested name is absolute, leaves the archive or isn't a name at all."""


class EntryMissing(LookupError):
    pass


class Unreadable(ValueError):
    """The archive or entry can't be served (damaged, encrypted, too big, a zip bomb)."""


@dataclass(frozen=True)
class Entry:
    name: str
    size: int
    media_type: str  # what it is served as

    @property
    def inline(self) -> bool:
        return self.media_type != FALLBACK

    @property
    def csp(self) -> str:
        return DOCUMENT_CSP if self.media_type in DOCUMENT_TYPES else STRICT_CSP

    def etag(self, file_sha256: str) -> str:
        return hashlib.sha256(f"{file_sha256}:{self.name}".encode()).hexdigest()


@dataclass(frozen=True)
class Page:
    index: int  # 1-based, as a comic locator's `page`
    path: str
    media_type: str
    size: int


def clean_path(raw: str) -> str:
    """The entry name asked for, normalised. Raises BadPath for absolute names and `..`."""
    if not raw or "\x00" in raw or "\\" in raw or len(raw) > 1024:
        raise BadPath("that isn't an entry name")
    if raw.startswith("/") or ".." in raw.split("/"):
        raise BadPath("entry names are relative and stay inside the book")
    name = safe_member_name(raw)
    if name is None or name == ".":
        raise BadPath("entry names are relative and stay inside the book")
    return name


def serve_type(declared: str | None, name: str) -> str:
    """What to send an entry as: its declared (or guessed) type if it's on the allow-list."""
    candidates = []
    if declared:
        candidates.append(declared.split(";", 1)[0].strip().lower())
    ext = posixpath.splitext(name)[1].lower()
    candidates.append(EXTENSIONS.get(ext, ""))
    for candidate in candidates:
        candidate = ALIASES.get(candidate, candidate)
        if candidate in ALLOWED_TYPES:
            return candidate
        if candidate:  # declared as something not allowed (a script, say): never guess past it
            return FALLBACK
    guessed = mimetypes.guess_type(name)[0] or ""
    return guessed if guessed in ALLOWED_TYPES else FALLBACK


def open_blocking(op: opendal.AsyncOperator, path: str) -> IO[bytes]:
    """A seekable, blocking file on the storage, for zipfile (call it in a worker thread)."""
    return cast(IO[bytes], op.to_operator().open(path, "rb"))


def _open_zip(fh: IO[bytes]) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(fh)
    except (zipfile.BadZipFile, OSError, ValueError, EOFError) as exc:
        raise Unreadable(f"the book isn't a readable zip ({exc})") from None


def _find(archive: zipfile.ZipFile, name: str) -> zipfile.ZipInfo:
    infos: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        safe = safe_member_name(info.filename)
        if safe is not None and not info.is_dir():
            infos.setdefault(safe, info)
    found = infos.get(name)
    if found is None:
        folded = {k.casefold(): v for k, v in infos.items()}
        found = folded.get(name.casefold())
    if found is None:
        raise EntryMissing(name)
    if found.flag_bits & 0x1:
        raise Unreadable("that entry is encrypted")
    if found.compress_type not in COMPRESSIONS:
        raise Unreadable("that entry uses a compression this server can't read")
    limit = MAX_STORED_BYTES if found.compress_type == zipfile.ZIP_STORED else MAX_COMPRESSED_BYTES
    if found.file_size > limit:
        raise Unreadable("that entry is too large to serve")
    ratio = found.file_size / max(found.compress_size, 1)
    if found.file_size > RATIO_FLOOR and ratio > MAX_RATIO:
        raise Unreadable("that entry is suspiciously compressed")
    return found


def _declared_types(fh: IO[bytes], is_epub: bool) -> dict[str, str]:
    if not is_epub:
        return {}
    limits = Limits(timeout=20.0)
    try:
        fh.seek(0)
        archive = SafeZip(fh, limits, Budget(limits), Deadline(limits.timeout))
        return read_package(archive).media_types()
    except ExtractionError:
        return {}


def _locate(op: opendal.AsyncOperator, path: str, name: str, is_epub: bool) -> Entry:
    with open_blocking(op, path) as fh:
        info = _find(_open_zip(fh), name)
        entry_name = safe_member_name(info.filename) or name
        declared = _declared_types(fh, is_epub).get(entry_name)
    return Entry(entry_name, info.file_size, serve_type(declared, entry_name))


async def locate(op: opendal.AsyncOperator, path: str, raw_name: str, is_epub: bool) -> Entry:
    """The entry and how to serve it. Raises BadPath, EntryMissing or Unreadable."""
    name = clean_path(raw_name)
    return await _run(_locate, op, path, name, is_epub)


async def _run[T](fn: Callable[..., T], *args: Any) -> T:
    return await asyncio.get_running_loop().run_in_executor(_executor, fn, *args)


async def stream(
    op: opendal.AsyncOperator, path: str, entry: Entry, start: int, length: int
) -> AsyncIterator[bytes]:
    """`length` bytes of the entry from `start`, decompressed on the entries' own threads. The
    headers have gone by the time this runs: if the entry turns out damaged (a bad CRC, cut
    short), it is logged and the response ends early, which the client sees as a short body."""
    fh = await _run(open_blocking, op, path)
    member: Any = None
    try:
        archive = await _run(_open_zip, fh)
        info = await _run(_find, archive, entry.name)
        member = await _run(archive.open, info)
        if start:
            await _run(member.seek, start)
        left = min(length, entry.size - start)
        while left > 0:
            data = await _run(member.read, min(BLOCK, left))
            if not data:
                break
            left -= len(data)
            yield data
    except (*STREAM_ERRORS, Unreadable, EntryMissing) as exc:
        log.warning("stopped serving entry %r of %s: %s", entry.name, path, exc)
    finally:
        if member is not None:
            await _run(member.close)
        await _run(fh.close)


def _pages(op: opendal.AsyncOperator, path: str) -> list[Page]:
    with open_blocking(op, path) as fh:
        archive = _open_zip(fh)
        names: dict[str, zipfile.ZipInfo] = {}
        for info in archive.infolist():
            name = safe_member_name(info.filename)
            if name is None or info.is_dir() or not name.lower().endswith(IMAGE_EXTENSIONS):
                continue
            if any(part.startswith(".") or part == "__MACOSX" for part in name.split("/")):
                continue
            names.setdefault(name, info)
    ordered = sorted(names, key=text.natural_key)
    return [
        Page(n + 1, name, serve_type(None, name), names[name].file_size)
        for n, name in enumerate(ordered)
    ]


async def pages(op: opendal.AsyncOperator, path: str) -> list[Page]:
    """A comic's page images in reading order (natural sort, as at ingest)."""
    return await _run(_pages, op, path)


__all__ = [
    "BadPath",
    "Entry",
    "EntryMissing",
    "Page",
    "Unreadable",
    "clean_path",
    "locate",
    "pages",
    "serve_type",
    "stream",
]
