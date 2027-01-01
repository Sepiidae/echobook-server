"""Identify a file by its content (magic bytes), never by its extension."""

import zipfile
from typing import IO

from .model import Format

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


def _zip_kind(fh: IO[bytes]) -> Format:
    fh.seek(0)
    try:
        with zipfile.ZipFile(fh) as archive:
            infos = archive.infolist()
            names = [i.filename for i in infos[:20_000]]
            lower = {n.lower() for n in names}
            if "mimetype" in lower:
                info = next(i for i in infos if i.filename.lower() == "mimetype")
                if info.file_size < 100 and info.flag_bits & 0x1 == 0:
                    with archive.open(info) as member:
                        if member.read(100).strip() == b"application/epub+zip":
                            return Format.EPUB
            if "meta-inf/container.xml" in lower:
                return Format.EPUB
            images = sum(1 for n in lower if n.endswith(IMAGE_EXTENSIONS))
            if "comicinfo.xml" in lower or (images and images * 2 >= len(names)):
                return Format.CBZ
    except (zipfile.BadZipFile, OSError, ValueError, EOFError, NotImplementedError):
        return Format.UNKNOWN
    return Format.UNKNOWN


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
    return Format.UNKNOWN
