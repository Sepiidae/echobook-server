"""Imported reading progress into each user's own (`reading_progress`, services.reading).

What a source said is kept per record and user (`import_progress`); once the record's book is
in the library it is copied over, newest wins: a user's place here is replaced only when the
source's is newer than it (or there is none). Written with the same conditional UPDATE as a
device's save (`updated_at` must still be what was read), so a device saving at the same moment
is never overwritten; the new `updated_at` comes from the database's clock, so devices pick the
change up through `?since=` like any other.
"""

import json
import uuid
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ImportProgress, ImportRecord, IngestItem, ReadingProgress, User
from ..services import library, reading
from ..services.orgs import Forbidden, NotFound

DEVICE = "Import"


def locator_for(raw: str | None) -> dict[str, Any] | None:
    """A reading-progress locator from what the source stored: a locator of ours as JSON, a
    Readium locator (Storyteller), or an EPUB CFI (Audiobookshelf)."""
    if not raw:
        return None
    value: Any = None
    if raw.lstrip().startswith("{"):
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
    if isinstance(value, dict):
        locator = (
            value
            if value.get("type") in reading.LOCATOR_TYPES
            else {
                "type": "epub",
                "readium": value,
            }
        )
    elif raw.startswith("epubcfi("):
        locator = {"type": "epub", "cfi": raw}
    else:
        return None
    if len(json.dumps(locator, separators=(",", ":"))) > reading.MAX_LOCATOR_BYTES:
        return None
    return locator


def _values(row: ImportProgress) -> dict[str, Any]:
    fraction = row.fraction if row.fraction is not None else (1.0 if row.finished else 0.0)
    return {
        "locator": locator_for(row.locator),
        "percent": min(1.0, max(0.0, fraction)),
        "audio_seconds": row.seconds,
        "finished": row.finished,
        "device_name": DEVICE,
    }


async def apply(session: AsyncSession, record: ImportRecord) -> int:
    """Copy the record's progress into reading progress where the source's is newer. The
    caller commits. Returns how many users' places changed."""
    if record.book_id is None:
        return 0
    book_id = record.book_id
    rows = (
        await session.scalars(select(ImportProgress).where(ImportProgress.record_id == record.id))
    ).all()
    changed = 0
    for row in rows:
        user = await session.get(User, row.user_id)
        if user is None or not user.is_active:
            continue
        try:
            await library.book_access(session, user, book_id)
        except (NotFound, Forbidden):
            continue
        if await _put(session, row, book_id):
            changed += 1
    return changed


async def _put(session: AsyncSession, row: ImportProgress, book_id: uuid.UUID) -> bool:
    current = await session.scalar(
        select(ReadingProgress)
        .where(ReadingProgress.user_id == row.user_id, ReadingProgress.book_id == book_id)
        .execution_options(populate_existing=True)
    )
    source_time = row.source_updated_at
    if current is not None and (
        source_time is None or reading._aware(current.updated_at) >= reading._aware(source_time)
    ):
        return False  # what the user did here is as new or newer
    now = await reading.server_now(session)
    values = _values(row)
    if current is None:
        try:
            async with session.begin_nested():
                session.add(
                    ReadingProgress(
                        user_id=row.user_id,
                        book_id=book_id,
                        created_at=now,
                        updated_at=now,
                        **values,
                    )
                )
        except IntegrityError:
            return False  # a device saved first: its place wins
        return True
    seen = current.updated_at
    result = await session.execute(
        update(ReadingProgress)
        .where(
            ReadingProgress.id == current.id,
            ReadingProgress.updated_at == seen,
        )
        .values(updated_at=max(now, reading._aware(seen) + reading.TICK), **values)
        .execution_options(synchronize_session=False)
    )
    return bool(reading._rowcount(result) == 1)


async def on_organised(session: AsyncSession, item: IngestItem, book_id: uuid.UUID) -> None:
    """An imported book arrived: record it, and bring its progress along."""
    from ..services import imports as service

    record = await session.scalar(select(ImportRecord).where(ImportRecord.item_id == item.id))
    if record is None:
        return
    await service.refresh_record(session, record)
    await apply(session, record)
