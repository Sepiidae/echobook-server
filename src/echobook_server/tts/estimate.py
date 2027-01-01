"""What a generation will cost before it runs: characters, requests, length and file sizes.

Providers bill by input characters, and each chunk is one request, so these two are exact. Length
and size are rough: they assume a speaking rate (about 15 characters a second for English at
speed 1.0; far fewer for CJK text, where each character carries more).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from echobook_server.tts.text import DEFAULT_MAX_CHARS, Chapter, prepare_chapter

DEFAULT_CHARS_PER_SECOND = 15.0


def _bitrate_bps(bitrate: str) -> int:
    text = bitrate.strip().lower()
    if text.endswith("k"):
        return int(float(text[:-1]) * 1000)
    return int(text)


@dataclass(frozen=True)
class Estimate:
    chapters: int
    empty_chapters: int
    characters: int
    requests: int
    duration_seconds: int
    mp3_bytes: int
    m4b_bytes: int
    cost: Decimal | None


def estimate(
    chapters: Sequence[Chapter],
    *,
    max_chunk_chars: int = DEFAULT_MAX_CHARS,
    read_titles: bool = True,
    speed: float = 1.0,
    chars_per_second: float = DEFAULT_CHARS_PER_SECOND,
    mp3_bitrate: str = "64k",
    m4b_bitrate: str = "64k",
    price_per_million_chars: Decimal | None = None,
) -> Estimate:
    """Estimate a generation. ``price_per_million_chars`` is the provider's price, in whatever
    currency the admin entered it; without it ``cost`` is ``None`` (self-hosted, say)."""
    if speed <= 0 or chars_per_second <= 0:
        raise ValueError("speed and chars_per_second must be positive")
    prepared = [
        prepare_chapter(i, c, max_chars=max_chunk_chars, read_title=read_titles)
        for i, c in enumerate(chapters)
    ]
    characters = sum(p.characters for p in prepared)
    seconds = round(characters / (chars_per_second * speed))
    cost = None
    if price_per_million_chars is not None:
        cost = (price_per_million_chars * characters / Decimal(1_000_000)).quantize(
            Decimal("0.0001")
        )
    return Estimate(
        chapters=len(prepared),
        empty_chapters=sum(1 for p in prepared if p.is_empty),
        characters=characters,
        requests=sum(len(p.chunks) for p in prepared),
        duration_seconds=seconds,
        mp3_bytes=seconds * _bitrate_bps(mp3_bitrate) // 8,
        m4b_bytes=seconds * _bitrate_bps(m4b_bitrate) // 8,
        cost=cost,
    )
