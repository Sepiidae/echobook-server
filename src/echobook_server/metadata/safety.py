"""Guards for parsing untrusted files: limits, a cooperative deadline, XML without entities, and a
zip reader that never trusts declared sizes or names and never writes to disk."""

import posixpath
import threading
import time
import zipfile
from dataclasses import dataclass
from typing import IO, Any
from urllib.parse import unquote
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

MiB = 1024 * 1024


@dataclass(frozen=True)
class Limits:
    timeout: float = 60.0  # seconds for one extraction
    tool_timeout: float = 30.0  # seconds for one call to an external archive tool
    max_entries: int = 10_000  # archive entries
    max_entry_bytes: int = 64 * MiB  # one decompressed archive entry (cover images, pages)
    max_xml_bytes: int = 8 * MiB  # one XML document (OPF, NCX, ComicInfo, XMP)
    max_total_bytes: int = 256 * MiB  # everything decompressed during one extraction
    max_ratio: int = 200  # largest decompressed:compressed ratio accepted for big entries
    max_toc_entries: int = 5_000
    max_chapters: int = 5_000
    max_depth: int = 16  # nesting of tables of contents and outlines
    max_tag_bytes: int = 64 * MiB  # an audio tag block (ID3, MP4 metadata) read into memory


class ExtractionError(Exception):
    """A file could not be read; the message becomes a warning."""


class Timeout(ExtractionError):
    def __init__(self) -> None:
        super().__init__("extraction timed out")


class Deadline:
    """Checked by parsers in their loops, so a worker thread stops soon after the caller gives up
    (Python threads cannot be killed)."""

    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def remaining(self) -> float:
        return max(0.0, self._end - time.monotonic())

    def check(self) -> None:
        if self._cancelled.is_set() or time.monotonic() > self._end:
            raise Timeout


class Budget:
    """Counts decompressed bytes across one extraction."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.used = 0

    def take(self, n: int) -> None:
        self.used += n
        if self.used > self.limits.max_total_bytes:
            raise ExtractionError("too much decompressed data (possible archive bomb)")


def parse_xml(data: bytes) -> Element:
    """Parse XML with entity expansion and external references forbidden (no XXE, no billion
    laughs). A DOCTYPE on its own is allowed: NCX and XHTML files carry one."""
    try:
        return SafeET.fromstring(data, forbid_dtd=False, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise ExtractionError(f"unsafe XML refused ({type(exc).__name__})") from exc
    except SafeET.ParseError as exc:
        raise ExtractionError(f"malformed XML ({exc})") from exc


def local(tag: Any) -> str:
    """The local name of an element, without its {namespace}."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def attr(element: Element, name: str) -> str | None:
    """An attribute by local name, whatever its namespace."""
    value = element.get(name)
    if value is not None:
        return value
    for key, val in element.attrib.items():
        if local(key) == name:
            return val
    return None


def text_of(element: Element | None) -> str:
    if element is None:
        return ""
    return " ".join("".join(element.itertext()).split())


def safe_member_name(name: str) -> str | None:
    """Normalise an archive member name, or None if it is absolute or escapes the root."""
    if not name or "\x00" in name:
        return None
    name = name.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        return None
    normal = posixpath.normpath(name)
    if normal == ".." or normal.startswith("../") or normal.startswith("/"):
        return None
    return normal


def resolve_href(base_dir: str, href: str) -> str | None:
    """Resolve a relative link inside an archive, refusing anything that leaves the root."""
    href = href.split("#", 1)[0]
    if not href or "://" in href or href.startswith("data:"):
        return None
    return safe_member_name(posixpath.join(base_dir, unquote(href)))


class SafeZip:
    """Read-only access to a zip with caps on entry count, entry size, compression ratio and total
    decompressed bytes. Members are read into memory, never extracted."""

    def __init__(self, fh: IO[bytes], limits: Limits, budget: Budget, deadline: Deadline) -> None:
        self.limits = limits
        self.budget = budget
        self.deadline = deadline
        self.skipped: list[str] = []
        try:
            self._zip = zipfile.ZipFile(fh)
        except (zipfile.BadZipFile, OSError, ValueError, EOFError) as exc:
            raise ExtractionError(f"not a readable zip archive ({exc})") from exc
        infos = self._zip.infolist()
        if len(infos) > limits.max_entries:
            raise ExtractionError(f"archive has too many entries ({len(infos)})")
        self._infos: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            name = safe_member_name(info.filename)
            if name is None:
                self.skipped.append(info.filename)
                continue
            if info.is_dir():
                continue
            self._infos.setdefault(name, info)
        # Case-insensitive lookup for links written with the wrong case.
        self._folded = {name.lower(): name for name in self._infos}

    @property
    def names(self) -> list[str]:
        return list(self._infos)

    def first_name(self) -> str | None:
        """The name of the first entry as stored (EPUB puts `mimetype` first)."""
        infos = self._zip.infolist()
        return infos[0].filename if infos else None

    def find(self, name: str) -> str | None:
        if name in self._infos:
            return name
        return self._folded.get(name.lower())

    def size(self, name: str) -> int:
        return self._infos[name].file_size

    def read(self, name: str, max_bytes: int | None = None) -> bytes:
        """Read one member, stopping at the cap whatever the header claims."""
        self.deadline.check()
        info = self._infos.get(name)
        if info is None:
            raise ExtractionError(f"missing archive entry {name!r}")
        if info.flag_bits & 0x1:
            raise ExtractionError(f"encrypted archive entry {name!r}")
        cap = min(max_bytes or self.limits.max_entry_bytes, self.limits.max_entry_bytes)
        if info.file_size > cap:
            raise ExtractionError(f"archive entry {name!r} is too large ({info.file_size} bytes)")
        if info.file_size > MiB and info.file_size > self.limits.max_ratio * max(
            info.compress_size, 1
        ):
            raise ExtractionError(f"archive entry {name!r} is suspiciously compressed (zip bomb?)")
        chunks: list[bytes] = []
        total = 0
        try:
            with self._zip.open(info) as member:
                while True:
                    self.deadline.check()
                    chunk = member.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ExtractionError(f"archive entry {name!r} is larger than it claims")
                    self.budget.take(len(chunk))
                    chunks.append(chunk)
        except (zipfile.BadZipFile, OSError, EOFError, ValueError, NotImplementedError) as exc:
            raise ExtractionError(f"archive entry {name!r} is corrupt ({exc})") from exc
        return b"".join(chunks)

    def read_xml(self, name: str) -> Element:
        return parse_xml(self.read(name, self.limits.max_xml_bytes))
