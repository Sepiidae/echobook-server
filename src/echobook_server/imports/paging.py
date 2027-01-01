"""Walking paginated APIs without trusting them to end.

A hostile or buggy server can return the same page forever, claim there is always a next page,
or send pages that never shrink. `paginate` stops at an empty page, at the declared total, and
raises PaginationLoop when a page repeats one already seen or the page count passes a cap.
Memory stays flat: it remembers a short digest per page, not the items.
"""

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from .models import PaginationLoop

T = TypeVar("T")

DEFAULT_MAX_PAGES = 100_000


@dataclass(frozen=True, slots=True)
class Page[T]:
    items: Sequence[T]
    keys: Sequence[str]
    """A stable id for each item, used to spot repeated pages."""
    has_more: bool | None = None
    """What the server says; None if it only says through `total` or an empty page."""
    total: int | None = None
    next_cursor: str | None = None
    """For cursor-paginated APIs: what to pass to the next fetch."""


def _digest(keys: Sequence[str]) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    for key in keys:
        h.update(key.encode("utf-8", "surrogatepass"))
        h.update(b"\x00")
    return h.digest()


async def paginate[T](
    fetch: Callable[[int, str | None], Awaitable[Page[T]]],
    *,
    first: int = 0,
    max_pages: int = DEFAULT_MAX_PAGES,
    what: str = "items",
) -> AsyncIterator[T]:
    """Yield every item of every page. `fetch(number, cursor)` gets the page number (counting
    from `first`) and the previous page's `next_cursor`."""
    seen: set[bytes] = set()
    cursors: set[str] = set()
    yielded = 0
    cursor: str | None = None
    number = first
    for _ in range(max_pages):
        page = await fetch(number, cursor)
        if not page.items:
            return
        digest = _digest(page.keys)
        if digest in seen:
            raise PaginationLoop(f"the source repeated a page of {what}")
        seen.add(digest)
        for item in page.items:
            yield item
        yielded += len(page.items)
        if page.has_more is False:
            return
        if page.total is not None and yielded >= page.total:
            return
        if page.next_cursor is not None:
            if page.next_cursor in cursors:
                raise PaginationLoop(f"the source repeated a cursor for {what}")
            cursors.add(page.next_cursor)
        elif cursor is not None:
            return
        cursor = page.next_cursor
        number += 1
    raise PaginationLoop(f"more than {max_pages} pages of {what}")
