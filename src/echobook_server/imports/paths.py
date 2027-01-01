"""Paths a source gives us are untrusted: keep them inside the library root.

`safe_join` refuses absolute paths, drive letters, `..`, NUL bytes and anything that resolves
(through symlinks anywhere along the way) outside the root. `open_inside` re-checks at open time
and opens without following a final symlink, so a file swapped for a link after the check is
refused too.
"""

import asyncio
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path, PurePosixPath, PureWindowsPath

from .models import ResponseTooLarge, UnsafePath

CHUNK = 256 * 1024


def safe_join(root: Path, relative: str) -> Path:
    """`root / relative`, or UnsafePath if it would leave `root`. Need not exist."""
    if not relative or "\x00" in relative:
        raise UnsafePath("empty path or NUL byte in a path from the source")
    if PurePosixPath(relative).is_absolute() or PureWindowsPath(relative).anchor:
        raise UnsafePath("absolute path from the source")
    parts = relative.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise UnsafePath("path from the source climbs out with '..'")
    base = root.resolve(strict=True)
    candidate = (base / "/".join(p for p in parts if p not in ("", "."))).resolve(strict=False)
    if candidate != base and not candidate.is_relative_to(base):
        raise UnsafePath("path from the source leads outside the library (symlink?)")
    return candidate


def check_inside(root: Path, path: Path) -> Path:
    """Re-check an already joined path (it may have changed on disk since)."""
    base = root.resolve(strict=True)
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(base):
        raise UnsafePath("file leads outside the library (symlink?)")
    return resolved


def open_inside(root: Path, path: Path) -> int:
    """A read-only file descriptor for a regular file inside `root`."""
    resolved = check_inside(root, path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError as exc:
        raise UnsafePath(f"cannot open a file from the library ({exc.strerror})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafePath("not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


async def read_chunks(root: Path, path: Path, *, max_bytes: int) -> AsyncIterator[bytes]:
    """Stream a file inside `root`, raising ResponseTooLarge past `max_bytes`."""
    fd = open_inside(root, path)
    with os.fdopen(fd, "rb") as fh:
        total = 0
        while True:
            chunk = await asyncio.to_thread(fh.read, CHUNK)
            if not chunk:
                return
            total += len(chunk)
            if total > max_bytes:
                raise ResponseTooLarge(f"file is over the {max_bytes}-byte limit")
            yield chunk
