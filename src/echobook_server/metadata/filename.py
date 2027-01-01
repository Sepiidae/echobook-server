"""Guesses from the file and folder names, used for fields the file itself did not fill.

Recognised shapes include `Author/Series/01 - Title.ext`, `Author/Title.ext`,
`Author - Title.ext`, `Author - Series 3 - Title.ext`, `Title (Series #3).ext`, and ISBNs or ASINs
in brackets."""

import re
from pathlib import PurePosixPath

from . import text
from .model import Confidence, Extracted

SOURCE = "filename"
FOLDER = "folder"
CONF = Confidence.FILENAME

_NOISE = re.compile(
    r"\s*[\(\[](?:unabridged|abridged|retail|epub|pdf|mp3|m4b|audiobook|ebook|\d{3,4}p)[\)\]]\s*",
    re.IGNORECASE,
)
_BRACKETED = re.compile(r"\s*[\(\[\{]([^\)\]\}]{0,40})[\)\]\}]\s*")
_NUMBERED = re.compile(
    r"^(?:book|vol(?:ume)?\.?|part|no\.?|#)?\s*(\d{1,4}(?:\.\d{1,2})?)\s*(?:[-._)]|\s-\s)\s*(.+)$",
    re.IGNORECASE,
)
_IN_SERIES = re.compile(
    r"^(?P<title>.+?)\s*[\(\[](?P<series>[^\)\]]+?)[,\s]*(?:#|book\s*|vol\.?\s*)(?P<index>\d+(?:\.\d+)?)[\)\]]$",
    re.IGNORECASE,
)


def _looks_like_name(value: str) -> bool:
    words = value.replace(",", " ").split()
    return 1 <= len(words) <= 5 and not any(ch.isdigit() for ch in value)


def _tidy(value: str) -> str:
    if " " not in value and value.count("_") + value.count(".") >= 2:
        value = value.replace("_", " ").replace(".", " ")
    return " ".join(value.replace("_", " ").split()).strip(" -.")


def guess(out: Extracted, name: str) -> None:
    """Offer low-confidence values from a path such as 'Author/Series/01 - Title.epub'."""
    parts = [p for p in PurePosixPath(name.replace("\\", "/")).parts if p not in ("/", ".", "..")]
    if not parts:
        return
    stem = parts[-1]
    if "." in stem:
        head, ext = stem.rsplit(".", 1)
        if 1 <= len(ext) <= 5 and ext.isalnum() and head:
            stem = head
    folders = [_tidy(f) for f in parts[:-1][-2:]]

    stem = _NOISE.sub(" ", stem)
    for token in _BRACKETED.findall(stem):
        found_isbn = text.isbn(token)
        found_asin = text.asin(token)
        if found_isbn:
            out.offer_identifier("isbn", found_isbn, SOURCE, CONF)
        elif found_asin:
            out.offer_identifier("asin", found_asin, SOURCE, CONF)
        else:
            continue
        stem = stem.replace(token, "")
    stem = _tidy(re.sub(r"[\(\[\{]\s*[\)\]\}]", "", stem))

    author: str | None = None
    series: str | None = None
    index: float | None = None
    title = stem

    pieces = [p.strip() for p in re.split(r"\s+-\s+", stem) if p.strip()]
    numbered = _NUMBERED.match(stem)
    if numbered:
        index = float(numbered.group(1))
        title = numbered.group(2).strip()
    elif len(pieces) == 2:
        author, title = pieces
    elif len(pieces) >= 3:
        author, middle, title = pieces[0], pieces[1], " - ".join(pieces[2:])
        series, index = text.series(middle)
        if index is None:
            match = re.match(r"^(.*?)\s*(\d+(?:\.\d+)?)$", middle)
            if match and match.group(1):
                series, index = match.group(1), float(match.group(2))

    in_series = _IN_SERIES.match(title)
    if in_series:
        title = in_series.group("title").strip()
        series = series or in_series.group("series").strip()
        index = index if index is not None else float(in_series.group("index"))

    folder_author: str | None = None
    if len(folders) == 2:
        folder_author, folder_series = folders
        if folder_series.lower() != title.lower():
            series = series or text.series(folder_series)[0]
    elif len(folders) == 1:
        folder = folders[0]
        if " - " in folder:
            folder_author = folder.split(" - ", 1)[0]
        elif _looks_like_name(folder):
            folder_author = folder

    out.offer("title", title or None, SOURCE, CONF)
    names = author or folder_author
    if names and _looks_like_name(names.replace("&", " ").replace(";", " ")[:60]):
        origin = SOURCE if author else FOLDER
        out.offer(
            "authors", [text.person(n, "aut") for n in text.split_people(names)], origin, CONF
        )
    if series:
        out.offer("series", series, SOURCE if not folder_author else FOLDER, CONF)
        out.offer("series_index", index, SOURCE, CONF)
