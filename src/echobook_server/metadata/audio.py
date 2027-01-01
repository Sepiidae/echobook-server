"""Audio: tags, duration and cover art through tinytag (MIT); chapters through small parsers of
our own (MP4 chapter track and `chpl`, ID3 CHAP, Vorbis CHAPTERnnn comments).

Audiobook tag conventions follow Audiobookshelf: the album is the book title, the album artist
(or artist) the author, the composer the narrator when no narrator tag exists, and
movement name/number (MVNM/MVIN) or `series`/`series-part` the series."""

import itertools
import re
from typing import IO

from tinytag import TinyTag, TinyTagException

from . import id3, mp4, text
from .model import Chapter, Confidence, Cover, Extracted, FieldSource, Format, TocEntry
from .safety import Budget, Deadline, ExtractionError, Limits

HIGH = Confidence.EMBEDDED
_SOURCES = {
    Format.MP3: "id3",
    Format.M4B: "mp4",
    Format.M4A: "mp4",
    Format.FLAC: "vorbis",
    Format.OGG: "vorbis",
    Format.OPUS: "vorbis",
}


def _other(tag: TinyTag, *keys: str) -> str | None:
    for key in keys:
        values = tag.other.get(key)
        if values:
            for value in values:
                cleaned = text.clean(value)
                if cleaned:
                    return cleaned
    return None


_VORBIS_TIME = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$")


def _vorbis_chapters(tag: TinyTag, limits: Limits, duration: float | None) -> list[Chapter]:
    chapters: list[Chapter] = []
    for key, values in tag.other.items():
        match = re.fullmatch(r"chapter(\d{1,4})", key)
        if not match or not values:
            continue
        time = _VORBIS_TIME.match(values[0].strip())
        if not time:
            continue
        start = int(time.group(1)) * 3600 + int(time.group(2)) * 60 + float(time.group(3))
        name = _other(tag, f"{key}name") or f"Chapter {int(match.group(1))}"
        chapters.append(Chapter(title=name, start=round(start, 3)))
        if len(chapters) >= limits.max_chapters:
            break
    chapters.sort(key=lambda c: c.start)
    for current, following in itertools.pairwise(chapters):
        current.end = following.start
    if chapters and duration:
        chapters[-1].end = round(duration, 3)
    return chapters


def extract_audio(
    out: Extracted, fh: IO[bytes], limits: Limits, budget: Budget, deadline: Deadline
) -> None:
    source = _SOURCES.get(out.format, "tags")
    fh.seek(0)
    try:
        tag = TinyTag.get(file_obj=fh, image=True)  # type: ignore[arg-type]
    except (TinyTagException, OSError, ValueError) as exc:
        raise ExtractionError(f"audio tags unreadable ({exc})") from exc
    deadline.check()

    duration = tag.duration if tag.duration and tag.duration > 0 else None
    moov: bytes | None = None
    ilst: dict[bytes, str] = {}
    if out.format in (Format.M4A, Format.M4B):
        try:
            moov = mp4.read_moov(fh, limits)
            budget.take(len(moov))
            ilst = mp4.ilst_strings(moov)
            duration = duration or mp4.movie_duration(moov)
        except ExtractionError as exc:
            out.warn(f"MP4: {exc}")
    if duration:
        out.duration = round(duration, 3)
        out.sources["duration"] = FieldSource(source=source, confidence=1.0)

    album = text.clean(tag.album)
    title = text.clean(tag.title)
    if album:
        out.offer("title", album, source, HIGH)
    if title:
        out.offer("title", title, source, HIGH - 0.1 if album else Confidence.DERIVED + 0.1)

    subtitle = _other(tag, "subtitle")
    extra = id3.Id3Extra()
    if out.format == Format.MP3:
        try:
            extra = id3.read(fh, limits, duration)
        except ExtractionError as exc:
            out.warn(f"ID3: {exc}")
        subtitle = subtitle or extra.subtitle
    out.offer("subtitle", subtitle, source, HIGH)

    if tag.albumartist:
        people = [text.person(n, "aut") for n in text.split_people(tag.albumartist)]
        out.offer("authors", people, source, HIGH)
    if tag.artist:
        people = [text.person(n, "aut") for n in text.split_people(tag.artist)]
        out.offer("authors", people, source, HIGH - 0.05)

    narrator = _other(tag, "narrator", "narratedby", "reader", "performer") or text.clean(
        ilst.get(b"\xa9nrt")
    )
    if narrator:
        people = [text.person(n, "nrt") for n in text.split_people(narrator)]
        out.offer("narrators", people, source, HIGH)
    elif tag.composer:
        people = [text.person(n, "nrt") for n in text.split_people(tag.composer)]
        out.offer("narrators", people, f"{source}:composer", Confidence.DERIVED)

    series = _other(tag, "series", "movement_name", "mvnm")
    series_part = _other(tag, "series-part", "series_part", "seriespart", "movement", "mvin")
    if series:
        name, index = text.series(series)
        out.offer("series", name, source, HIGH)
        out.offer("series_index", text.number(series_part) or index, source, HIGH)
    else:
        grouping = _other(tag, "grouping")
        if grouping:
            name, index = text.series(grouping)
            out.offer("series", name, f"{source}:grouping", Confidence.DERIVED)
            out.offer("series_index", index, f"{source}:grouping", Confidence.DERIVED)

    out.offer("language", text.language(_other(tag, "language")), source, HIGH)
    out.offer("publisher", _other(tag, "publisher", "label", "organization"), source, HIGH)
    date, year = text.date(tag.year)
    out.offer("date", date, source, HIGH)
    out.offer("year", year, source, HIGH)
    description = _other(tag, "description", "summary", "synopsis") or text.clean(ilst.get(b"ldes"))
    if description:
        out.offer("description", text.strip_html(description), source, HIGH)
    elif tag.comment:
        out.offer("description", text.strip_html(tag.comment), source, Confidence.DERIVED)
    if tag.genre:
        genres = [g.strip() for g in re.split(r"[;/,]", tag.genre) if g.strip()]
        out.offer("subjects", list(dict.fromkeys(genres)), source, HIGH)

    found_asin = text.asin(_other(tag, "asin", "audible_asin", "audibleasin") or "")
    if found_asin:
        out.offer_identifier("asin", found_asin, source, HIGH)
    found_isbn = text.isbn(_other(tag, "isbn") or "")
    if found_isbn:
        out.offer_identifier("isbn", found_isbn, source, HIGH)

    deadline.check()
    chapters: list[Chapter] = []
    try:
        if moov is not None:
            chapters = mp4.chapters(fh, moov, limits, deadline, duration)
        elif out.format == Format.MP3:
            chapters = extra.chapters
        elif out.format in (Format.FLAC, Format.OGG, Format.OPUS):
            chapters = _vorbis_chapters(tag, limits, duration)
    except ExtractionError as exc:
        out.warn(f"chapters: {exc}")
    if chapters:
        out.chapters = chapters
        out.sources["chapters"] = FieldSource(source=source, confidence=HIGH)
        out.toc = [TocEntry(title=c.title, start=c.start) for c in chapters]
        out.sources["toc"] = FieldSource(source=source, confidence=HIGH)

    image = tag.images.front_cover or tag.images.any
    if image is not None and image.data:
        if len(image.data) > limits.max_entry_bytes:
            out.warn("embedded cover is too large; ignored")
        else:
            budget.take(len(image.data))
            media_type = image.mime_type or _sniff_image(image.data)
            out.cover = Cover(data=image.data, media_type=media_type, source=f"{source}:picture")
            out.sources["cover"] = FieldSource(source=f"{source}:picture", confidence=HIGH)


def _sniff_image(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"
