"""The `sync_map` job: build a book's read-along map and store it, as a `sync_map` row (what the
API serves) and as `sync.json` beside `metadata.opf`.

It is queued when a book is organised and has an EPUB with Media Overlays, or an EPUB, audio and
an `alignment.json`; writers can also queue it by hand (POST /api/v1/books/{id}/sync). Running it
again is safe: the new map replaces the old under the book's lock, and a book with no source left
loses its map."""

import asyncio
import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..jobs import JobContext, JobFailed, TaskHandle, default_registry
from ..library.entries import open_blocking
from ..metadata.model import AUDIO_FORMATS, Format
from ..metadata.safety import Budget, Deadline, ExtractionError, Limits, SafeZip
from ..models import Book, BookFile, BookStatus, Job, JobStatus, Repo, SyncMap, User
from ..security.crypto import SecretBox
from ..services import jobs as jobs_service
from ..services import library
from . import ALIGNMENT, SIDECAR
from .build import MAX_ALIGNMENT_BYTES, FileInfo, Inputs, build

KIND = "sync_map"
# The stored map goes to the database in one statement: stay well under MariaDB's default 16 MiB
# max_allowed_packet (measured as the database driver serialises it, which is less compact).
MAX_STORED_BYTES = 12 * 1024 * 1024
LIMITS = Limits(timeout=120.0, max_total_bytes=512 * 1024 * 1024)


def _epub(files: list[BookFile]) -> BookFile | None:
    epubs = [f for f in files if f.format == Format.EPUB]
    epubs.sort(key=lambda f: (not f.media_overlays, f.position, f.name))
    return epubs[0] if epubs else None


async def wanted(session: AsyncSession, where: library.Place, book: Book) -> bool:
    """Whether the book has something to build a sync map from."""
    files = (await library.files_of(session, [book.id]))[book.id]
    epub = _epub(files)
    if epub is None:
        return False
    if epub.media_overlays:
        return True
    has_audio = any(f.format in {a.value for a in AUDIO_FORMATS} for f in files)
    return has_audio and await library.exists_at(where.op, where.full(f"{book.folder}/{ALIGNMENT}"))


async def enqueue(
    session: AsyncSession, owner: User | uuid.UUID, book: Book, message: str = ""
) -> Job:
    """Queue a build for the book, unless one is already waiting to run. The caller commits."""
    waiting = await session.scalars(
        select(Job).where(
            Job.kind == KIND, Job.repo_id == book.repo_id, Job.status == JobStatus.QUEUED
        )
    )
    for job in waiting.all():
        if (job.params or {}).get("book_id") == str(book.id):
            return job
    return await jobs_service.enqueue(
        session,
        KIND,
        owner,
        {"book_id": str(book.id)},
        repo_id=book.repo_id,
        message=message or f"Read-along map for {book.title}",
    )


def _build_in_thread(where: library.Place, path: str, inputs: dict[str, Any]) -> Any:
    deadline = Deadline(LIMITS.timeout)
    with open_blocking(where.op, path) as fh:
        archive = SafeZip(fh, LIMITS, Budget(LIMITS), deadline)
        built = Inputs(archive=archive, **inputs)
        return build(built), built.warnings


async def _read_alignment(where: library.Place, folder: str) -> bytes | None:
    path = where.full(f"{folder}/{ALIGNMENT}")
    if not await library.exists_at(where.op, path):
        return None
    meta = await where.op.stat(path)
    if meta.content_length > MAX_ALIGNMENT_BYTES:
        return None
    return bytes(await where.op.read(path))


def _encode(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@default_registry.handler(KIND, concurrency=1)
async def build_sync_map(ctx: JobContext) -> dict[str, Any]:
    box = ctx.resources.get("box")
    if not isinstance(box, SecretBox):
        raise JobFailed("this worker isn't set up for read-along jobs")
    book_id = uuid.UUID(ctx.params["book_id"])

    async def step(task: TaskHandle) -> dict[str, Any]:
        async with ctx.sessionmaker() as session:
            book = await session.get(Book, book_id)
            if book is None or book.status != BookStatus.READY:
                return {"skipped": True}
            repo = await session.get(Repo, book.repo_id)
            assert repo is not None
            where = await library.place(session, box, repo)
            files = (await library.files_of(session, [book_id]))[book_id]
            folder = book.folder
        epub = _epub(files)
        document: dict[str, Any] | None = None
        warnings: list[str] = []
        if epub is not None:
            infos = [FileInfo(f.id, f.name, f.format, f.position) for f in files]
            alignment = await _read_alignment(where, folder)
            try:
                document, warnings = await asyncio.to_thread(
                    _build_in_thread,
                    where,
                    where.full(epub.path),
                    {
                        "files": infos,
                        "epub": next(i for i in infos if i.id == epub.id),
                        "alignment": alignment,
                    },
                )
            except ExtractionError as exc:
                raise JobFailed(f"couldn't read the book's EPUB: {exc}") from None
        async with ctx.owned() as session:
            if not await library.lock_book(session, book_id, BookStatus.READY):
                return {"skipped": True}
            book = await session.get(Book, book_id, populate_existing=True)
            assert book is not None
            sidecar = where.full(f"{book.folder}/{SIDECAR}")
            await session.execute(delete(SyncMap).where(SyncMap.book_id == book_id))
            if document is None or epub is None:
                await library.remove_quietly(where.op, sidecar)
                return {"source": None, "anchors": 0, "warnings": warnings[:20]}
            # The file may have gone while the map was built: then the map goes with it.
            if await session.get(BookFile, epub.id, populate_existing=True) is None:
                return {"source": None, "anchors": 0, "warnings": ["the EPUB was removed"]}
            document["book_id"] = str(book_id)
            document["generated_at"] = utcnow().isoformat()
            payload = _encode(document)
            stored = max(len(payload), len(json.dumps(document)))
            if stored > MAX_STORED_BYTES:
                raise JobFailed(
                    f"the read-along map is too large to store ({len(document['anchors'])} "
                    f"anchors, {stored // (1024 * 1024)} MiB; the limit is "
                    f"{MAX_STORED_BYTES // (1024 * 1024)} MiB)"
                )
            session.add(
                SyncMap(
                    book_id=book_id,
                    source=document["source"],
                    text_file_id=epub.id,
                    anchor_count=len(document["anchors"]),
                    document=document,
                    sha256=hashlib.sha256(payload).hexdigest(),
                )
            )
            await session.flush()
            await where.op.write(sidecar, payload)
        return {
            "source": document["source"],
            "anchors": len(document["anchors"]),
            "warnings": warnings[:20],
        }

    return await ctx.run_task("build", step, label="Build the read-along map") or {}


async def write_sidecar(session: AsyncSession, where: library.Place, book: Book) -> None:
    """Rewrite `sync.json` in the book's (possibly new) folder from its row, if it has one."""
    row = await session.scalar(select(SyncMap).where(SyncMap.book_id == book.id))
    if row is not None:
        await where.op.write(where.full(f"{book.folder}/{SIDECAR}"), _encode(row.document))
