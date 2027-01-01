"""ID3v2.3/2.4 frames that tinytag does not return: chapters (CHAP) and the subtitle (TIT3)."""

import itertools
from dataclasses import dataclass, field
from typing import IO

from .model import Chapter
from .safety import ExtractionError, Limits


@dataclass
class Id3Extra:
    chapters: list[Chapter] = field(default_factory=list)
    subtitle: str | None = None


def _syncsafe(data: bytes) -> int:
    value = 0
    for b in data:
        value = (value << 7) | (b & 0x7F)
    return value


def _unsync(data: bytes) -> bytes:
    return data.replace(b"\xff\x00", b"\xff")


def _text(payload: bytes) -> str:
    if not payload:
        return ""
    encoding = payload[0]
    raw = payload[1:]
    if encoding == 1:
        value = raw.decode("utf-16", "replace")
    elif encoding == 2:
        value = raw.decode("utf-16-be", "replace")
    elif encoding == 3:
        value = raw.decode("utf-8", "replace")
    else:
        value = raw.decode("latin-1", "replace")
    return value.split("\x00")[0].strip()


def _frames(data: bytes, version: int, limit: int) -> list[tuple[str, bytes]]:
    frames: list[tuple[str, bytes]] = []
    pos = 0
    while pos + 10 <= len(data) and len(frames) < limit:
        frame_id = data[pos : pos + 4]
        if not frame_id.strip(b"\x00") or not frame_id.isalnum():
            break
        size_bytes = data[pos + 4 : pos + 8]
        size = _syncsafe(size_bytes) if version == 4 else int.from_bytes(size_bytes, "big")
        flags = data[pos + 9]
        payload = data[pos + 10 : pos + 10 + size]
        pos += 10 + size
        if len(payload) < size:
            break
        if version == 4:
            if flags & 0x0C:  # compressed or encrypted: skip
                continue
            if flags & 0x01:  # data length indicator
                payload = payload[4:]
            if flags & 0x02:
                payload = _unsync(payload)
        elif flags & 0xC0:  # v2.3 compressed or encrypted
            continue
        frames.append((frame_id.decode("ascii"), payload))
    return frames


def read(fh: IO[bytes], limits: Limits, duration: float | None) -> Id3Extra:
    fh.seek(0)
    header = fh.read(10)
    extra = Id3Extra()
    if len(header) < 10 or header[:3] != b"ID3":
        return extra
    version, flags = header[3], header[5]
    if version not in (3, 4):
        return extra
    size = _syncsafe(header[6:10])
    if size > limits.max_tag_bytes:
        raise ExtractionError("ID3 tag is too large")
    data = fh.read(size)
    if len(data) < size:
        raise ExtractionError("ID3 tag is truncated")
    if flags & 0x80 and version == 3:
        data = _unsync(data)
    if flags & 0x40:  # extended header
        ext = data[:4]
        skip = _syncsafe(ext) if version == 4 else 4 + int.from_bytes(ext, "big")
        data = data[skip:]

    chapters: list[Chapter] = []
    for frame_id, payload in _frames(data, version, 100_000):
        if frame_id == "TIT3" and extra.subtitle is None:
            extra.subtitle = _text(payload) or None
        elif frame_id == "CHAP" and len(chapters) < limits.max_chapters:
            end_of_id = payload.find(b"\x00")
            if end_of_id < 0 or len(payload) < end_of_id + 17:
                continue
            times = payload[end_of_id + 1 : end_of_id + 17]
            start_ms = int.from_bytes(times[0:4], "big")
            end_ms = int.from_bytes(times[4:8], "big")
            title = ""
            for sub_id, sub_payload in _frames(payload[end_of_id + 17 :], version, 32):
                if sub_id == "TIT2":
                    title = _text(sub_payload)
                    break
            chapters.append(
                Chapter(
                    title=title or f"Chapter {len(chapters) + 1}",
                    start=start_ms / 1000,
                    end=end_ms / 1000 if end_ms not in (0, 0xFFFFFFFF) else None,
                )
            )
    chapters.sort(key=lambda c: c.start)
    for current, following in itertools.pairwise(chapters):
        if current.end is None:
            current.end = following.start
    if chapters and chapters[-1].end is None and duration:
        chapters[-1].end = round(duration, 3)
    extra.chapters = chapters
    return extra
