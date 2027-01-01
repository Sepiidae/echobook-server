"""Lenient readers for JSON values from a source: wrong types become None, never an exception."""

from datetime import UTC, datetime
from typing import Any

MAX_TEXT = 100_000
"""Longest string kept (descriptions); longer ones are cut."""


def text(value: Any, *, limit: int = MAX_TEXT) -> str | None:
    """A stripped, non-empty string, or None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    value = value.replace("\x00", "").strip()
    return value[:limit] or None


def integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, str):
        try:
            result = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return result if result == result and abs(result) != float("inf") else None


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def iso_datetime(value: Any) -> datetime | None:
    """An ISO 8601 date-time (a trailing `Z` allowed); naive ones are taken as UTC."""
    raw = text(value, limit=64)
    if raw is None:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.year <= 1:
        return None  # .NET's DateTime.MinValue, "0001-01-01T00:00:00", means "never"
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def epoch_ms(value: Any) -> datetime | None:
    """Milliseconds since 1970 (Audiobookshelf's timestamps)."""
    ms = number(value)
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def fraction(value: Any) -> float | None:
    """A 0..1 fraction, clamped."""
    result = number(value)
    if result is None:
        return None
    return min(1.0, max(0.0, result))
