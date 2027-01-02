"""Reading and listening progress, bookmarks and highlights: personal to each user, and only for
books they can still read.

Progress uses optimistic concurrency. A client sends the `updated_at` it last saw
(`base_updated_at`); the write is one conditional `UPDATE ... WHERE updated_at <= base`, so of two
devices writing from the same base only the first lands and the second gets `Stale` with the row
that won, to reconcile. A first write (no base) is an insert; if the row already exists, that is
stale too. `updated_at` is set by the server and strictly increases for a row.

Changes since a cursor (`?since=`) page by (`updated_at`, `id`). The cursor the server hands back
lags a few seconds behind its clock, so a write whose transaction commits late is still picked up
next time; a client may therefore see a row twice, and keeps whichever has the later
`updated_at`."""

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, true, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import db_now
from ..metadata.model import AUDIO_FORMATS
from ..models import Book, Bookmark, BookStatus, ReadingProgress, RefreshToken, User
from . import library, repos
from .auth import Conflict, InvalidInput
from .orgs import NotFound

LOCATOR_TYPES = ("epub", "pdf", "comic", "audio")
MAX_LOCATOR_BYTES = 4096
MAX_NOTE_CHARS = 10_000
MAX_TEXT_CHARS = 10_000
BOOKMARK_KINDS = ("bookmark", "highlight")
COLOR_NAMES = ("yellow", "green", "blue", "pink", "purple", "orange", "red", "grey")
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
SETTLE = timedelta(seconds=10)  # how far the `since` cursor lags behind the server's clock
TICK = timedelta(microseconds=1)
MAX_SKEW = timedelta(minutes=5)  # how far ahead of the server a client's base may be
_NIL = uuid.UUID(int=0)


class Stale(Exception):
    """The client's copy is older than the server's: here is the server's."""

    def __init__(self, current: ReadingProgress | Bookmark) -> None:
        super().__init__("a newer update is already saved")
        self.current = current


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def check_locator(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """A locator is stored as the client sent it. Only its `type` is checked, and its size."""
    if value is None:
        return None
    if value.get("type") not in LOCATOR_TYPES:
        raise InvalidInput(f"a locator's type must be one of {', '.join(LOCATOR_TYPES)}")
    if len(json.dumps(value, separators=(",", ":"))) > MAX_LOCATOR_BYTES:
        raise InvalidInput(f"a locator can be at most {MAX_LOCATOR_BYTES} bytes")
    return value


def check_color(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value.lower() in COLOR_NAMES:
        return value.lower()
    if _HEX_COLOR.fullmatch(value):
        return value.lower()
    raise InvalidInput(f"a colour is #rrggbb or one of {', '.join(COLOR_NAMES)}")


async def server_now(session: AsyncSession) -> datetime:
    """The database's clock, so every replica stamps and pages by the same time."""
    now = await session.scalar(select(db_now()))
    assert isinstance(now, datetime)
    return _aware(now)


def check_base(value: datetime | None, now: datetime) -> datetime | None:
    """A client's `base_updated_at`: refused if it is later than the server could have given
    out (a base in the future would lock every other device out)."""
    if value is None:
        return None
    base = _aware(value)
    if base > now + MAX_SKEW:
        raise InvalidInput("base_updated_at is in the future: send the updated_at you were given")
    return base


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def device_name(session: AsyncSession, family_id: str | None) -> str:
    """The name the device gave when it signed in (its refresh-token family)."""
    if not family_id:
        return ""
    try:
        family = uuid.UUID(family_id)
    except ValueError:
        return ""
    name = await session.scalar(
        select(RefreshToken.device_name).where(RefreshToken.family_id == family).limit(1)
    )
    return name or ""


# -- cursors -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Cursor:
    at: datetime
    id: uuid.UUID = _NIL

    def encode(self) -> str:
        return f"{self.at.astimezone(UTC).isoformat()}|{self.id}"

    @classmethod
    def decode(cls, value: str | None) -> "Cursor | None":
        """A cursor the server gave out, or a plain ISO 8601 time."""
        if not value:
            return None
        stamp, _, ident = value.partition("|")
        try:
            at = _aware(datetime.fromisoformat(stamp.strip().replace("Z", "+00:00")))
            return cls(at, uuid.UUID(ident) if ident else _NIL)
        except ValueError:
            raise InvalidInput(
                "`since` must be a cursor from the server or an ISO 8601 time"
            ) from None


def _after(model: Any, cursor: Cursor | None) -> Any:
    if cursor is None:
        return true()
    return or_(
        model.updated_at > cursor.at, and_(model.updated_at == cursor.at, model.id > cursor.id)
    )


def _page(
    rows: Sequence[Any], since: Cursor | None, limit: int, now: datetime
) -> tuple[list[Any], Cursor]:
    """The rows to send and where the next listing starts.

    A write can commit a little after it was stamped, so a row stamped just before the newest
    one seen may still be on its way. Rows stamped more than SETTLE ago are taken as final:
    a cursor may pass them, never newer ones. A partial page ends at the settle line, so what
    changed in the last SETTLE comes again next time (the client drops what it already has by
    `updated_at`). A full page is cut back to its settled rows; only when every row of a full
    page is newer than that (more than a page of changes within SETTLE) does the cursor move
    past the line, so paging always moves on."""
    settled = Cursor(now - SETTLE)
    line = (settled.at, settled.id)
    if len(rows) >= limit:
        final = [r for r in rows if (r.updated_at, r.id) <= line]
        chosen = final or list(rows)
        return chosen, Cursor(chosen[-1].updated_at, chosen[-1].id)
    if since is not None and (since.at, since.id) > line:
        return list(rows), since
    return list(rows), settled


async def readable_repo_ids(session: AsyncSession, user: User) -> list[uuid.UUID]:
    return [acc.repo.id for acc in await repos.visible_repos(session, user)]


# -- progress ----------------------------------------------------------------------------------


@dataclass
class ProgressIn:
    file_id: uuid.UUID | None = None
    locator: dict[str, Any] | None = None
    percent: float = 0.0
    base_updated_at: datetime | None = None
    audio_file_id: uuid.UUID | None = None
    audio_seconds: float | None = None
    audio_total_seconds: float | None = None
    finished: bool = False
    device_name: str = ""
    read_fraction: float | None = None  # set explicitly; else derived (see _fractions)
    listen_fraction: float | None = None


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


async def audio_seconds_of(session: AsyncSession, book_id: uuid.UUID) -> float | None:
    """The length of the book's audio, all files together, if known."""
    files = (await library.files_of(session, [book_id]))[book_id]
    formats = {f.value for f in AUDIO_FORMATS}
    total = sum(f.duration_ms or 0 for f in files if f.format in formats)
    return total / 1000 if total else None


async def _fractions(session: AsyncSession, book_id: uuid.UUID, data: ProgressIn) -> dict[str, Any]:
    """Which of the two Continue bars this save moves, and to where. A save that only says
    where the reader is in the text leaves the listening bar alone, and the other way round.

    - Reading: `read_fraction` if sent; else `percent` when the locator is a text one
      (epub, pdf, comic).
    - Listening: `listen_fraction` if sent; else `audio_total_seconds` over the book's audio
      length; else `percent` when the locator is an audio one."""
    out: dict[str, Any] = {}
    kind = (data.locator or {}).get("type")
    if data.read_fraction is not None:
        out["read_fraction"] = _clamp(data.read_fraction)
    elif kind in ("epub", "pdf", "comic"):
        out["read_fraction"] = data.percent
    if data.listen_fraction is not None:
        out["listen_fraction"] = _clamp(data.listen_fraction)
    elif data.audio_total_seconds is not None and (
        length := await audio_seconds_of(session, book_id)
    ):
        out["listen_fraction"] = _clamp(data.audio_total_seconds / length)
    elif kind == "audio":
        out["listen_fraction"] = data.percent
    return out


async def get_progress(session: AsyncSession, user: User, book_id: uuid.UUID) -> ReadingProgress:
    await library.book_access(session, user, book_id)
    row = await session.scalar(
        select(ReadingProgress)
        .where(ReadingProgress.user_id == user.id, ReadingProgress.book_id == book_id)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise NotFound()
    return row


async def _current(session: AsyncSession, user_id: uuid.UUID, book_id: uuid.UUID) -> Any:
    return await session.scalar(
        select(ReadingProgress)
        .where(ReadingProgress.user_id == user_id, ReadingProgress.book_id == book_id)
        .execution_options(populate_existing=True)
    )


async def put_progress(
    session: AsyncSession, user: User, book_id: uuid.UUID, data: ProgressIn
) -> ReadingProgress:
    """Save the user's place. The caller commits. Raises Stale when the client's base is older
    than what is saved (or it has no base and something is saved)."""
    await library.book_access(session, user, book_id)
    user_id = user.id  # a rollback below expires `user`
    locator = check_locator(data.locator)
    if not 0.0 <= data.percent <= 1.0:
        raise InvalidInput("percent is from 0 to 1")
    values: dict[str, Any] = {
        "file_id": data.file_id,
        "locator": locator,
        "percent": data.percent,
        "audio_file_id": data.audio_file_id,
        "audio_seconds": data.audio_seconds,
        "audio_total_seconds": data.audio_total_seconds,
        "finished": data.finished,
        "device_name": data.device_name.strip()[:128],
        "hidden_at": None,  # any new save brings the book back to Continue
        **await _fractions(session, book_id, data),
    }
    base = check_base(data.base_updated_at, await server_now(session))
    for _ in range(3):
        if base is not None:
            # Strictly later than what it replaces, even if the server's clock stepped back.
            stamp = max(await server_now(session), base + TICK)
            result = await session.execute(
                update(ReadingProgress)
                .where(
                    ReadingProgress.user_id == user_id,
                    ReadingProgress.book_id == book_id,
                    ReadingProgress.updated_at <= base,
                )
                .values(updated_at=stamp, **values)
                .execution_options(synchronize_session=False)
            )
            if _rowcount(result) == 1:
                row = await _current(session, user_id, book_id)
                assert row is not None
                return row  # type: ignore[no-any-return]
            current = await _current(session, user_id, book_id)
            if current is not None:
                raise Stale(current)
            # Nothing saved at all (deleted with the book's files, say): treat it as a first write.
        elif (current := await _current(session, user_id, book_id)) is not None:
            raise Stale(current)
        now = await server_now(session)
        row = ReadingProgress(
            user_id=user_id, book_id=book_id, created_at=now, updated_at=now, **values
        )
        session.add(row)
        try:
            await session.flush()
        except IntegrityError:
            # Another device's first write got there first: compare against it. Nothing else
            # was written in this transaction, so rolling it back loses nothing.
            await session.rollback()
            current = await _current(session, user_id, book_id)
            if current is not None:
                raise Stale(current) from None
            continue
        return row
    current = await _current(session, user_id, book_id)
    if current is None:
        raise Conflict("something changed while the progress was being saved: try again")
    raise Stale(current)


async def progress_since(
    session: AsyncSession, user: User, since: str | None, limit: int
) -> tuple[list[ReadingProgress], str]:
    """The user's progress changed after the cursor, for books they can still read."""
    cursor = Cursor.decode(since)
    repo_ids = await readable_repo_ids(session, user)
    now = await server_now(session)
    rows = list(
        (
            await session.scalars(
                select(ReadingProgress)
                .join(Book, Book.id == ReadingProgress.book_id)
                .where(
                    ReadingProgress.user_id == user.id,
                    Book.repo_id.in_(repo_ids),
                    Book.status == BookStatus.READY,
                    _after(ReadingProgress, cursor),
                )
                .order_by(ReadingProgress.updated_at, ReadingProgress.id)
                .limit(limit)
            )
        ).all()
    )
    page, after = _page(rows, cursor, limit, now)
    return page, after.encode()


async def continue_list(
    session: AsyncSession, user: User, limit: int
) -> list[tuple[Book, ReadingProgress]]:
    """Books the user is part way through and hasn't hidden, most recently active first."""
    repo_ids = await readable_repo_ids(session, user)
    rows = await session.execute(
        select(Book, ReadingProgress)
        .join(ReadingProgress, ReadingProgress.book_id == Book.id)
        .where(
            ReadingProgress.user_id == user.id,
            ReadingProgress.finished.is_(False),
            ReadingProgress.hidden_at.is_(None),
            Book.repo_id.in_(repo_ids),
            Book.status == BookStatus.READY,
        )
        .order_by(ReadingProgress.updated_at.desc(), ReadingProgress.id.desc())
        .limit(limit)
    )
    return [(book, progress) for book, progress in rows.all()]


async def hide_from_continue(session: AsyncSession, user: User, book_id: uuid.UUID) -> None:
    """Hide the book from the user's Continue list until their next save. The change gets a
    new `updated_at` (so `?since=` carries it to other devices) and `hidden_at` is that same
    stamp. Hiding twice changes nothing. NotFound when there is no progress to hide. The
    caller commits."""
    await library.book_access(session, user, book_id)
    user_id = user.id
    for _ in range(5):
        current = await _current(session, user_id, book_id)
        if current is None:
            raise NotFound()
        if current.hidden_at is not None:
            return
        seen = current.updated_at
        stamp = max(await server_now(session), seen + TICK)
        # Only over the row as read: a save landing in between wins, and we look again.
        result = await session.execute(
            update(ReadingProgress)
            .where(
                ReadingProgress.user_id == user_id,
                ReadingProgress.book_id == book_id,
                ReadingProgress.updated_at == seen,
            )
            .values(hidden_at=stamp, updated_at=stamp)
            .execution_options(synchronize_session=False)
        )
        if _rowcount(result) == 1:
            return
    raise Conflict("the progress keeps changing: try again")


# -- bookmarks ---------------------------------------------------------------------------------


@dataclass
class BookmarkIn:
    id: uuid.UUID | None = None
    kind: str = "bookmark"
    file_id: uuid.UUID | None = None
    locator: dict[str, Any] | None = None
    end_locator: dict[str, Any] | None = None
    text: str | None = None
    note: str | None = None
    color: str | None = None


def _check_bookmark(values: dict[str, Any]) -> dict[str, Any]:
    out = dict(values)
    if "kind" in out and out["kind"] not in BOOKMARK_KINDS:
        raise InvalidInput("kind is bookmark or highlight")
    for key in ("locator", "end_locator"):
        if key in out:
            out[key] = check_locator(out[key])
    if "color" in out:
        out["color"] = check_color(out["color"])
    if out.get("note") is not None and len(out["note"]) > MAX_NOTE_CHARS:
        raise InvalidInput(f"a note can be at most {MAX_NOTE_CHARS} characters")
    if out.get("text") is not None and len(out["text"]) > MAX_TEXT_CHARS:
        raise InvalidInput(f"highlighted text can be at most {MAX_TEXT_CHARS} characters")
    return out


async def _bookmark(
    session: AsyncSession, user: User, book_id: uuid.UUID, bookmark_id: uuid.UUID
) -> Bookmark:
    row = await session.scalar(
        select(Bookmark)
        .where(
            Bookmark.id == bookmark_id,
            Bookmark.user_id == user.id,
            Bookmark.book_id == book_id,
        )
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise NotFound()
    return row


async def list_bookmarks(
    session: AsyncSession, user: User, book_id: uuid.UUID, since: str | None, limit: int
) -> tuple[list[Bookmark], str]:
    """The user's bookmarks in a book. Without `since`, the live ones; with it, every change
    after the cursor, deletions (tombstones) included."""
    await library.book_access(session, user, book_id)
    cursor = Cursor.decode(since)
    now = await server_now(session)
    query = select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.book_id == book_id)
    if cursor is None:
        query = query.where(Bookmark.deleted_at.is_(None))
    rows = list(
        (
            await session.scalars(
                query.where(_after(Bookmark, cursor))
                .order_by(Bookmark.updated_at, Bookmark.id)
                .limit(limit)
            )
        ).all()
    )
    page, after = _page(rows, cursor, limit, now)
    return page, after.encode()


async def bookmarks_since(
    session: AsyncSession, user: User, since: str | None, limit: int
) -> tuple[list[Bookmark], str]:
    """Every change to the user's bookmarks after the cursor, across the books they can read."""
    cursor = Cursor.decode(since)
    repo_ids = await readable_repo_ids(session, user)
    now = await server_now(session)
    rows = list(
        (
            await session.scalars(
                select(Bookmark)
                .join(Book, Book.id == Bookmark.book_id)
                .where(
                    Bookmark.user_id == user.id,
                    Book.repo_id.in_(repo_ids),
                    Book.status == BookStatus.READY,
                    _after(Bookmark, cursor),
                )
                .order_by(Bookmark.updated_at, Bookmark.id)
                .limit(limit)
            )
        ).all()
    )
    page, after = _page(rows, cursor, limit, now)
    return page, after.encode()


async def create_bookmark(
    session: AsyncSession, user: User, book_id: uuid.UUID, data: BookmarkIn
) -> tuple[Bookmark, bool]:
    """Add a bookmark. A client may choose its id (made offline); sending the same id again
    returns the saved one. Returns (row, created). The caller commits."""
    await library.book_access(session, user, book_id)
    values = _check_bookmark(
        {
            "kind": data.kind,
            "file_id": data.file_id,
            "locator": data.locator,
            "end_locator": data.end_locator,
            "text": data.text,
            "note": data.note,
            "color": data.color,
        }
    )
    if data.id is not None:
        existing = await session.get(Bookmark, data.id, populate_existing=True)
        if existing is not None:
            if existing.user_id != user.id or existing.book_id != book_id:
                raise InvalidInput("that id is taken: leave it out to get a new one")
            return existing, False
    user_id = user.id  # a rollback below expires `user`
    now = await server_now(session)
    row = Bookmark(user_id=user_id, book_id=book_id, created_at=now, updated_at=now, **values)
    if data.id is not None:
        row.id = data.id
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        # The same id sent twice at once: nothing else was written, so roll back and return it.
        await session.rollback()
        existing = await session.get(Bookmark, data.id, populate_existing=True)
        if existing is None or existing.user_id != user_id or existing.book_id != book_id:
            raise InvalidInput("that id is taken: leave it out to get a new one") from None
        return existing, False
    return row, True


async def update_bookmark(
    session: AsyncSession,
    user: User,
    book_id: uuid.UUID,
    bookmark_id: uuid.UUID,
    changes: dict[str, Any],
    base_updated_at: datetime | None,
) -> Bookmark:
    """Change a bookmark. With `base_updated_at`, only if nobody changed it since (else Stale)."""
    await library.book_access(session, user, book_id)
    current = await _bookmark(session, user, book_id, bookmark_id)
    if current.deleted_at is not None:
        raise NotFound()
    values = _check_bookmark(changes)
    where = [
        Bookmark.id == bookmark_id,
        Bookmark.user_id == user.id,
        Bookmark.deleted_at.is_(None),
    ]
    stamp = await server_now(session)
    base = check_base(base_updated_at, stamp)
    if base is not None:
        where.append(Bookmark.updated_at <= base)
        stamp = max(stamp, base + TICK)
    result = await session.execute(
        update(Bookmark)
        .where(*where)
        .values(updated_at=stamp, **values)
        .execution_options(synchronize_session=False)
    )
    fresh = await _bookmark(session, user, book_id, bookmark_id)
    if _rowcount(result) != 1:
        if fresh.deleted_at is not None:
            raise NotFound()
        raise Stale(fresh)
    return fresh


async def delete_bookmark(
    session: AsyncSession, user: User, book_id: uuid.UUID, bookmark_id: uuid.UUID
) -> None:
    """Leave a tombstone, so other devices learn of the delete. Deleting twice is fine."""
    await library.book_access(session, user, book_id)
    await _bookmark(session, user, book_id, bookmark_id)
    now = await server_now(session)
    await session.execute(
        update(Bookmark)
        .where(
            Bookmark.id == bookmark_id,
            Bookmark.user_id == user.id,
            Bookmark.deleted_at.is_(None),
        )
        .values(
            deleted_at=now,
            updated_at=now,
            note=None,
            text=None,
            locator=None,
            end_locator=None,
        )
        .execution_options(synchronize_session=False)
    )
