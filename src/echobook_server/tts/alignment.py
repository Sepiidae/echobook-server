"""Point the generated alignment at the book's spine items.

The engine's segments count characters in each chapter's text, which is made of pieces of
spine items (``extract.Piece``) joined by ``PIECE_SEPARATOR``. Read-along counts characters in
each spine item's own plain text (``readalong.text``), so each text segment is moved into its
spine item: it gets ``href`` (the spine item's entry path), ``spine`` (its index in the package's
spine) and ``char_start``/``char_end`` in that item's text. A segment that crosses from one spine
item into the next is split there, its time shared by characters. The alignment also lists the
spine items it covers with their text lengths (``spine_items``), so a client that counts
differently can scale. Chapters without pieces (PDF) are left as they are.
"""

from typing import Any

from .extract import PIECE_SEPARATOR

OFFSETS = "spine"  # alignment["offsets"]: segments point into spine items


def to_spine(alignment: dict[str, Any], chapters: list[dict[str, Any]]) -> dict[str, Any]:
    """Rewrite ``alignment`` (as the engine wrote it) in place and return it. ``chapters`` are
    the chapters the engine spoke, in order, each with its ``pieces``."""
    items: dict[int, dict[str, Any]] = {}
    for spoken, chapter in zip(alignment.get("chapters", []), chapters, strict=True):
        pieces = chapter.get("pieces") or []
        if not pieces:
            continue
        spans: list[tuple[int, int, dict[str, Any]]] = []
        position = 0
        for piece in pieces:
            length = piece["end"] - piece["start"]
            spans.append((position, position + length, piece))
            position += length + len(PIECE_SEPARATOR)
            items.setdefault(
                piece["spine"],
                {"spine": piece["spine"], "href": piece["href"], "text_length": piece["length"]},
            )
        segments: list[dict[str, Any]] = []
        for segment in spoken.get("segments", []):
            if segment.get("kind") != "text":
                segments.append(segment)
                continue
            a, b = segment["char_start"], segment["char_end"]
            parts = [
                (max(a, lo), min(b, hi), lo, piece)
                for lo, hi, piece in spans
                if min(b, hi) > max(a, lo)
            ]
            total = sum(end - start for start, end, _, _ in parts)
            begin, duration, done = segment["start_ms"], segment["end_ms"] - segment["start_ms"], 0
            for start, end, lo, piece in parts:
                first = begin + round(duration * done / total)
                done += end - start
                segments.append(
                    {
                        "kind": "text",
                        "href": piece["href"],
                        "spine": piece["spine"],
                        "char_start": piece["start"] + start - lo,
                        "char_end": piece["start"] + end - lo,
                        "start_ms": first,
                        "end_ms": begin + round(duration * done / total),
                    }
                )
        spoken["segments"] = segments
    if items:
        alignment["offsets"] = OFFSETS
        alignment["spine_items"] = [items[k] for k in sorted(items)]
    return alignment
