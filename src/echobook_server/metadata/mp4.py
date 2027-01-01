"""MP4/M4B chapters (QuickTime chapter text track and Nero `chpl`) and the few iTunes atoms that
tinytag does not map (narrator, long description)."""

import itertools
import struct
from collections.abc import Iterator
from typing import IO

from .model import Chapter
from .safety import Deadline, ExtractionError, Limits


def _boxes(buf: bytes, start: int, end: int) -> Iterator[tuple[bytes, int, int]]:
    """(type, payload start, payload end) for each box in buf[start:end]."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", buf, pos)
        header = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def _child(buf: bytes, start: int, end: int, path: list[bytes]) -> tuple[int, int] | None:
    for kind, s, e in _boxes(buf, start, end):
        if kind == path[0]:
            if len(path) == 1:
                return s, e
            if kind == b"meta":
                s = s if buf[s + 4 : s + 8] == b"hdlr" else s + 4  # full box, usually
            return _child(buf, s, e, path[1:])
    return None


def read_moov(fh: IO[bytes], limits: Limits) -> bytes:
    """The whole `moov` box, found by walking the top-level boxes."""
    fh.seek(0, 2)
    file_size = fh.tell()
    pos = 0
    for _ in range(10_000):
        if pos + 8 > file_size:
            break
        fh.seek(pos)
        header = fh.read(16)
        if len(header) < 8:
            break
        size, kind = struct.unpack_from(">I4s", header)
        header_len = 8
        if size == 1 and len(header) >= 16:
            size = struct.unpack_from(">Q", header, 8)[0]
            header_len = 16
        elif size == 0:
            size = file_size - pos
        if size < header_len:
            break
        if kind == b"moov":
            if size > limits.max_tag_bytes:
                raise ExtractionError("MP4 metadata box is too large")
            fh.seek(pos)
            data = fh.read(size)
            if len(data) < size:
                raise ExtractionError("MP4 file is truncated")
            return data
        pos += size
    raise ExtractionError("MP4 file has no movie box")


def _full_box_version(buf: bytes, s: int) -> int:
    return buf[s]


def _timescale(buf: bytes, mdhd: tuple[int, int]) -> tuple[int, int]:
    s, _ = mdhd
    if _full_box_version(buf, s) == 1:
        return struct.unpack_from(">IQ", buf, s + 20)
    return struct.unpack_from(">II", buf, s + 12)


def _track_id(buf: bytes, tkhd: tuple[int, int]) -> int:
    s, _ = tkhd
    offset = 20 if _full_box_version(buf, s) == 1 else 12
    return int(struct.unpack_from(">I", buf, s + offset)[0])


def _u32_table(buf: bytes, box: tuple[int, int], width: int, limit: int) -> list[tuple[int, ...]]:
    s, e = box
    count = struct.unpack_from(">I", buf, s + 4)[0]
    if count > limit:
        raise ExtractionError("MP4 chapter table is too large")
    fmt = ">" + "I" * width
    size = 4 * width
    if s + 8 + count * size > e:
        raise ExtractionError("MP4 chapter table is truncated")
    return [struct.unpack_from(fmt, buf, s + 8 + i * size) for i in range(count)]


def _text_track_chapters(
    fh: IO[bytes], moov: bytes, limits: Limits, deadline: Deadline, duration: float | None
) -> list[Chapter]:
    traks = {}
    chapter_ids: list[int] = []
    for kind, s, e in _boxes(moov, 8, len(moov)):
        if kind != b"trak":
            continue
        tkhd = _child(moov, s, e, [b"tkhd"])
        if tkhd is None:
            continue
        traks[_track_id(moov, tkhd)] = (s, e)
        chap = _child(moov, s, e, [b"tref", b"chap"])
        if chap is not None:
            cs, ce = chap
            chapter_ids.extend(struct.unpack_from(">I", moov, p)[0] for p in range(cs, ce - 3, 4))
    for track_id in chapter_ids:
        if track_id not in traks:
            continue
        s, e = traks[track_id]
        mdhd = _child(moov, s, e, [b"mdia", b"mdhd"])
        stbl = _child(moov, s, e, [b"mdia", b"minf", b"stbl"])
        if mdhd is None or stbl is None:
            continue
        timescale, _ = _timescale(moov, mdhd)
        if timescale <= 0:
            continue
        stts = _child(moov, *stbl, [b"stts"])
        stsz = _child(moov, *stbl, [b"stsz"])
        stsc = _child(moov, *stbl, [b"stsc"])
        stco = _child(moov, *stbl, [b"stco"])
        co64 = _child(moov, *stbl, [b"co64"])
        if stts is None or stsz is None or stsc is None or (stco is None and co64 is None):
            continue
        cap = limits.max_chapters
        durations = [d for n, d in _u32_table(moov, stts, 2, cap) for _ in range(min(n, cap))]
        zs = stsz[0]
        fixed, count = struct.unpack_from(">II", moov, zs + 4)
        if count > cap:
            raise ExtractionError("MP4 chapter track is too large")
        if fixed:
            sizes = [fixed] * count
        else:
            if zs + 12 + 4 * count > stsz[1]:
                raise ExtractionError("MP4 chapter sizes are truncated")
            sizes = list(struct.unpack_from(f">{count}I", moov, zs + 12))
        if co64 is not None:
            cs = co64[0]
            n = struct.unpack_from(">I", moov, cs + 4)[0]
            if n > cap or cs + 8 + 8 * n > co64[1]:
                raise ExtractionError("MP4 chapter offsets are invalid")
            offsets = list(struct.unpack_from(f">{n}Q", moov, cs + 8))
        else:
            assert stco is not None
            offsets = [o[0] for o in _u32_table(moov, stco, 1, cap)]
        runs = _u32_table(moov, stsc, 3, cap)
        sample_offsets: list[int] = []
        for chunk_index, chunk_offset in enumerate(offsets, start=1):
            per_chunk = 0
            for first, samples, _desc in runs:
                if first <= chunk_index:
                    per_chunk = samples
            pos = chunk_offset
            for _ in range(min(per_chunk, cap)):
                if len(sample_offsets) >= len(sizes):
                    break
                sample_offsets.append(pos)
                pos += sizes[len(sample_offsets) - 1]
        chapters: list[Chapter] = []
        time = 0
        for i, offset in enumerate(sample_offsets):
            deadline.check()
            fh.seek(offset)
            sample = fh.read(min(sizes[i], 2 + 4096))
            title = _sample_text(sample) or f"Chapter {i + 1}"
            chapters.append(Chapter(title=title, start=round(time / timescale, 3)))
            time += durations[i] if i < len(durations) else 0
        _close(chapters, duration)
        if chapters:
            return chapters
    return []


def _sample_text(sample: bytes) -> str:
    if len(sample) < 2:
        return ""
    length = struct.unpack_from(">H", sample)[0]
    raw = sample[2 : 2 + length]
    if raw.startswith(b"\xfe\xff") or raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16", "replace").strip()
    return raw.decode("utf-8", "replace").strip()


def _nero_chapters(moov: bytes, limits: Limits, duration: float | None) -> list[Chapter]:
    box = _child(moov, 8, len(moov), [b"udta", b"chpl"])
    if box is None:
        return []
    s, e = box
    version = moov[s]
    pos = s + 4 + (4 if version else 0)
    if pos >= e:
        return []
    count = moov[pos]
    pos += 1
    chapters: list[Chapter] = []
    for _ in range(min(count, limits.max_chapters)):
        if pos + 9 > e:
            break
        start = struct.unpack_from(">Q", moov, pos)[0]
        length = moov[pos + 8]
        title = moov[pos + 9 : pos + 9 + length].decode("utf-8", "replace").strip()
        pos += 9 + length
        chapters.append(Chapter(title=title or f"Chapter {len(chapters) + 1}", start=start / 1e7))
    _close(chapters, duration)
    return chapters


def _close(chapters: list[Chapter], duration: float | None) -> None:
    """Each chapter ends where the next begins; the last at the end of the audio."""
    chapters.sort(key=lambda c: c.start)
    for current, following in itertools.pairwise(chapters):
        current.end = following.start
    if chapters and duration:
        chapters[-1].end = round(duration, 3)


def chapters(
    fh: IO[bytes], moov: bytes, limits: Limits, deadline: Deadline, duration: float | None
) -> list[Chapter]:
    try:
        found = _text_track_chapters(fh, moov, limits, deadline, duration)
    except (struct.error, IndexError):
        found = []
    if found:
        return found
    try:
        return _nero_chapters(moov, limits, duration)
    except (struct.error, IndexError):
        return []


def ilst_strings(moov: bytes) -> dict[bytes, str]:
    """Text values of iTunes metadata atoms, keyed by atom type (e.g. b'\\xa9nrt')."""
    box = _child(moov, 8, len(moov), [b"udta", b"meta", b"ilst"])
    if box is None:
        return {}
    values: dict[bytes, str] = {}
    for kind, s, e in _boxes(moov, *box):
        for sub, ds, de in _boxes(moov, s, e):
            if sub == b"data" and de - ds >= 8:
                data_type = struct.unpack_from(">I", moov, ds)[0] & 0xFFFFFF
                if data_type == 1:  # UTF-8
                    values.setdefault(kind, moov[ds + 8 : de].decode("utf-8", "replace").strip())
                break
    return values


def movie_duration(moov: bytes) -> float | None:
    box = _child(moov, 8, len(moov), [b"mvhd"])
    if box is None:
        return None
    timescale, length = _timescale(moov, box)
    return length / timescale if timescale else None
