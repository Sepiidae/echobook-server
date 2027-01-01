"""Identify a file by its content (magic bytes), never by its extension."""

import posixpath
import zipfile
from typing import IO

from .model import Format
from .safety import safe_member_name

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".jxl", ".bmp")


def _skip_id3(head: bytes) -> int:
    """Length of a leading ID3v2 tag, so FLAC or MPEG audio behind it can be recognised."""
    if len(head) >= 10 and head[:3] == b"ID3":
        size = 0
        for b in head[6:10]:
            size = (size << 7) | (b & 0x7F)
        return 10 + size + (10 if head[5] & 0x10 else 0)
    return 0


def _is_mpeg_frame(head: bytes, offset: int = 0) -> bool:
    if len(head) < offset + 4:
        return False
    b1, b2 = head[offset + 1], head[offset + 2]
    return (
        head[offset] == 0xFF
        and b1 & 0xE0 == 0xE0
        and (b1 >> 3) & 0x3 != 0x1  # version not reserved
        and (b1 >> 1) & 0x3 != 0x0  # layer not reserved (0 is AAC ADTS)
        and (b2 >> 4) not in (0x0, 0xF)  # a real bitrate
        and (b2 >> 2) & 0x3 != 0x3  # sample rate not reserved
    )


ZIP_ERRORS = (zipfile.BadZipFile, OSError, ValueError, EOFError, NotImplementedError, RuntimeError)


def _member_name(name: str) -> str:
    """A zip member's name as the EPUB reader sees it (forward slashes, no `./`), lower case."""
    return (safe_member_name(name) or "").lower()


def _says_epub(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    """Whether the `mimetype` member says EPUB. A member that can't be read says nothing, so the
    rest of the archive still decides (an unusual compression method, say)."""
    if info.file_size >= 100 or info.flag_bits & 0x1:
        return False
    try:
        with archive.open(info) as member:
            data = member.read(100)
    except ZIP_ERRORS:
        return False
    text = data.decode("utf-8", "replace").lstrip("\ufeff").strip(" \t\r\n\0")
    return text.lower() == "application/epub+zip"


CLUTTER = ("thumbs.db", "desktop.ini", ".ds_store")


def _is_clutter(name: str) -> bool:
    """A folder entry, or a file an operating system added rather than the comic's author. A
    name that isn't safe to use (`""`) still counts as a file."""
    if name.endswith("/") or name.startswith("__macosx/"):
        return True
    base = posixpath.basename(name)
    return base in CLUTTER or base.startswith("._")


def _zip_kind(fh: IO[bytes]) -> Format:
    fh.seek(0)
    try:
        with zipfile.ZipFile(fh) as archive:
            infos = archive.infolist()[:20_000]
            names = [_member_name(i.filename) for i in infos]
            lower = set(names)
            mimetype = next((i for i, n in zip(infos, names, strict=True) if n == "mimetype"), None)
            if mimetype is not None and _says_epub(archive, mimetype):
                return Format.EPUB
            if "meta-inf/container.xml" in lower:
                return Format.EPUB
            # Comic pages: count files only, leaving out folders and what macOS and Windows
            # leave behind, so a comic with a folder per chapter still counts as pages.
            files = [
                n or i.filename.lower()
                for i, n in zip(infos, names, strict=True)
                if not i.is_dir() and not _is_clutter(n)
            ]
            images = sum(1 for n in files if n.endswith(IMAGE_EXTENSIONS))
            if any(posixpath.basename(n) == "comicinfo.xml" for n in files) or (
                images and images * 2 >= len(files)
            ):
                return Format.CBZ
    except ZIP_ERRORS:
        return Format.UNKNOWN
    return Format.UNKNOWN


def _is_zip(fh: IO[bytes]) -> bool:
    fh.seek(0)
    try:
        return zipfile.is_zipfile(fh)
    except ZIP_ERRORS:
        return False


def looks_like_damaged_zip(fh: IO[bytes]) -> bool:
    """Whether a file starts like a zip (an EPUB or CBZ) but can't be read as one: most often an
    upload or download that stopped part way."""
    fh.seek(0)
    if fh.read(4) != b"PK\x03\x04":
        return False
    if not _is_zip(fh):
        return True
    fh.seek(0)
    try:
        with zipfile.ZipFile(fh) as archive:
            archive.infolist()
    except ZIP_ERRORS:
        return True
    return False


def _ogg_kind(head: bytes) -> Format:
    # The first page carries the codec identification header.
    if b"OpusHead" in head[:100]:
        return Format.OPUS
    if b"\x7fFLAC" in head[:100]:
        return Format.FLAC
    return Format.OGG


def _mp4_kind(head: bytes) -> Format | None:
    if head[4:8] != b"ftyp":
        return None
    brands = {head[8:12]}
    box_size = int.from_bytes(head[:4], "big")
    for i in range(16, min(box_size, len(head)) - 3, 4):
        brands.add(head[i : i + 4])
    if b"M4B " in brands or b"M4BP" in brands:
        return Format.M4B
    audio = {b"M4A ", b"M4P ", b"mp42", b"mp41", b"isom", b"iso2", b"dash", b"MSNV", b"3gp4"}
    if brands & audio:
        return Format.M4A
    return None


def detect(fh: IO[bytes]) -> Format:
    fh.seek(0)
    head = fh.read(4096)
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return _zip_kind(fh)
    if b"%PDF-" in head[:1024]:
        return Format.PDF
    if head[:7] == b"Rar!\x1a\x07\x00" or head[:8] == b"Rar!\x1a\x07\x01\x00":
        return Format.CBR
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return Format.CB7
    if head[:4] == b"OggS":
        return _ogg_kind(head)
    if head[:4] == b"fLaC":
        return Format.FLAC
    if len(head) >= 68 and head[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        return Format.MOBI
    mp4 = _mp4_kind(head)
    if mp4 is not None:
        return mp4
    skip = _skip_id3(head)
    if skip:
        fh.seek(skip)
        after = fh.read(4)
        if after == b"fLaC":
            return Format.FLAC
        return Format.MP3
    if _is_mpeg_frame(head):
        return Format.MP3
    # A zip that doesn't start with a local file header: one with something in front of it (a
    # self-extractor stub, say) or a split-archive marker. Python finds it from the end.
    if _is_zip(fh):
        return _zip_kind(fh)
    return Format.UNKNOWN


LABELS: dict[Format, str] = {
    Format.EPUB: "an EPUB",
    Format.PDF: "a PDF",
    Format.CBZ: "a CBZ comic",
    Format.CBR: "a CBR comic (RAR)",
    Format.CB7: "a CB7 comic (7-Zip)",
    Format.M4B: "an M4B audiobook",
    Format.M4A: "an M4A audio file",
    Format.MP3: "an MP3 audio file",
    Format.FLAC: "a FLAC audio file",
    Format.OGG: "an Ogg audio file",
    Format.OPUS: "an Opus audio file",
    Format.MOBI: "a MOBI ebook",
}


def describe(fh: IO[bytes]) -> str | None:
    """What a file is, in words for an error message: a format, or what kind of zip it is. None
    when it is nothing EchoBook recognises."""
    fmt = detect(fh)
    if fmt in LABELS:
        return LABELS[fmt]
    if looks_like_damaged_zip(fh):
        return "a damaged or incomplete zip"
    if _is_zip(fh):
        return "a zip file with no EPUB container (META-INF/container.xml) and no comic pages"
    return None
