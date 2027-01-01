"""Small text helpers: author sort names, ISBNs, dates, series strings and natural sorting."""

import html
import re

from .model import Person

_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v", "phd", "ph.d.", "md", "m.d."}
_PARTICLES = {"van", "von", "de", "der", "den", "di", "da", "del", "della", "la", "le", "du", "st."}


def clean(value: object) -> str | None:
    """Collapse whitespace; None for empty values."""
    if value is None:
        return None
    text = " ".join(str(value).replace("\x00", "").split())
    return text or None


def sort_name(name: str) -> str:
    """'Ursula K. Le Guin' -> 'Le Guin, Ursula K.'; names with a comma are kept as they are."""
    name = " ".join(name.split())
    if "," in name or " " not in name:
        return name
    words = name.split(" ")
    suffix: list[str] = []
    while len(words) > 2 and words[-1].lower() in _SUFFIXES:
        suffix.insert(0, words.pop())
    last = [words.pop()]
    while len(words) > 1 and words[-1].lower() in _PARTICLES:
        last.insert(0, words.pop())
    result = f"{' '.join(last)}, {' '.join(words)}"
    if suffix:
        result += ", " + " ".join(suffix)
    return result


def unsort_name(name: str) -> str:
    """'Le Guin, Ursula K.' -> 'Ursula K. Le Guin' (only for a single comma)."""
    if name.count(",") == 1:
        last, first = (part.strip() for part in name.split(","))
        if first and last and first.lower().rstrip(".") not in {"jr", "sr", "phd", "md"}:
            return f"{first} {last}"
    return name


def person(name: str, role: str | None = None, file_as: str | None = None) -> Person:
    name = " ".join(name.split())
    return Person(
        name=name, sort_name=" ".join(file_as.split()) if file_as else sort_name(name), role=role
    )


def split_people(value: str) -> list[str]:
    """Split a tag value listing several people ('A; B', 'A & B', 'A and B', 'A, B C')."""
    value = value.strip()
    if not value:
        return []
    parts = re.split(r"\s*(?:;|/|&|\band\b|\n)\s*", value)
    names: list[str] = []
    for part in parts:
        # 'A B, C D' is two people; 'Tolkien, J. R. R.' is one.
        pieces = [p.strip() for p in part.split(",")]
        if len(pieces) > 1 and all(" " in p for p in pieces if p):
            names.extend(p for p in pieces if p)
        elif part.strip():
            names.append(unsort_name(part.strip()))
    seen: set[str] = set()
    unique = []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            unique.append(n)
    return unique


def isbn(value: str) -> str | None:
    """A valid ISBN-10 or ISBN-13 with separators removed, or None."""
    digits = re.sub(r"[^0-9Xx]", "", value.replace("urn:isbn:", "")).upper()
    if len(digits) == 10 and digits[:9].isdigit():
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(digits))
        return digits if total % 11 == 0 else None
    if len(digits) == 13 and digits.isdigit() and digits[:3] in {"978", "979"}:
        total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(digits))
        return digits if total % 10 == 0 else None
    return None


ASIN_RE = re.compile(r"^B[0-9A-Z]{9}$")


def asin(value: str) -> str | None:
    value = value.strip().upper()
    return value if ASIN_RE.match(value) else None


def date(value: str | None) -> tuple[str | None, int | None]:
    """Normalise a date to YYYY, YYYY-MM or YYYY-MM-DD, and its year."""
    if not value:
        return None, None
    value = value.strip()
    if value.startswith("D:"):  # PDF date: D:YYYYMMDDHHmmSS
        digits = re.match(r"\d*", value[2:10])
        found = digits.group(0) if digits else ""
        parts = [found[:4], found[4:6], found[6:8]]
        value = "-".join(p for i, p in enumerate(parts) if len(p) == (4 if i == 0 else 2))
    match = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", value)
    if not match:
        match = re.search(r"\b(1[5-9]\d\d|20\d\d)\b", value)
        if not match:
            return None, None
        return match.group(1), int(match.group(1))
    year = int(match.group(1))
    if year < 1000:
        return None, None
    parts = [p for p in match.groups() if p]
    if len(parts) > 1 and not 1 <= int(parts[1]) <= 12:
        parts = parts[:1]
    if len(parts) > 2 and not 1 <= int(parts[2]) <= 31:
        parts = parts[:2]
    return "-".join(parts), year


def number(value: str | None) -> float | None:
    """A series index ('3', '2.5', '03', 'Book 4')."""
    if not value:
        return None
    match = re.search(r"\d+(?:\.\d+)?", value)
    if not match:
        return None
    result = float(match.group(0))
    return result if 0 <= result < 100_000 else None


SERIES_RE = re.compile(
    r"^(?P<series>.+?)\s*(?:,|:|-)?\s*(?:#|\b(?:book|vol\.?|volume|part|no\.?)\s*)"
    r"(?P<index>\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


def series(value: str) -> tuple[str, float | None]:
    """'The Expanse, Book 3' / 'The Expanse #3' -> ('The Expanse', 3.0)."""
    value = " ".join(value.split())
    match = SERIES_RE.match(value)
    if match:
        return match.group("series").strip(" ,:-"), float(match.group("index"))
    return value, None


def strip_html(value: str | None) -> str | None:
    """Plain text from a description that may hold HTML."""
    if not value:
        return None
    text = re.sub(r"<\s*(br|/p|/div|/li)\s*/?>", "\n", value, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]{0,2000}>", "", text)
    text = html.unescape(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    result = "\n".join(line for line in lines if line)
    return result or None


def natural_key(value: str) -> list[tuple[int, int | str]]:
    """Sort 'page2' before 'page10'."""
    return [(0, int(p)) if p.isdigit() else (1, p.lower()) for p in re.split(r"(\d+)", value) if p]


def language(value: str | None) -> str | None:
    """A BCP 47 tag, lightly normalised ('en_US' -> 'en-US'); None for 'und' or junk."""
    if not value:
        return None
    value = value.strip().replace("_", "-")
    if not re.match(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$", value) or value.lower() == "und":
        return None
    head, *rest = value.split("-")
    return "-".join([head.lower(), *rest])
