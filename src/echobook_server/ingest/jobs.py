"""The ingest jobs (ARCHITECTURE.md §2.4, §2.8): identify an upload, organise an approved one into
the repo's storage, move a book whose folder changed, and clean up abandoned uploads.

Each job is a few tasks. A task that finished is skipped when the job runs again (after a crash,
a restart or a retry), and every task is safe to repeat: the organise job records where a file
goes before copying it, writes its row only after the copy, and finds rows that already exist.
Writes go through `ctx.owned()`, so a run that lost its lease can't write."""

import asyncio
import contextlib
import os
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import Settings
from ..db import utcnow
from ..jobs import JobContext, JobFailed, JobInterrupted, TaskHandle, WaitForUser, default_registry
from ..library import covers
from ..library.metadata import BookMetadata, from_extracted
from ..metadata import AUDIO_FORMATS, Confidence, Extracted, Format, extract, text
from ..metadata.detect import detect
from ..metadata.model import MEDIA_TYPES
from ..models import (
    ACTIVE,
    Author,
    Book,
    BookAuthor,
    BookFile,
    BookStatus,
    Cover,
    CoverKind,
    IngestFile,
    IngestItem,
    IngestStatus,
    Job,
    JobStatus,
    Permission,
    Repo,
    Series,
    User,
    name_key,
)
from ..security.crypto import SecretBox
from ..services import ingest as ingest_service
from ..services import jobs as jobs_service
from ..services import library, repos
from . import staging
from .paths import safe_name

UNEXPECTED = "something went wrong while handling this book"
COVER_NAMES = ("cover", "folder", "front")
ORPHAN_AGE_SECONDS = 3600
MAX_COVER_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class Env:
    settings: Settings
    box: SecretBox
    maker: async_sessionmaker[AsyncSession]

    @property
    def staging_root(self) -> Path:
        return self.settings.resolved_staging_dir()


def _env(ctx: JobContext) -> Env:
    settings = ctx.resources.get("settings")
    box = ctx.resources.get("box")
    if not isinstance(settings, Settings) or not isinstance(box, SecretBox):
        raise JobFailed("this worker isn't set up for ingest jobs")
    return Env(settings, box, ctx.sessionmaker)


async def _load(env: Env, item_id: uuid.UUID) -> IngestItem | None:
    async with env.maker() as session:
        return await session.get(IngestItem, item_id)


async def _files(env: Env, item_id: uuid.UUID) -> list[IngestFile]:
    async with env.maker() as session:
        return await ingest_service.files_of(session, item_id)


async def _set_status(
    ctx: JobContext, item_id: uuid.UUID, frm: tuple[str, ...], to: str, **values: Any
) -> bool:
    async with ctx.owned() as session:
        result = await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item_id, IngestItem.status.in_(frm))
            .values(status=to, updated_at=utcnow(), **values)
            .execution_options(synchronize_session=False)
        )
        return bool(ingest_service._rowcount(result) == 1)


async def _claim(
    ctx: JobContext, item_id: uuid.UUID, ready: str, working: str
) -> IngestItem | None:
    """Move the item to `working`. A retry of this very job also takes back an item it failed."""
    async with ctx.owned() as session:
        await session.execute(
            update(IngestItem)
            .where(
                IngestItem.id == item_id,
                (IngestItem.status == ready)
                | ((IngestItem.status == IngestStatus.FAILED) & (IngestItem.job_id == ctx.job_id)),
            )
            .values(status=working, error="", updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
    item = await _load(_env(ctx), item_id)
    return item if item is not None and item.status == working else None


async def _guarded(ctx: JobContext, item_id: uuid.UUID, working: str, body: Any) -> Any:
    """Run the job's body; if it fails, fail the item too, with a message users may see."""
    try:
        return await body
    except (JobInterrupted, WaitForUser, asyncio.CancelledError):
        raise
    except JobFailed as exc:
        with contextlib.suppress(JobInterrupted):
            await _set_status(ctx, item_id, (working,), IngestStatus.FAILED, error=str(exc)[:2000])
        raise
    except Exception:
        with contextlib.suppress(JobInterrupted):
            await _set_status(ctx, item_id, (working,), IngestStatus.FAILED, error=UNEXPECTED)
        raise


# -- identify ----------------------------------------------------------------------------------


@default_registry.handler(ingest_service.IDENTIFY, concurrency=2)
async def identify(ctx: JobContext) -> dict[str, Any]:
    env = _env(ctx)
    item_id = uuid.UUID(ctx.params["item_id"])
    item = await _claim(ctx, item_id, IngestStatus.IDENTIFYING, IngestStatus.IDENTIFYING)
    if item is None:
        return {"skipped": True}
    await ctx.plan([("unpack", "Unpack"), ("scan", "Check the files"), ("identify", "Identify")])

    async def body() -> dict[str, Any]:
        await ctx.run_task("unpack", lambda task: _unpack(ctx, env, item))
        await ctx.run_task("scan", lambda task: _scan(ctx, env, item, task))
        result = await ctx.run_task("identify", lambda task: _identify(ctx, env, item, task))
        return result or {}

    result: dict[str, Any] = await _guarded(ctx, item_id, IngestStatus.IDENTIFYING, body())
    return result


def _detect_path(path: Path) -> Format:
    with path.open("rb") as fh:
        return detect(fh)


async def _unpack(ctx: JobContext, env: Env, item: IngestItem) -> dict[str, Any]:
    """A single file that is a zip but not a book format (a zip of MP3s) becomes its files."""
    files = await _files(env, item.id)
    if len(files) != 1:
        return {"unpacked": 0}
    archive = staging.file_path(env.staging_root, item.staging_path, files[0].position)
    if not archive.exists():
        raise JobFailed("the uploaded file is missing from the staging area: upload it again")
    fmt = await asyncio.to_thread(_detect_path, archive)
    if fmt != Format.UNKNOWN or not await asyncio.to_thread(zipfile.is_zipfile, archive):
        return {"unpacked": 0}
    dest = staging.item_dir(env.staging_root, item.staging_path)
    try:
        unpacked = await asyncio.to_thread(
            staging.unpack_zip,
            archive,
            dest,
            1,
            env.settings.max_upload_files,
            env.settings.max_upload_bytes,
        )
    except staging.UnpackError as exc:
        raise JobFailed(str(exc)) from None
    if not unpacked:
        raise JobFailed("the archive holds no files")
    async with ctx.owned() as session:
        # An earlier run that stopped half way may have added some rows already.
        await session.execute(
            delete(IngestFile).where(IngestFile.item_id == item.id, IngestFile.position >= 1)
        )
        for n, entry in enumerate(unpacked, start=1):
            session.add(
                IngestFile(
                    item_id=item.id,
                    position=n,
                    path=entry.path,
                    size=entry.size,
                    received=entry.size,
                )
            )
        await session.execute(
            update(IngestFile)
            .where(IngestFile.id == files[0].id)
            .values(role="archive", format="zip")
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item.id)
            .values(total_size=sum(e.size for e in unpacked))
            .execution_options(synchronize_session=False)
        )
    archive.unlink(missing_ok=True)
    return {"unpacked": len(unpacked)}


def _scan_file(path: Path, multi: bool, allowed: set[str]) -> tuple[str, str, str | None]:
    """(format, role, sha256) of one staged file, by its content."""
    fmt = _detect_path(path)
    if fmt.value in allowed:
        return fmt.value, "book", staging.sha256_of(path)
    if multi and staging.sniff_image(path):
        return "image", "cover", None
    return fmt.value, "skipped", None


async def _scan(ctx: JobContext, env: Env, item: IngestItem, task: TaskHandle) -> dict[str, Any]:
    files = [f for f in await _files(env, item.id) if f.role != "archive"]
    allowed = ingest_service.allowed_formats(env.settings)
    multi = len(files) > 1
    results: dict[uuid.UUID, tuple[str, str, str | None]] = {}
    for n, row in enumerate(files):
        await ctx.checkpoint()
        path = staging.file_path(env.staging_root, item.staging_path, row.position)
        if not path.exists():
            raise JobFailed(f"{row.path!r} is missing from the staging area: upload it again")
        results[row.id] = await asyncio.to_thread(_scan_file, path, multi, allowed)
        await task.progress(100 * (n + 1) / len(files))
    if not any(role == "book" for _, role, _ in results.values()):
        if multi:
            raise JobFailed("none of these files is a book or audiobook format EchoBook accepts")
        raise JobFailed(
            "this file isn't a format EchoBook accepts (it was checked by its content, not its "
            "name)"
        )
    async with ctx.owned() as session:
        for file_id, (fmt, role, digest) in results.items():
            await session.execute(
                update(IngestFile)
                .where(IngestFile.id == file_id)
                .values(format=fmt, role=role, sha256=digest)
                .execution_options(synchronize_session=False)
            )
    return {"books": sum(1 for _, r, _ in results.values() if r == "book")}


def _book_files(files: list[IngestFile]) -> list[IngestFile]:
    """An item's book files in playing order (natural order of their paths)."""
    return sorted((f for f in files if f.role == "book"), key=lambda f: text.natural_key(f.path))


def _name_for(item: IngestItem, row: IngestFile, single: bool) -> str:
    return row.path if single else f"{item.name}/{row.path}"


def _file_details(found: Extracted) -> dict[str, Any]:
    return {
        "format": found.format.value,
        "media_type": found.media_type,
        "duration": found.duration,
        "page_count": found.page_count,
        "chapters": [c.model_dump(mode="json") for c in found.chapters],
        "toc": [t.model_dump(mode="json") for t in found.toc],
        "media_overlays": found.media_overlays,
    }


def _confidence(found: Extracted) -> float:
    fields = [found.sources.get("title"), found.sources.get("authors")]
    return min((f.confidence if f else 0.0) for f in fields)


async def _duplicates(
    session: AsyncSession, repo_id: uuid.UUID, hashes: list[str], meta: BookMetadata
) -> list[dict[str, Any]]:
    """Books of the repo this item may duplicate: the same file, the same ISBN, or the same
    title by the same author."""
    found: dict[uuid.UUID, dict[str, Any]] = {}

    def add(book_id: uuid.UUID, title: str, reason: str) -> None:
        entry = found.setdefault(book_id, {"book_id": str(book_id), "title": title, "reasons": []})
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)

    live = (Book.repo_id == repo_id, Book.status != BookStatus.DELETING)
    if hashes:
        rows = await session.execute(
            select(Book.id, Book.title)
            .join(BookFile, BookFile.book_id == Book.id)
            .where(*live, BookFile.sha256.in_(hashes))
        )
        for book_id, title in rows.all():
            add(book_id, title, "same_file")
    isbn = library.isbn13(meta.identifiers.get("isbn"))
    if isbn:
        rows = await session.execute(select(Book.id, Book.title).where(*live, Book.isbn == isbn))
        for book_id, title in rows.all():
            add(book_id, title, "same_isbn")
    authors = {name_key(p.name) for p in meta.people("author")}
    if meta.title and authors:
        matches = await session.execute(
            select(Book.id, Book.title, Author.key)
            .join(BookAuthor, BookAuthor.book_id == Book.id)
            .join(Author, Author.id == BookAuthor.author_id)
            .where(*live, func.lower(Book.title) == meta.title.lower())
        )
        for book_id, title, key in matches.all():
            if key in authors:
                add(book_id, title, "same_title_and_author")
    return list(found.values())


async def _identify(
    ctx: JobContext, env: Env, item: IngestItem, task: TaskHandle
) -> dict[str, Any]:
    files = await _files(env, item.id)
    books = _book_files(files)
    single = len([f for f in files if f.role != "archive"]) == 1
    details: dict[str, Any] = {}
    extracted: dict[int, Extracted] = {}
    for n, row in enumerate(books):
        await ctx.checkpoint()
        path = staging.file_path(env.staging_root, item.staging_path, row.position)
        found = await extract(path, original_name=_name_for(item, row, single))
        extracted[row.position] = found
        details[str(row.position)] = _file_details(found)
        await task.progress(90 * (n + 1) / len(books))
    # Metadata from the first ebook if there is one (they say more), else the first track.
    primary_row = next(
        (f for f in books if Format(f.format or "unknown") not in AUDIO_FORMATS), books[0]
    )
    primary = extracted[primary_row.position]
    audio = [extracted[f.position] for f in books if Format(f.format or "unknown") in AUDIO_FORMATS]
    if len(audio) > 1:
        primary.duration = sum(a.duration or 0 for a in audio) or None

    cover_file, cover_info = await _stage_cover(env, item, files, books, extracted)
    stem = os.path.splitext(item.name)[0] if single else item.name
    meta = from_extracted(primary, stem)
    async with env.maker() as session:
        duplicates = await _duplicates(
            session, item.repo_id, [f.sha256 for f in books if f.sha256], meta
        )
        repo = await session.get(Repo, item.repo_id)
        assert repo is not None
        fresh = await session.get(IngestItem, item.id)
        assert fresh is not None
        try:
            await ingest_service.check_room(session, repo, 0)
        except ingest_service.NoRoom as exc:
            raise JobFailed(str(exc)) from None
        uploader = await session.get(User, item.uploader_id)
        may_write = False
        if uploader is not None and uploader.is_active:
            perm = await repos.permission(session, uploader, repo)
            may_write = perm is not None and perm.rank >= Permission.WRITE.rank
    confidence = _confidence(primary)
    detected = primary.model_dump(mode="json", exclude={"cover"})
    detected["files"] = details
    detected["cover"] = cover_info
    auto = bool(
        repo.auto_approve and not duplicates and confidence >= Confidence.EMBEDDED and may_write
    )
    async with ctx.owned() as session:
        moved = await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item.id, IngestItem.status == IngestStatus.IDENTIFYING)
            .values(
                status=IngestStatus.NEEDS_REVIEW,
                detected=detected,
                proposed=meta.model_dump(mode="json"),
                duplicates=duplicates,
                confidence=confidence,
                cover_file=cover_file,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if ingest_service._rowcount(moved) != 1:
            return {"status": "changed while identifying"}
        if auto and uploader is not None:
            await ingest_service.approve(session, uploader, item.id, auto=True)
    return {
        "status": IngestStatus.APPROVED if auto else IngestStatus.NEEDS_REVIEW,
        "duplicates": len(duplicates),
        "confidence": confidence,
        "auto_approved": auto,
    }


async def _stage_cover(
    env: Env,
    item: IngestItem,
    files: list[IngestFile],
    books: list[IngestFile],
    extracted: dict[int, Extracted],
) -> tuple[str | None, dict[str, Any] | None]:
    """Keep the best cover in the staging folder: embedded in the book, else an image beside
    the files (cover.jpg, folder.jpg). Only raster images, recognised by their content; one
    that Pillow can read beats one it can't."""
    candidates: list[tuple[bytes, str]] = []
    for row in books:
        found = extracted[row.position].cover
        if found is not None and staging.image_type(found.data):
            candidates.append((found.data, found.source))
    images = [f for f in files if f.role == "cover" and f.size <= MAX_COVER_BYTES]
    images.sort(
        key=lambda f: (
            not os.path.splitext(f.path.rsplit("/", 1)[-1])[0].lower().startswith(COVER_NAMES),
            text.natural_key(f.path),
        )
    )
    for row in images[:3]:
        path = staging.file_path(env.staging_root, item.staging_path, row.position)
        candidates.append((await asyncio.to_thread(path.read_bytes), "folder"))
    if not candidates:
        return None, None
    measured = [
        (data, source, size)
        for data, source in candidates
        if (size := await asyncio.to_thread(covers.size_of, data)) is not None
    ]
    data, source, size = measured[0] if measured else (*candidates[0], None)
    media_type = staging.image_type(data)
    if media_type is None:
        return None, None
    name = f"cover.{staging.IMAGE_EXTENSIONS[media_type]}"
    target = staging.item_dir(env.staging_root, item.staging_path) / name
    await asyncio.to_thread(target.write_bytes, data)
    return name, {
        "source": source,
        "media_type": media_type,
        "width": size[0] if size else None,
        "height": size[1] if size else None,
    }


# -- organise ----------------------------------------------------------------------------------


@default_registry.handler(ingest_service.ORGANIZE, concurrency=2)
async def organize(ctx: JobContext) -> dict[str, Any]:
    env = _env(ctx)
    item_id = uuid.UUID(ctx.params["item_id"])
    item = await _claim(ctx, item_id, IngestStatus.APPROVED, IngestStatus.ORGANIZING)
    if item is None:
        return {"skipped": True}
    files = _book_files(await _files(env, item_id))
    await ctx.plan(
        [("book", "Add the book")]
        + [(f"file:{f.position}", f"Copy {f.path}") for f in files]
        + [("cover", "Cover"), ("finish", "Write metadata.opf")]
    )

    async def body() -> dict[str, Any]:
        placed = await ctx.run_task("book", lambda task: _place_book(ctx, env, item))
        assert placed is not None
        book_id = uuid.UUID(placed["book_id"])
        for n, row in enumerate(files):
            position = int(placed["first_position"]) + n

            async def copy(
                task: TaskHandle, row: IngestFile = row, position: int = position
            ) -> dict[str, Any]:
                return await _copy_file(
                    ctx, env, item, row, book_id, position, len(files) == 1, task
                )

            await ctx.run_task(f"file:{row.position}", copy)
        await ctx.run_task("cover", lambda task: _store_cover(ctx, env, item, book_id))
        result = await ctx.run_task("finish", lambda task: _finish(ctx, env, item, book_id))
        return result or {}

    result: dict[str, Any] = await _guarded(ctx, item_id, IngestStatus.ORGANIZING, body())
    await asyncio.to_thread(staging.remove, env.staging_root, item.staging_path)
    return result


async def _book_and_place(env: Env, book_id: uuid.UUID) -> tuple[Book, library.Place]:
    async with env.maker() as session:
        book = await session.get(Book, book_id)
        if book is None or book.status == BookStatus.DELETING:
            raise JobFailed("the book these files were going to was deleted")
        repo = await session.get(Repo, book.repo_id)
        assert repo is not None
        return book, await library.place(session, env.box, repo)


async def _place_book(ctx: JobContext, env: Env, item: IngestItem) -> dict[str, Any]:
    """The book the files go to: the one the reviewer chose, or a new one (status organizing,
    so nobody sees it yet) in a free folder. The new book and the item's link to it commit
    together, so a rerun finds it instead of making another."""
    async with env.maker() as session:
        fresh = await session.get(IngestItem, item.id)
        assert fresh is not None
        repo = await session.get(Repo, fresh.repo_id)
        assert repo is not None
        if fresh.book_id is not None:
            book = await session.get(Book, fresh.book_id)
            if book is None or book.status == BookStatus.DELETING:
                raise JobFailed("the book these files were going to was deleted")
            if book.status == BookStatus.ORGANIZING:  # ours, made by a run that stopped
                return {"book_id": str(book.id), "first_position": 0}
            # Files join an existing book after the ones it has. (No file of this item has
            # been copied yet: that happens in the tasks after this one.)
            last = await session.scalar(
                select(func.max(BookFile.position)).where(BookFile.book_id == book.id)
            )
            return {"book_id": str(book.id), "first_position": 0 if last is None else last + 1}
        where = await library.place(session, env.box, repo)
    meta = BookMetadata.model_validate(fresh.proposed or {})
    resolved = await library.resolve(env.maker, repo.id, meta)
    base = library.folder_for(repo, meta)
    for _ in range(5):
        async with env.maker() as session:
            folder = await library.free_folder(session, where, base)
        try:
            async with ctx.owned() as session:
                book = Book(
                    repo_id=repo.id,
                    folder=folder,
                    status=BookStatus.ORGANIZING,
                    added_by=fresh.uploader_id,
                )
                library.apply(book, meta, resolved)
                session.add(book)
                await session.flush()
                await library.attach_people(session, book.id, resolved)
                await session.execute(
                    update(IngestItem)
                    .where(IngestItem.id == item.id, IngestItem.book_id.is_(None))
                    .values(book_id=book.id)
                    .execution_options(synchronize_session=False)
                )
            return {"book_id": str(book.id), "first_position": 0}
        except IntegrityError:
            continue  # another book took the folder meanwhile: pick again
    raise JobFailed("couldn't find a free folder for the book")


def _wanted_name(item: IngestItem, row: IngestFile, single: bool, title: str) -> str:
    if not single:
        return row.path
    ext = Format(row.format).value if row.format else "bin"
    return f"{safe_name(title, 'book')[:100]}.{ext}"


async def _copy_file(
    ctx: JobContext,
    env: Env,
    item: IngestItem,
    row: IngestFile,
    book_id: uuid.UUID,
    position: int,
    single: bool,
    task: TaskHandle,
) -> dict[str, Any]:
    book, where = await _book_and_place(env, book_id)
    async with env.maker() as session:
        fresh = await session.get(IngestFile, row.id)
        assert fresh is not None
        name = fresh.target_path
        if name is None:
            others = set(
                await session.scalars(
                    select(IngestFile.target_path).where(
                        IngestFile.item_id == item.id, IngestFile.target_path.is_not(None)
                    )
                )
            )
            name = await library.free_name(
                session,
                where,
                book,
                _wanted_name(item, row, single, book.title),
                {n.casefold() for n in others if n},
            )
    if fresh.target_path is None:
        async with ctx.owned() as session:
            await session.execute(
                update(IngestFile)
                .where(IngestFile.id == row.id, IngestFile.target_path.is_(None))
                .values(target_path=name)
                .execution_options(synchronize_session=False)
            )
    path = f"{book.folder}/{name}"
    source = staging.file_path(env.staging_root, item.staging_path, row.position)
    async with env.maker() as session:
        done = await session.scalar(
            select(BookFile.id).where(BookFile.book_id == book.id, BookFile.name == name)
        )
    if done is not None:
        return {"path": path}  # copied and recorded by a run that stopped just after
    if not source.exists():
        raise JobFailed(f"{row.path!r} is missing from the staging area: upload it again")
    with source.open("rb") as fh:
        await library.copy_in(where.op, fh, where.full(path), row.size, task)
    details = ((item.detected or {}).get("files") or {}).get(str(row.position), {})
    fmt = Format(row.format or "unknown")
    duration = details.get("duration")
    try:
        async with ctx.owned() as session:
            session.add(
                BookFile(
                    book_id=book.id,
                    path=path,
                    name=name,
                    position=position,
                    format=fmt.value,
                    media_type=MEDIA_TYPES[fmt],
                    size=row.size,
                    sha256=row.sha256 or "",
                    duration_ms=round(duration * 1000) if duration else None,
                    page_count=details.get("page_count"),
                    chapters=details.get("chapters") or [],
                    toc=details.get("toc") or [],
                    media_overlays=bool(details.get("media_overlays")),
                )
            )
            await session.flush()
            await library.charge(session, where.repo, row.size)
    except IntegrityError:
        pass  # recorded already
    return {"path": path}


async def _store_cover(
    ctx: JobContext, env: Env, item: IngestItem, book_id: uuid.UUID
) -> dict[str, Any]:
    """The original cover and a thumbnail, unless the book has a cover already."""
    fresh = await _load(env, item.id)
    assert fresh is not None
    if not fresh.cover_file:
        return {"cover": False}
    book, where = await _book_and_place(env, book_id)
    async with env.maker() as session:
        have = set(await session.scalars(select(Cover.kind).where(Cover.book_id == book.id)))
    if CoverKind.ORIGINAL in have:
        return {"cover": False}
    source = ingest_service.cover_path(env.settings, fresh)
    if source is None or not source.exists():
        return {"cover": False}
    data = await asyncio.to_thread(source.read_bytes)
    media_type = staging.image_type(data)
    if media_type is None:
        return {"cover": False}
    source_label = str(((fresh.detected or {}).get("cover") or {}).get("source", "upload"))[:32]
    pictures = [
        (CoverKind.ORIGINAL, f"cover.{staging.IMAGE_EXTENSIONS[media_type]}", data, media_type)
    ]
    thumb = await asyncio.to_thread(covers.thumbnail, data)
    if thumb is not None:
        pictures.append((CoverKind.THUMBNAIL, "cover-thumb.jpg", thumb.data, thumb.media_type))
    size = await asyncio.to_thread(covers.size_of, data)
    rows = []
    for kind, name, payload, mt in pictures:
        path = f"{book.folder}/{name}"
        await where.op.write(where.full(path), payload)
        if kind == CoverKind.ORIGINAL:
            w, h = size if size else (None, None)
        else:
            w, h = (thumb.width, thumb.height) if thumb else (None, None)
        rows.append(
            Cover(
                book_id=book.id,
                kind=kind,
                source=source_label,
                path=path,
                name=name,
                media_type=mt,
                size=len(payload),
                width=w,
                height=h,
                sha256=staging.sha256_bytes(payload),
            )
        )
    for row in rows:
        try:
            async with ctx.owned() as session:
                session.add(row)
                await session.flush()
                await library.charge(session, where.repo, row.size)
        except IntegrityError:
            pass
    return {"cover": True}


async def _finish(
    ctx: JobContext, env: Env, item: IngestItem, book_id: uuid.UUID
) -> dict[str, Any]:
    book, where = await _book_and_place(env, book_id)
    async with env.maker() as session:
        await library.write_sidecar(session, where, book)
    async with ctx.owned() as session:
        await session.execute(
            update(Book)
            .where(Book.id == book_id, Book.status == BookStatus.ORGANIZING)
            .values(status=BookStatus.READY, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item.id, IngestItem.status == IngestStatus.ORGANIZING)
            .values(status=IngestStatus.DONE, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
    return {"book_id": str(book_id)}


# -- moving a book's folder --------------------------------------------------------------------


@default_registry.handler(ingest_service.MOVE, concurrency=2)
async def move(ctx: JobContext) -> dict[str, Any]:
    """Move a book's files to its (new) folder, then its sidecar. Each file's row follows it
    once it has moved, so downloads keep working throughout."""
    env = _env(ctx)
    book_id = uuid.UUID(ctx.params["book_id"])
    leaving = [str(f) for f in ctx.params.get("leaving", [])]
    async with env.maker() as session:
        book = await session.get(Book, book_id)
        if book is None or book.status != BookStatus.READY:
            return {"skipped": True}
        files = list(
            (await session.scalars(select(BookFile).where(BookFile.book_id == book_id))).all()
        )
        pictures = list(
            (await session.scalars(select(Cover).where(Cover.book_id == book_id))).all()
        )
    _, where = await _book_and_place(env, book_id)

    moving: list[Any] = [*files, *pictures]
    for row in moving:
        model: Any = BookFile if isinstance(row, BookFile) else Cover

        async def step(task: TaskHandle, row: Any = row, model: Any = model) -> dict[str, Any]:
            target = f"{book.folder}/{row.name}"
            if row.path == target:
                return {"moved": False}
            if not await library.move_object(where.op, where.full(row.path), where.full(target)):
                raise JobFailed(f"{row.name!r} is missing from the library's storage")
            async with ctx.owned() as session:
                await session.execute(
                    update(model)
                    .where(model.id == row.id, model.path == row.path)
                    .values(path=target)
                    .execution_options(synchronize_session=False)
                )
            return {"moved": True}

        await ctx.run_task(f"move:{row.id}", step, label=f"Move {row.name}")

    async def sidecar(task: TaskHandle) -> dict[str, Any]:
        async with env.maker() as session:
            fresh = await session.get(Book, book_id)
            assert fresh is not None
            await library.write_sidecar(session, where, fresh)
        for old in leaving:
            if old != book.folder:
                await library.remove_quietly(where.op, where.full(f"{old}/metadata.opf"))
                await library.remove_empty_folders(where, old)
        return {"folder": book.folder}

    return await ctx.run_task("sidecar", sidecar, label="Write metadata.opf") or {}


# -- cleaning up -------------------------------------------------------------------------------


@default_registry.handler(ingest_service.CLEANUP, concurrency=1)
async def cleanup(ctx: JobContext) -> dict[str, Any]:
    """Fail uploads nobody has added to in time, remove staged files that nothing needs any
    more, and forget authors and series no book uses."""
    env = _env(ctx)
    hours = env.settings.upload_expiry_hours
    async with ctx.owned() as session:
        expired = await session.execute(
            update(IngestItem)
            .where(IngestItem.status == IngestStatus.UPLOADING, IngestItem.expires_at < utcnow())
            .values(
                status=IngestStatus.FAILED,
                error=f"the upload was abandoned: nothing arrived for {hours:g} hours",
                expires_at=None,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        abandoned = ingest_service._rowcount(expired)
    removed = 0
    root = env.staging_root
    names = await asyncio.to_thread(
        lambda: [p.name for p in root.iterdir()] if root.is_dir() else []
    )
    for name in names:
        await ctx.checkpoint()
        try:
            item_id = uuid.UUID(hex=name)
        except ValueError:
            continue
        async with env.maker() as session:
            status = await session.scalar(select(IngestItem.status).where(IngestItem.id == item_id))
        if status in ACTIVE:
            continue
        if status is None:
            # Maybe an upload whose row isn't committed yet: only old folders go.
            with contextlib.suppress(OSError):
                if time.time() - (root / name).stat().st_mtime < ORPHAN_AGE_SECONDS:
                    continue
        await asyncio.to_thread(staging.remove, root, name)
        removed += 1
    old = utcnow() - timedelta(seconds=ORPHAN_AGE_SECONDS)
    async with ctx.owned() as session:
        authors = await session.execute(
            delete(Author)
            .where(
                Author.created_at < old,
                ~exists().where(BookAuthor.author_id == Author.id),
            )
            .execution_options(synchronize_session=False)
        )
        series = await session.execute(
            delete(Series)
            .where(Series.created_at < old, ~exists().where(Book.series_id == Series.id))
            .execution_options(synchronize_session=False)
        )
    return {
        "abandoned": abandoned,
        "staging_removed": removed,
        "authors_removed": ingest_service._rowcount(authors),
        "series_removed": ingest_service._rowcount(series),
    }


async def schedule_cleanup(maker: async_sessionmaker[AsyncSession]) -> Job | None:
    """Queue the cleanup job unless one is waiting or running. It belongs to the first
    administrator, who sees it in the queue."""
    async with maker() as session:
        pending = await session.scalar(
            select(Job.id).where(
                Job.kind == ingest_service.CLEANUP,
                Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
            )
        )
        if pending is not None:
            return None
        admin = await session.scalar(
            select(User.id).where(User.is_admin, User.is_active).order_by(User.created_at)
        )
        if admin is None:
            return None
        job = await jobs_service.enqueue(
            session, ingest_service.CLEANUP, admin, message="Clean up abandoned uploads"
        )
        await session.commit()
        return job


async def cleanup_loop(maker: async_sessionmaker[AsyncSession], every: float) -> None:
    """Queue the cleanup job every `every` seconds, for as long as the server runs."""
    while True:
        await asyncio.sleep(every)
        with contextlib.suppress(Exception):
            await schedule_cleanup(maker)
