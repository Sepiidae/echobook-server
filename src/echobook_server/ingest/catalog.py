"""The catalog jobs (ARCHITECTURE.md §2.12): download a book chosen from a public-domain catalog
into the staging area and hand it to the identify job, like a finished upload; and refresh
Project Gutenberg's offline catalog.

The download job works on an ingest item made when the user asked (source `catalog`, status
`uploading`), so the usual rules hold: the space left is checked before the download (which stops
at it) and again, under a lock, before identification; a rejected item stops the job; a failure
with a message fails the item for good and takes back its staged bytes.
"""

import asyncio
import contextlib
import time
import uuid
from pathlib import Path
from typing import IO, Any

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..catalogs import Acquisition, CatalogError, NotFound, ResponseTooLarge, UnsafeURL
from ..catalogs.download import extension_for
from ..db import utcnow
from ..jobs import JobContext, JobFailed, TaskHandle, default_registry
from ..models import IngestFile, IngestItem, IngestStatus, Repo
from ..security.crypto import SecretBox
from ..services import catalogs as catalog_service
from ..services import ingest as ingest_service
from ..services import jobs as jobs_service
from ..services.orgs import Forbidden
from ..services.orgs import NotFound as NoSuchThing
from . import staging
from .jobs import Env, _claim, _env, _guarded
from .paths import safe_name

PROGRESS_EVERY = 2.0  # seconds between progress reports (and cancel checks) while downloading


def _catalogs(ctx: JobContext) -> catalog_service.Catalogs:
    found = ctx.resources.get("catalogs")
    if not isinstance(found, catalog_service.Catalogs):
        raise JobFailed("this worker isn't set up for catalog downloads")
    return found


@default_registry.handler(catalog_service.ADD, concurrency=2)
async def add(ctx: JobContext) -> dict[str, Any]:
    env = _env(ctx)
    catalogs = _catalogs(ctx)
    item_id = uuid.UUID(ctx.params["item_id"])
    item = await _claim(ctx, item_id, IngestStatus.UPLOADING, IngestStatus.UPLOADING)
    if item is None:
        return {"skipped": True}
    await ctx.plan([("download", "Download"), ("stage", "Hand over for identification")])

    async def body() -> dict[str, Any]:
        got = await ctx.run_task("download", lambda task: _download(ctx, env, catalogs, item, task))
        staged = await ctx.run_task("stage", lambda task: _stage(ctx, env, item, got or {}))
        return staged or {}

    result: dict[str, Any] = await _guarded(ctx, env, item, IngestStatus.UPLOADING, body())
    return result


async def _download(
    ctx: JobContext,
    env: Env,
    catalogs: catalog_service.Catalogs,
    item: IngestItem,
    task: TaskHandle,
) -> dict[str, Any]:
    async with env.maker() as session:
        try:
            catalog = await catalogs.get(session, env.box, ctx.params["catalog"])
        except catalog_service.CatalogOff:
            raise JobFailed("an administrator turned this catalog off") from None
        except NoSuchThing:
            raise JobFailed("this catalog is no longer offered") from None
        repo = await session.get(Repo, item.repo_id)
        if repo is None:
            raise JobFailed("the repo is gone")
        try:
            room = await ingest_service.room_left(session, repo, exclude=item.id)
        except Forbidden as exc:
            raise JobFailed(str(exc)) from None
    limit = env.settings.max_upload_bytes
    too_big = "the book is larger than the server accepts"
    if room is not None and room < limit:
        limit, too_big = max(room, 0), "there isn't enough space left in your storage quota"
    declared = item.total_size or None
    target = staging.file_path(env.staging_root, item.staging_path, 0)
    handle: IO[bytes] = await asyncio.to_thread(_open, target)
    received = 0
    last = time.monotonic()

    async def write(chunk: bytes) -> None:
        nonlocal received, last
        await asyncio.to_thread(handle.write, chunk)
        received += len(chunk)
        if time.monotonic() - last >= PROGRESS_EVERY:
            last = time.monotonic()
            await ctx.checkpoint()
            if declared:
                await task.progress(min(99.0, 100 * received / declared))

    acquisition = Acquisition(url=ctx.params["url"], media_type=ctx.params.get("media_type", ""))
    try:
        result = await catalog.download(acquisition, write, max_bytes=limit)
    except ResponseTooLarge:
        raise JobFailed(too_big) from None
    except (NotFound, UnsafeURL):
        raise JobFailed(f"{catalog.name} no longer offers this file") from None
    except CatalogError as exc:
        raise JobFailed(f"{catalog.name} couldn't be reached: {exc}; try adding it again") from None
    finally:
        await asyncio.to_thread(handle.close)
    if result.size == 0:
        raise JobFailed(f"{catalog.name} sent an empty file")
    return {
        "size": result.size,
        "sha256": result.sha256,
        "media_type": result.media_type,
        "extension": result.extension,
    }


def _open(path: Path) -> IO[bytes]:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("wb")


async def _stage(
    ctx: JobContext, env: Env, item: IngestItem, got: dict[str, Any]
) -> dict[str, Any]:
    size = int(got.get("size") or 0)
    extension = str(got.get("extension") or extension_for(str(got.get("media_type") or "")))
    hints = ctx.params.get("hints") or {}
    name = safe_name(f"{item.name}{extension}", f"book{extension}")
    async with ctx.owned() as session:
        repo = await session.get(Repo, item.repo_id)
        if repo is None:
            raise JobFailed("the repo is gone")
        try:
            await ingest_service.check_room(session, repo, size, exclude=item.id, lock=True)
        except ingest_service.NoRoom as exc:
            raise JobFailed(str(exc)) from None
        except Forbidden as exc:
            raise JobFailed(str(exc)) from None
        moved = await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item.id, IngestItem.status == IngestStatus.UPLOADING)
            .values(status=IngestStatus.IDENTIFYING, total_size=size, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        if ingest_service._rowcount(moved) != 1:
            raise JobFailed("the book was rejected while it downloaded")
        await session.execute(delete(IngestFile).where(IngestFile.item_id == item.id))
        session.add(IngestFile(item_id=item.id, position=0, path=name, size=size, received=size))
        job = await jobs_service.enqueue(
            session,
            ingest_service.IDENTIFY,
            item.uploader_id,
            {"item_id": str(item.id), "catalog": hints},
            repo_id=item.repo_id,
            message=f"Identify {item.name}",
        )
        await session.execute(
            update(IngestItem)
            .where(IngestItem.id == item.id)
            .values(job_id=job.id)
            .execution_options(synchronize_session=False)
        )
    return {"size": size, "identify_job_id": str(job.id)}


# -- the Gutenberg catalog ----------------------------------------------------------------------


@default_registry.handler(catalog_service.REFRESH, concurrency=1)
async def refresh(ctx: JobContext) -> dict[str, Any]:
    """Download Project Gutenberg's offline catalog again (from the mirror) for search."""
    catalogs = _catalogs(ctx)
    await ctx.progress(message="Downloading Project Gutenberg's catalog")
    try:
        books = await catalogs.gutenberg.index.refresh()
    except CatalogError as exc:
        async with ctx.owned() as session:
            await catalog_service.record_index(session, None, str(exc)[:500])
        raise JobFailed(f"Project Gutenberg's catalog couldn't be downloaded: {exc}") from None
    async with ctx.owned() as session:
        await catalog_service.record_index(session, books)
    return {"books": books}


async def schedule_refresh(
    maker: async_sessionmaker[AsyncSession], box: SecretBox, due_hours: float
) -> uuid.UUID | None:
    async with maker() as session:
        job = await catalog_service.schedule_refresh(session, box, due_hours=due_hours)
        await session.commit()
        return job.id if job is not None else None


async def refresh_loop(
    maker: async_sessionmaker[AsyncSession], box: SecretBox, due_hours: float, every: float
) -> None:
    """Queue the Gutenberg refresh whenever the last one is older than `due_hours`, checking
    every `every` seconds, for as long as the server runs."""
    while True:
        await asyncio.sleep(every)
        with contextlib.suppress(Exception):
            await schedule_refresh(maker, box, due_hours)
