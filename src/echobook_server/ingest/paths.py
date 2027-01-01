"""Names that come from users and from files are untrusted. Everything that turns one into a path
goes through here: no separators, no `..`, no drive letters, nothing Windows refuses."""

import posixpath
import re

_UNSAFE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)
MAX_PART = 120
MAX_DEPTH = 8
MAX_PATH = 500  # ingest_file.path holds 512


def safe_name(value: str, fallback: str = "file") -> str:
    """One file or folder name, safe on every operating system, at most MAX_PART characters
    (keeping the extension)."""
    name = _UNSAFE.sub("_", value).strip().strip(".").strip()
    if _WINDOWS_RESERVED.match(name):
        name = f"_{name}"
    if len(name) > MAX_PART:
        stem, ext = posixpath.splitext(name)
        ext = ext if len(ext) <= 16 else ""
        name = stem[: MAX_PART - len(ext)].rstrip(" .") + ext
    return name or fallback


def safe_relpath(value: str, fallback: str = "file") -> str:
    """A relative path ('CD 1/01.mp3') from a name a user or an archive gave: both kinds of
    separator split it, and empty, `.` and `..` parts are dropped, so it can only ever point
    inside the folder it is joined to."""
    parts = [p for p in re.split(r"[/\\]+", value) if p.strip() not in ("", ".", "..")]
    parts = [safe_name(p) for p in parts][-MAX_DEPTH:]
    while len(parts) > 1 and len("/".join(parts)) > MAX_PATH:
        parts.pop(0)  # the innermost folders say the most
    return "/".join(parts) or fallback


def with_suffix_number(path: str, n: int) -> str:
    """'a/Title.epub', 2 -> 'a/Title (2).epub'."""
    folder, name = posixpath.split(path)
    stem, ext = posixpath.splitext(name)
    if not stem:
        stem, ext = name, ""
    numbered = f"{stem} ({n}){ext}"
    return posixpath.join(folder, numbered) if folder else numbered


def stays_inside(path: str) -> bool:
    """Whether a relative path, joined to a folder, stays within it (belt and braces: every path
    is built from cleaned names already)."""
    return (
        bool(path)
        and not path.startswith(("/", "\\"))
        and ".." not in re.split(r"[/\\]", path)
        and ":" not in path.split("/", 1)[0]
    )
