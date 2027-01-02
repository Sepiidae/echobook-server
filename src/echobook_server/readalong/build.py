"""Build a book's sync map (the `sync.json` document) from the best source it has.

The document (version 1)::

    {
      "version": 1,
      "source": "media_overlay" | "generated",
      "confidence": "exact",
      "text_file_id": "<the EPUB's file id>",
      "tracks": [{"file_id": "...", "entry": "OEBPS/audio/c1.mp3" | null}],
      "anchors": [
        {"audio": {"file_id": "...", "entry": "..." | null, "ms": 0, "end_ms": 1200},
         "text": {"file_id": "...", "href": "OEBPS/c1.xhtml", "spine": 2,
                  "fragment": "s1" | null, "char": null | 0, "char_end": null | 57}}
      ],
      "chapters": [{"spine": 2, "href": "OEBPS/c1.xhtml", "text_length": 5120}]
    }

Anchors are sorted by audio time across the tracks, in track order. `audio.entry` is set when
the audio lives inside the EPUB (Media Overlays): fetch it with the entries endpoint. Text is
addressed by the spine item's entry path (`href`) and either the SMIL `fragment` id (Media
Overlays) or `char`..`char_end`, a character range in the spine item's plain text (generated
audio; the plain text is the block texts with whitespace collapsed, joined by a blank line, as the
native clients' locators count it). `chapters` gives the length the server counted per spine
item, so a client whose plain text differs can scale the offsets.

Everything here is synchronous and runs in a worker thread."""

import json
import posixpath
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..metadata.model import AUDIO_FORMATS, Format
from ..metadata.safety import ExtractionError, SafeZip
from . import smil
from .package import Package, read_package

VERSION = 1
MAX_ANCHORS = 100_000
MAX_SMIL_FILES = 2_000
MAX_ALIGNMENT_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class FileInfo:
    id: uuid.UUID
    name: str
    format: str
    position: int


@dataclass
class Inputs:
    """What the job gathered: the book's files, its EPUB opened, and alignment.json if any."""

    files: list[FileInfo]
    epub: FileInfo
    archive: SafeZip
    alignment: bytes | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def audio(self) -> list[FileInfo]:
        return sorted(
            (f for f in self.files if f.format in {a.value for a in AUDIO_FORMATS}),
            key=lambda f: (f.position, f.name),
        )


type SourceBuilder = Callable[[Inputs, Package], dict[str, Any] | None]


def _text(epub: FileInfo, package: Package, href: str) -> dict[str, Any] | None:
    spine = package.spine_index(href)
    if spine is None:
        return None
    return {"file_id": str(epub.id), "href": package.spine[spine].href, "spine": spine}


def _document(
    source: str, inputs: Inputs, tracks: list[dict[str, Any]], anchors: list[Any]
) -> dict[str, Any]:
    order = {(t["file_id"], t["entry"]): n for n, t in enumerate(tracks)}
    anchors.sort(
        key=lambda a: (order[(a["audio"]["file_id"], a["audio"]["entry"])], a["audio"]["ms"])
    )
    return {
        "version": VERSION,
        "source": source,
        "confidence": "exact",
        "text_file_id": str(inputs.epub.id),
        "tracks": tracks,
        "anchors": anchors,
        "chapters": [],
    }


def from_media_overlays(inputs: Inputs, package: Package) -> dict[str, Any] | None:
    """One anchor per `<par>` of the EPUB's own Media Overlays. The audio is inside the EPUB."""
    archive, epub = inputs.archive, inputs.epub
    tracks: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    anchors: list[dict[str, Any]] = []
    done: set[str] = set()
    for item in package.spine:
        smil_item = package.items.get(item.media_overlay or "")
        if smil_item is None or smil_item["path"] in done:
            continue
        if len(done) >= MAX_SMIL_FILES:
            raise ExtractionError("the book has too many Media Overlay documents")
        done.add(smil_item["path"])
        path = archive.find(smil_item["path"])
        if path is None:
            inputs.warnings.append(f"missing Media Overlay {smil_item['path']!r}")
            continue
        try:
            data = archive.read(path, archive.limits.max_xml_bytes)
            clips = smil.parse_smil(data, path, MAX_ANCHORS - len(anchors))
        except ExtractionError as exc:
            inputs.warnings.append(f"Media Overlay {path!r}: {exc}")
            continue
        for clip in clips:
            text = _text(epub, package, clip.text)
            audio = archive.find(clip.audio)
            if text is None or audio is None:
                continue
            if audio not in seen:
                seen[audio] = len(tracks)
                tracks.append({"file_id": str(epub.id), "entry": audio})
            text["fragment"] = clip.fragment
            anchors.append(
                {
                    "audio": {
                        "file_id": str(epub.id),
                        "entry": audio,
                        "ms": clip.begin_ms,
                        "end_ms": clip.end_ms,
                    },
                    "text": text,
                }
            )
    if not anchors:
        return None
    return _document("media_overlay", inputs, tracks, anchors)


def _name(path: str) -> str:
    return posixpath.basename(path.replace("\\", "/"))


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def from_alignment(inputs: Inputs, package: Package) -> dict[str, Any] | None:
    """From EchoBook's generated `alignment.json` (tts/engine.py, version 1), matched to the
    book's audio: one audio file is the M4B (chapters start at `m4b_start_ms`); several are the
    chapter MP3s, matched by name, else taken in order. With `"offsets": "spine"`
    (tts/alignment.py) each text segment names its own spine item (`href`) and counts characters
    in that item's plain text (readalong/text.py); otherwise the chapter's `href` is used."""
    if inputs.alignment is None or len(inputs.alignment) > MAX_ALIGNMENT_BYTES:
        return None
    audio = inputs.audio
    if not audio:
        return None
    try:
        data = json.loads(inputs.alignment)
    except (ValueError, RecursionError):
        inputs.warnings.append("alignment.json isn't valid JSON")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("chapters"), list):
        inputs.warnings.append("alignment.json has no chapters")
        return None
    if not isinstance(data.get("version"), int) or data["version"] > 1:
        inputs.warnings.append("alignment.json is a version this server can't read")
        return None
    m4b = data.get("m4b") if isinstance(data.get("m4b"), str) else None
    by_name = {_name(f.name).casefold(): f for f in audio}
    single: FileInfo | None = None
    if m4b and _name(m4b).casefold() in by_name:
        single = by_name[_name(m4b).casefold()]
    elif len(audio) == 1:
        single = audio[0]
    linear = [n for n, s in enumerate(package.spine) if s.linear]
    epub = inputs.epub
    anchors: list[dict[str, Any]] = []
    chapters: list[dict[str, Any]] = []
    used: list[FileInfo] = []
    audible = [c for c in data["chapters"] if isinstance(c, dict) and c.get("segments")]
    places: dict[str, dict[str, Any] | None] = {}

    def place(href: str) -> dict[str, Any] | None:
        if href not in places:
            places[href] = _text(epub, package, href) or _text(
                epub, package, posixpath.join(posixpath.dirname(package.opf), href.split("#")[0])
            )
        return places[href]

    # Offsets per spine item (tts/alignment.py): each text segment names its spine item, and
    # the spine items' lengths are listed once.
    per_spine = data.get("offsets") == "spine"
    if per_spine:
        for item in data.get("spine_items") or []:
            if not isinstance(item, dict) or not isinstance(item.get("href"), str):
                continue
            text = place(item["href"])
            length = _int(item.get("text_length"))
            if text is not None and length is not None:
                chapters.append(
                    {"spine": text["spine"], "href": text["href"], "text_length": length}
                )
    for n, chapter in enumerate(audible):
        href = chapter.get("href")
        if isinstance(href, str) and href:
            text = place(href)
        else:
            index = _int(chapter.get("index"))
            spine = linear[index] if index is not None and index < len(linear) else None
            text = _text(epub, package, package.spine[spine].href) if spine is not None else None
        if text is None and not per_spine:
            continue
        if single is not None:
            target, base = single, _int(chapter.get("m4b_start_ms"))
            if base is None:
                continue
        else:
            mp3 = chapter.get("mp3")
            found = by_name.get(_name(mp3).casefold()) if isinstance(mp3, str) else None
            target = found or (audio[n] if n < len(audio) else None)  # type: ignore[assignment]
            base = 0
            if target is None:
                continue
        length = _int(chapter.get("text_length"))
        if length is not None and text is not None and not per_spine:
            chapters.append({"spine": text["spine"], "href": text["href"], "text_length": length})
        for segment in chapter["segments"]:
            if not isinstance(segment, dict) or segment.get("kind") == "title":
                continue
            where = text
            if per_spine:
                own = segment.get("href")
                where = place(own) if isinstance(own, str) and own else None
            if where is None:
                continue
            keys = ("char_start", "char_end", "start_ms", "end_ms")
            values = [_int(segment.get(k)) for k in keys]
            if any(v is None for v in values):
                continue
            char_start, char_end, start_ms, end_ms = (v or 0 for v in values)
            if target not in used:
                used.append(target)
            anchors.append(
                {
                    "audio": {
                        "file_id": str(target.id),
                        "entry": None,
                        "ms": base + start_ms,
                        "end_ms": base + max(end_ms, start_ms),
                    },
                    "text": {
                        **where,
                        "fragment": None,
                        "char": char_start,
                        "char_end": max(char_end, char_start),
                    },
                }
            )
            if len(anchors) > MAX_ANCHORS:
                raise ExtractionError(f"the alignment has more than {MAX_ANCHORS} segments")
    if not anchors:
        inputs.warnings.append("alignment.json doesn't match this book's EPUB or audio")
        return None
    used.sort(key=lambda f: audio.index(f))
    tracks = [{"file_id": str(f.id), "entry": None} for f in used]
    document = _document("generated", inputs, tracks, anchors)
    document["chapters"] = chapters
    return document


# Best first. Forced alignment and chapter alignment will go here (see the package docstring).
SOURCES: list[tuple[str, SourceBuilder]] = [
    ("media_overlay", from_media_overlays),
    ("generated", from_alignment),
]


def build(inputs: Inputs) -> dict[str, Any] | None:
    """The sync map from the first source that gives one, or None."""
    package = read_package(inputs.archive)
    for _, builder in SOURCES:
        document = builder(inputs, package)
        if document is not None:
            return document
    return None


def is_epub(info: FileInfo) -> bool:
    return info.format == Format.EPUB.value
