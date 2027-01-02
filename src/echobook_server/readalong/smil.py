"""EPUB 3 Media Overlay (SMIL) documents: each `<par>` pairs a text fragment with an audio clip.

SMIL files come from uploaded books, so they are untrusted: parsed with defusedxml (no entity
expansion, no external references), read through the capped zip reader, and every path is
resolved inside the archive or dropped."""

import math
import posixpath
from dataclasses import dataclass

from ..metadata.safety import ExtractionError, local, parse_xml, resolve_href

MAX_CLOCK_MS = 7 * 24 * 3600 * 1000  # a week: anything longer is junk


@dataclass(frozen=True)
class Clip:
    text: str  # entry path of the text document
    fragment: str | None
    audio: str  # entry path of the audio file
    begin_ms: int
    end_ms: int


def parse_clock(value: str | None) -> int | None:
    """A SMIL clock value in milliseconds: `1:02:03.5`, `02:03`, `4.25s`, `7500ms`, `1.5min`,
    `1h` or plain seconds. None for anything else."""
    if value is None:
        return None
    v = value.strip()
    if not v or len(v) > 32:
        return None

    def number(s: str) -> float | None:
        try:
            x = float(s)
        except ValueError:
            return None
        return x if math.isfinite(x) and x >= 0 else None

    if ":" in v:
        parts = [number(p) for p in v.split(":")]
        if len(parts) not in (2, 3) or any(p is None for p in parts):
            return None
        values = [p for p in parts if p is not None]
        if len(values) == 2:
            values.insert(0, 0.0)
        ms = (values[0] * 3600 + values[1] * 60 + values[2]) * 1000
    else:
        units = (("ms", 1.0), ("min", 60_000.0), ("h", 3_600_000.0), ("s", 1000.0))
        scale, digits = 1000.0, v
        for suffix, factor in units:
            if v.endswith(suffix):
                scale, digits = factor, v[: -len(suffix)]
                break
        x = number(digits)
        if x is None:
            return None
        ms = x * scale
    result = round(ms)
    return result if result <= MAX_CLOCK_MS else None


def parse_smil(data: bytes, href: str, max_clips: int) -> list[Clip]:
    """The clips of one SMIL document (`href` is its entry path; links inside are relative to
    it). Raises ExtractionError for unsafe or malformed XML, or too many clips."""
    root = parse_xml(data)
    if local(root.tag) != "smil":
        raise ExtractionError("not a SMIL document")
    base = posixpath.dirname(href)
    clips: list[Clip] = []
    last_end: dict[str, int] = {}
    for par in root.iter():
        if local(par.tag) != "par":
            continue
        text = next((c for c in par if local(c.tag) == "text"), None)
        audio = next((c for c in par if local(c.tag) == "audio"), None)
        if text is None or audio is None:
            continue
        text_src = text.get("src", "")
        text_path = resolve_href(base, text_src)
        audio_path = resolve_href(base, audio.get("src", ""))
        if text_path is None or audio_path is None:
            continue
        fragment = text_src.split("#", 1)[1] if "#" in text_src else None
        begin = parse_clock(audio.get("clipBegin"))
        if begin is None:
            begin = last_end.get(audio_path, 0)
        end = parse_clock(audio.get("clipEnd"))
        end = max(end if end is not None else begin, begin)
        last_end[audio_path] = end
        clips.append(Clip(text_path, fragment[:256] if fragment else None, audio_path, begin, end))
        if len(clips) > max_clips:
            raise ExtractionError(f"the Media Overlay has more than {max_clips} clips")
    return clips
