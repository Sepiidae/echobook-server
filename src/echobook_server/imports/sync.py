"""The import job (`import.sync`): bring a connection's books into its repo through the ingest
pipeline, then the reading progress that goes with them (ARCHITECTURE.md §2.11).

Each new book of the source becomes an ingest item (source `import`): its files are downloaded
into the staging area within the upload limit and the space left, then the usual identify job
checks them by content, proposes the source's metadata (see `refine`) and finds duplicates, and
the organise job files the book. Books the repo already has (same ISBN, or title and author) are
linked, not downloaded again. A re-sync looks only at books changed since the last clean run, and
adds only files the book didn't have. Every step is safe to repeat: a run that stops part way
is resumed by the queue and finds its own records.
"""

import asyncio
import contextlib
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..db import utcnow
from ..ingest import jobs as ingest_jobs
from ..ingest import staging
from ..ingest.paths import safe_name
from ..jobs import JobContext, JobFailed, TaskHandle, default_registry
from ..library.metadata import BookMetadata
from ..metadata import Format
from ..metadata.detect import detect
from ..models import (
    FINISHED,
    ImportConnection,
    ImportProgress,
    ImportRecord,
    IngestFile,
    IngestItem,
    IngestSource,
    IngestStatus,
    Job,
    Permission,
    Repo,
    User,
)
from ..security.crypto import SecretBox
from ..services import imports as service
from ..services import ingest as ingest_service
from ..services import jobs as jobs_service
from ..services import repos
from ..services.orgs import Forbidden, NotFound
from .base import ImportSource
from .mapping import asset_key, book_assets, file_names, fingerprint, merge, proposal
from .models import (
    Asset,
    AssetKind,
    Book,
    Capability,
    ImportSourceError,
    MediaKind,
    ResponseTooLarge,
    SourceInfo,
)
from .progress import apply as progress_into_reading
from .progress import on_organised


@dataclass(frozen=True)
class Env:
    settings: Settings
    box: SecretBox


def _env(ctx: JobContext) -> Env:
    settings = ctx.resources.get("settings")
    box = ctx.resources.get("box")
    if not isinstance(settings, Settings) or not isinstance(box, SecretBox):
        raise JobFailed("this worker isn't set up for import jobs")
    return Env(settings, box)


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None or b is None:
        return a or b
    if (a.tzinfo is None) != (b.tzinfo is None):
        return a if a.replace(tzinfo=None) >= b.replace(tzinfo=None) else b
    return max(a, b)


NO_ROOM = "there isn't enough space left in your storage quota"


class _BookFailed(Exception):
    """One book couldn't be imported; the others go on."""


@default_registry.handler(service.SYNC, concurrency=2)
async def sync(ctx: JobContext) -> dict[str, Any]:
    env = _env(ctx)
    connection_id = uuid.UUID(ctx.params["connection_id"])
    full = bool(ctx.params.get("full"))
    async with ctx.sessionmaker() as session:
        row = await session.get(ImportConnection, connection_id)
        owner = await session.get(User, ctx.owner_user_id) if ctx.owner_user_id else None
        if row is None:
            raise JobFailed("the connection was deleted")
        if owner is None or not owner.is_active or owner.id != row.owner_user_id:
            raise JobFailed("only the connection's owner can import from it")
        try:
            await repos.access(session, owner, row.repo_id, Permission.MANAGE)
        except (Forbidden, NotFound):
            raise JobFailed("you no longer manage the repo this connection fills") from None
    await _claim(ctx, connection_id)
    await ctx.plan(
        [("connect", "Connect"), ("books", "Import books"), ("progress", "Import progress")]
    )
    try:
        async with service.opened(env.settings, env.box, row, user=owner) as source:
            info = await source.check()
            await ctx.run_task("connect", lambda task: _connected(info))
            books = await ctx.run_task(
                "books", lambda task: _books(ctx, env, row, owner, source, full, task)
            )
            progress = await ctx.run_task(
                "progress", lambda task: _progress(ctx, row, owner, source, info)
            )
    except service.SourceFailed as exc:
        await _note_error(ctx, row.id, str(exc))
        raise JobFailed(str(exc)) from None
    except ImportSourceError as exc:
        message = f"{row.name}: {exc or type(exc).__name__}"
        await _note_error(ctx, row.id, message)
        raise JobFailed(message) from None
    books = books or {}
    async with ctx.owned() as session:
        values: dict[str, Any] = {"last_synced_at": utcnow(), "last_error": ""}
        if not books.get("failed") and books.get("newest"):
            values["sync_cursor"] = datetime.fromisoformat(books["newest"])
        await session.execute(
            update(ImportConnection)
            .where(ImportConnection.id == row.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
    return {"books": books.get("counts", {}), "failed": books.get("failed", 0), **(progress or {})}


async def _claim(ctx: JobContext, connection_id: uuid.UUID) -> None:
    """Make this job the connection's one import, in one conditional UPDATE: only if no other
    import of it is queued or running (an old job retried from the Queue included)."""
    finished = select(Job.id).where(Job.status.in_(FINISHED))
    async with ctx.owned() as session:
        claimed = await session.execute(
            update(ImportConnection)
            .where(
                ImportConnection.id == connection_id,
                or_(
                    ImportConnection.last_job_id.is_(None),
                    ImportConnection.last_job_id == ctx.job_id,
                    ImportConnection.last_job_id.in_(finished),
                ),
            )
            .values(last_job_id=ctx.job_id)
            .execution_options(synchronize_session=False)
        )
        won = ingest_service._rowcount(claimed) == 1
    if not won:
        raise JobFailed("another import from this connection is queued or running")


async def _connected(info: SourceInfo) -> dict[str, Any]:
    return {"server": info.name, "version": info.version, "user": info.user}


async def _note_error(ctx: JobContext, connection_id: uuid.UUID, message: str) -> None:
    with contextlib.suppress(Exception):
        async with ctx.owned() as session:
            await session.execute(
                update(ImportConnection)
                .where(ImportConnection.id == connection_id)
                .values(last_error=message[:2000])
                .execution_options(synchronize_session=False)
            )


# -- books -------------------------------------------------------------------------------------


async def _books(
    ctx: JobContext,
    env: Env,
    row: ImportConnection,
    owner: User,
    source: ImportSource,
    full: bool,
    task: TaskHandle,
) -> dict[str, Any]:
    since = None if full else row.sync_cursor
    wanted = set(row.config.get("library_ids") or [])
    libraries = [
        lib.source_id
        for lib in [lib async for lib in source.libraries()]
        if lib.kind != MediaKind.PODCAST and (not wanted or lib.source_id in wanted)
    ]
    counts: dict[str, int] = {}
    newest: datetime | None = None
    failed = 0
    seen = 0
    for library_id in libraries:
        async for book in source.books(library_id, since=since):
            await ctx.checkpoint()
            seen += 1
            newest = _later(newest, book.updated_at)
            try:
                async with ctx.owned() as session:
                    verdict = await service.classify(session, row, book)
                    if verdict.status == "duplicate" and verdict.record is None:
                        session.add(_record(row, book, "duplicate", verdict.book_id))
            except IntegrityError:
                # The source listed this book twice (or it came in meanwhile): seen already.
                counts["pending"] = counts.get("pending", 0) + 1
                continue
            status = verdict.status
            if status in ("new", "changed"):
                try:
                    await _import_one(ctx, env, row, owner, source, book, verdict)
                    status = "queued"
                except _BookFailed:
                    status = "failed"
                    failed += 1
            counts[status] = counts.get(status, 0) + 1
            if seen % 10 == 0:
                await task.progress(0, f"{seen} books looked at")
    return {
        "counts": counts,
        "failed": failed,
        "newest": newest.isoformat() if newest else None,
    }


def _record(
    row: ImportConnection, book: Book, status: str, book_id: uuid.UUID | None
) -> ImportRecord:
    return ImportRecord(
        connection_id=row.id,
        source_id=book.source_id[:255],
        title=book.title[:512],
        status=status,
        book_id=book_id,
        assets=[],
        fingerprint="",
        source_updated_at=_aware(book.updated_at),
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)  # sources without a zone mean UTC


async def _import_one(
    ctx: JobContext,
    env: Env,
    row: ImportConnection,
    owner: User,
    source: ImportSource,
    book: Book,
    verdict: service.Classified,
) -> None:
    """Download one book's files into a new ingest item and queue its identify job."""
    assets: list[Asset] = list(verdict.assets)
    cover = book.cover if book.cover is not None and (book.cover.url or book.cover.path) else None
    if verdict.status == "changed":
        cover = None  # the book has its cover
    names = file_names(assets, cover)
    root = env.settings.resolved_staging_dir()
    hint = proposal(book)
    try:
        ids = await _start_item(ctx, env, row, owner, book, verdict, hint)
    except IntegrityError:
        raise _BookFailed("the source listed this book twice") from None
    item_id, staging_path, record_id = ids
    await asyncio.to_thread(staging.remove, root, staging_path)
    try:
        received = await _download_all(
            ctx, env, row, item_id, staging_path, source, assets, cover, names
        )
        await _queue(ctx, row, book, item_id, record_id, received, assets)
    except (ImportSourceError, ingest_service.NoRoom, Forbidden, OSError) as exc:
        message = _failure(exc)
        await _give_up(ctx, env, item_id, record_id, message)
        if isinstance(exc, ingest_service.NoRoom | Forbidden):
            raise JobFailed(message) from None
        raise _BookFailed(message) from None


async def _start_item(
    ctx: JobContext,
    env: Env,
    row: ImportConnection,
    owner: User,
    book: Book,
    verdict: service.Classified,
    hint: BookMetadata,
) -> tuple[uuid.UUID, str, uuid.UUID]:
    """The ingest item the book's files go to (a new one, or the one a stopped run left), and
    its record."""
    async with ctx.owned() as session:
        repo = await session.get(Repo, row.repo_id)
        assert repo is not None
        item = verdict.stale_item
        if item is not None:
            item = await session.get(IngestItem, item.id)
            assert item is not None
            await session.execute(delete(IngestFile).where(IngestFile.item_id == item.id))
        else:
            item = IngestItem(
                repo_id=repo.id,
                uploader_id=owner.id,
                source=IngestSource.IMPORT,
                status=IngestStatus.UPLOADING,
                name=safe_name(hint.display_title(), "import")[:255],
                staging_path="",
                total_size=0,
                book_id=verdict.book_id,
            )
            session.add(item)
            await session.flush()
            item.staging_path = item.id.hex
        # Abandoned (the job died for good) it is cleaned up like an abandoned upload.
        item.expires_at = utcnow() + timedelta(hours=env.settings.upload_expiry_hours)
        record = (
            await session.get(ImportRecord, verdict.record.id) if verdict.record else None
        ) or _record(row, book, "queued", verdict.book_id)
        record.status, record.item_id, record.error = "queued", item.id, ""
        record.title = book.title[:512]
        record.metadata_hint = hint.model_dump(mode="json")
        record.source_updated_at = _aware(book.updated_at)
        session.add(record)
        await session.flush()
        return item.id, item.staging_path, record.id


def _failure(exc: Exception) -> str:
    if isinstance(exc, OSError):
        return "the staging area couldn't take the files"
    return str(exc) or type(exc).__name__


async def _download_all(
    ctx: JobContext,
    env: Env,
    row: ImportConnection,
    item_id: uuid.UUID,
    staging_path: str,
    source: ImportSource,
    assets: list[Asset],
    cover: Asset | None,
    names: list[str],
) -> list[tuple[int, str, int]]:
    """Each file into the staging area, within the upload limit and the space left. An
    audiobook served as a zip of tracks (Storyteller) is unpacked into its tracks."""
    root = env.settings.resolved_staging_dir()
    received: list[tuple[int, str, int]] = []
    total = 0
    position = 0
    everything = [*assets, *([cover] if cover else [])]
    for asset, name in zip(everything, names, strict=True):
        async with ctx.sessionmaker() as session:
            repo = await session.get(Repo, row.repo_id)
            assert repo is not None
            room = await ingest_service.room_left(session, repo, exclude=item_id)
        cap = env.settings.max_upload_bytes - total
        limited_by_room = room is not None and room - total < cap
        if room is not None:
            cap = min(cap, room - total)
        if cap <= 0:
            if asset is cover:
                break
            raise ingest_service.NoRoom(NO_ROOM)
        path = staging.file_path(root, staging_path, position)
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        handle = await asyncio.to_thread(path.open, "wb")
        try:
            write = _writer(ctx, handle.write)
            try:
                done = await source.download(asset, write, max_bytes=cap)
            except ResponseTooLarge:
                if asset is cover:
                    break
                if limited_by_room:
                    raise ingest_service.NoRoom(NO_ROOM) from None
                raise ResponseTooLarge(
                    f"{asset.name!r} is bigger than this server's upload limit"
                ) from None
            except ImportSourceError:
                if asset is cover:
                    break  # a book without its cover still imports
                raise
        finally:
            await asyncio.to_thread(handle.close)
        if asset.kind == AssetKind.AUDIO and await asyncio.to_thread(_is_plain_zip, path):
            archive = staging.item_dir(root, staging_path) / "tracks.zip"
            await asyncio.to_thread(path.replace, archive)
            try:
                tracks = await asyncio.to_thread(
                    staging.unpack_zip,
                    archive,
                    staging.item_dir(root, staging_path),
                    position,
                    env.settings.max_upload_files,
                    cap,
                    NO_ROOM if limited_by_room else "the audiobook unpacks to more than the limit",
                )
            except staging.UnpackError as exc:
                if limited_by_room:
                    raise ingest_service.NoRoom(str(exc)) from None
                raise ImportSourceError(f"{asset.name!r}: {exc}") from None
            finally:
                await asyncio.to_thread(archive.unlink, missing_ok=True)
            for track in tracks:
                received.append((position, track.path, track.size))
                position += 1
                total += track.size
            continue
        received.append((position, name, done.size))
        position += 1
        total += done.size
    return received


def _is_plain_zip(path: Path) -> bool:
    """A zip that isn't itself a book format (EPUB, CBZ): a bundle of files."""
    with path.open("rb") as fh:
        if detect(fh) != Format.UNKNOWN:
            return False
    return zipfile.is_zipfile(path)


CHECK_EVERY = 8 * 1024 * 1024


def _writer(ctx: JobContext, write: Callable[[bytes], Any]) -> Callable[[bytes], Any]:
    """Write chunks to the staging file, stopping for a cancel or pause every few megabytes."""
    since = 0

    async def out(chunk: bytes) -> None:
        nonlocal since
        await asyncio.to_thread(write, chunk)
        since += len(chunk)
        if since >= CHECK_EVERY:
            since = 0
            await ctx.checkpoint()

    return out


async def _queue(
    ctx: JobContext,
    row: ImportConnection,
    book: Book,
    item_id: uuid.UUID,
    record_id: uuid.UUID,
    received: list[tuple[int, str, int]],
    assets: list[Asset],
) -> None:
    async with ctx.owned() as session:
        for position, name, size in received:
            session.add(
                IngestFile(item_id=item_id, position=position, path=name, size=size, received=size)
            )
        moved = await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.UPLOADING)
            .values(
                status=IngestStatus.IDENTIFYING,
                total_size=sum(size for _, _, size in received),
                expires_at=None,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if ingest_service._rowcount(moved) != 1:
            raise ImportSourceError("the item was removed while its files came in")
        repo = await session.get(Repo, row.repo_id)
        assert repo is not None
        await ingest_service.check_room(session, repo, 0, lock=True)
        item = await session.get(IngestItem, item_id, populate_existing=True)
        assert item is not None
        job = await jobs_service.enqueue(
            session,
            ingest_service.IDENTIFY,
            item.uploader_id,
            {"item_id": str(item_id)},
            repo_id=item.repo_id,
            message=f"Identify {item.name}",
        )
        item.job_id = job.id
        record = await session.get(ImportRecord, record_id)
        assert record is not None
        record.assets = sorted({*(record.assets or []), *(asset_key(a) for a in assets)})
        record.fingerprint = fingerprint(book_assets(book))


async def _give_up(
    ctx: JobContext, env: Env, item_id: uuid.UUID, record_id: uuid.UUID, message: str
) -> None:
    async with ctx.owned() as session:
        await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item_id, IngestItem.status == IngestStatus.UPLOADING)
            .values(
                status=IngestStatus.REJECTED,
                error=message[:2000],
                retryable=False,
                expires_at=None,
                updated_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(ImportRecord)
            .where(ImportRecord.id == record_id)
            .values(status="failed", error=message[:2000], updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        staging_path = await session.scalar(
            select(IngestItem.staging_path).where(IngestItem.id == item_id)
        )
    if staging_path:
        await asyncio.to_thread(staging.remove, env.settings.resolved_staging_dir(), staging_path)


# -- progress ----------------------------------------------------------------------------------


async def _progress(
    ctx: JobContext,
    row: ImportConnection,
    owner: User,
    source: ImportSource,
    info: SourceInfo,
) -> dict[str, Any]:
    if not row.config.get("import_progress", True) or Capability.PROGRESS not in info.capabilities:
        return {"progress": 0}
    mapping: dict[str, uuid.UUID] = {k: uuid.UUID(v) for k, v in (row.user_map or {}).items()}
    users = [u async for u in source.users()] if Capability.USERS in info.capabilities else []
    single = not users  # the source shows only the credentials' own user: that's the owner
    if info.user and not any(v == owner.id for v in mapping.values()):
        for user in users:
            if user.username.casefold() == info.user.casefold():
                mapping.setdefault(user.source_id, owner.id)
    async with ctx.sessionmaker() as session:
        records = {
            source_id: record_id
            for source_id, record_id in await session.execute(
                select(ImportRecord.source_id, ImportRecord.id).where(
                    ImportRecord.connection_id == row.id
                )
            )
        }
        repo = await session.get(Repo, row.repo_id)
        assert repo is not None
        readers: dict[uuid.UUID, bool] = {}
        for reader in {*mapping.values(), owner.id}:
            person = await session.get(User, reader)
            readers[reader] = bool(
                person is not None
                and person.is_active
                and (reader == owner.id or owner.is_admin)
                and await repos.permission(session, person, repo) is not None
            )
    imported = 0
    async for progress in source.progress():
        await ctx.checkpoint()
        target: uuid.UUID | None = owner.id if single else mapping.get(progress.user_id)
        record_id = records.get(progress.book_id)
        if target is None or record_id is None or not readers.get(target):
            continue
        await _save_progress(ctx, record_id, target, progress)
        imported += 1
    return {"progress": imported}


async def _save_progress(
    ctx: JobContext, record_id: uuid.UUID, user_id: uuid.UUID, progress: Any
) -> None:
    values = {
        "fraction": progress.fraction,
        "seconds": progress.position.seconds,
        "page": progress.position.page,
        "locator": (progress.position.locator or None),
        "finished": progress.finished,
        "source_updated_at": _aware(progress.updated_at),
    }
    async with ctx.owned() as session:
        existing = await session.scalar(
            select(ImportProgress).where(
                ImportProgress.record_id == record_id, ImportProgress.user_id == user_id
            )
        )
        if existing is None:
            session.add(ImportProgress(record_id=record_id, user_id=user_id, **values))
        else:
            for key, value in values.items():
                setattr(existing, key, value)
        await session.flush()
        record = await session.get(ImportRecord, record_id)
        if record is not None:
            await service.refresh_record(session, record)
            # Here already: into the user's reading progress now (else when it arrives).
            await progress_into_reading(session, record)


# -- the identify job's view of an imported item -----------------------------------------------


async def refine(
    session: AsyncSession, item: IngestItem, found: BookMetadata
) -> tuple[BookMetadata, bool | None]:
    """The source's metadata over what the files say, and whether the connection asks for every
    book to be reviewed (False) or leaves it to the repo's rule (None)."""
    record = await session.scalar(select(ImportRecord).where(ImportRecord.item_id == item.id))
    if record is None:
        return found, None
    connection = await session.get(ImportConnection, record.connection_id)
    # A connection can only make approval stricter than the repo's rule, never skip it.
    auto = False if connection and connection.config.get("auto_approve") is False else None
    if not record.metadata_hint:
        return found, auto
    try:
        hint = BookMetadata.model_validate(record.metadata_hint)
    except ValueError:
        return found, auto
    return merge(found, hint), auto


ingest_jobs.REFINERS[IngestSource.IMPORT] = refine
ingest_jobs.ORGANISED[IngestSource.IMPORT] = on_organised
