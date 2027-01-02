"""The audiobook job (ARCHITECTURE.md §2.10): read the book, speak each chapter, assemble the M4B
and its read-along alignment, and add them to the book: the M4B as a file of the book (its
audiobook edition), ``alignment.json`` in the book's folder for the read-along sync job.

Tasks: ``text`` (download and split the book into the chapters the user chose), one
``chapter:N`` per chapter, ``assemble`` and ``store``. Work happens in
``<tts_work_dir>/<job id>``: the engine keeps finished chapters there, so a job that was paused,
restarted or retried carries on where it stopped, and never pays for a chunk twice. If the work
directory is lost (another server picked the job up), the missing chapters are made again.

Progress follows the characters spoken. Failures the user can act on (the provider refused,
ffmpeg missing, the book gone, no room) fail the job with a message; the API key is scrubbed
from any message that could echo it.
"""

import asyncio
import contextlib
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import Settings
from ..db import utcnow
from ..ingest.paths import safe_name
from ..jobs import Cancelled, JobContext, JobFailed, JobInterrupted, TaskHandle, default_registry
from ..models import (
    Book,
    BookFile,
    BookStatus,
    Cover,
    CoverKind,
    Job,
    JobStatus,
    Repo,
    TtsProvider,
    User,
)
from ..readalong import jobs as readalong_jobs
from ..security.crypto import SecretBox
from ..services import ingest as ingest_service
from ..services import library
from ..services import tts as service
from ..services.auth import AuthError
from ..services.orgs import Forbidden, NotFound
from .alignment import to_spine
from .client import SpeechClient, TTSError
from .engine import ALIGNMENT_FILE as ALIGNMENT
from .engine import AudiobookGenerator, BookMetadata, GenerationOptions, Progress, VoiceSettings
from .ffmpeg import FFmpeg, FFmpegError, FFmpegNotFoundError
from .text import Chapter

CHAPTERS_FILE = "chapters.json"
GONE = "the book was deleted, or you may no longer change it"
PROGRESS_EVERY = 1.0  # seconds between progress writes while a chapter is spoken


@dataclass
class Run:
    ctx: JobContext
    settings: Settings
    box: SecretBox
    work: Path
    book: Book
    repo: Repo
    file: BookFile
    provider: TtsProvider
    secret: str | None

    def scrub(self, message: str) -> str:
        if self.secret:
            message = message.replace(self.secret, "***")
        return message[:1000]


def _resources(ctx: JobContext) -> tuple[Settings, SecretBox]:
    settings = ctx.resources.get("settings")
    box = ctx.resources.get("box")
    if not isinstance(settings, Settings) or not isinstance(box, SecretBox):
        raise JobFailed("this worker isn't set up for audiobook jobs")
    return settings, box


async def _load(ctx: JobContext, settings: Settings, box: SecretBox) -> Run:
    params = ctx.params
    async with ctx.sessionmaker() as session:
        user = await session.get(User, ctx.owner_user_id)
        if user is None or not user.is_active:
            raise JobFailed(GONE)
        try:
            book = await service.writable_book(session, user, uuid.UUID(params["book_id"]))
        except (NotFound, Forbidden):
            raise JobFailed(GONE) from None
        if book.status != BookStatus.READY:
            raise JobFailed(GONE)
        file = await session.get(BookFile, uuid.UUID(params["file_id"]))
        if file is None or file.book_id != book.id:
            raise JobFailed("the book's file was removed: start again")
        provider = await session.get(TtsProvider, uuid.UUID(params["provider_id"]))
        if provider is None or not provider.enabled:
            raise JobFailed("the text-to-speech provider was removed or turned off")
        repo = await session.get(Repo, book.repo_id)
        assert repo is not None
    try:
        secret = service.api_key(box, provider)
    except Exception:
        raise JobFailed(
            "the provider's API key can't be read: an administrator must set it again"
        ) from None
    work = settings.resolved_tts_work_dir() / str(ctx.job_id)
    return Run(ctx, settings, box, work, book, repo, file, provider, secret)


# -- the book's text ---------------------------------------------------------------------------


async def _chapters(run: Run) -> list[dict[str, Any]]:
    """The chosen chapters, from the work directory, or extracted again."""
    path = run.work / CHAPTERS_FILE
    if path.is_file():
        data: list[dict[str, Any]] = json.loads(await asyncio.to_thread(path.read_text, "utf-8"))
        return data
    await asyncio.to_thread(run.work.mkdir, parents=True, exist_ok=True)
    choices = [service.Choice(**c) for c in run.ctx.params.get("choices") or []]
    async with run.ctx.sessionmaker() as session:
        where = await library.place(session, run.box, run.repo)
    local = run.work / f"source.{run.file.format}"
    try:
        await service.download(where, run.file, local)
        found = await service.detect_in(local, run.file.format)
        chosen = service.apply_choices(found, choices)
    except AuthError as exc:
        raise JobFailed(str(exc)) from None
    finally:
        local.unlink(missing_ok=True)
    data = [
        {
            "index": index,
            "title": c.title,
            "text": c.text,
            "href": c.href,
            "pieces": [p.to_json() for p in found.chapters[index].pieces],
        }
        for index, c in chosen
    ]
    tmp = path.with_name(path.name + ".tmp")
    await asyncio.to_thread(tmp.write_text, json.dumps(data, ensure_ascii=False), "utf-8")
    tmp.replace(path)
    return data


async def _cover(run: Run) -> Path | None:
    async with run.ctx.sessionmaker() as session:
        row = await session.scalar(
            select(Cover).where(Cover.book_id == run.book.id, Cover.kind == CoverKind.ORIGINAL)
        )
        if row is None or row.media_type not in ("image/jpeg", "image/png"):
            return None
        where = await library.place(session, run.box, run.repo)
    target = run.work / ("cover.jpg" if row.media_type == "image/jpeg" else "cover.png")
    if target.is_file():
        return target
    try:
        data = await where.op.read(where.full(row.path))
    except Exception:
        return None  # a book without its cover file still gets its audiobook
    await asyncio.to_thread(target.write_bytes, bytes(data))
    return target


async def _author(run: Run) -> str:
    async with run.ctx.sessionmaker() as session:
        people = (await library.people_of(session, [run.book.id]))[run.book.id]
    return ", ".join(p.name for p in people if p.role == "author")


# -- speaking ----------------------------------------------------------------------------------


def _leaf(error: BaseException) -> BaseException:
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return error


async def _engine(run: Run, step: Any) -> Any:
    """Await an engine call, turning what went wrong into a message the user can act on."""
    try:
        return await step
    except BaseException as caught:
        error = _leaf(caught)
        if isinstance(error, (JobInterrupted, asyncio.CancelledError)):
            raise error from None
        if isinstance(error, TTSError):
            raise JobFailed(run.scrub(f"the text-to-speech provider failed: {error}")) from None
        if isinstance(error, FFmpegNotFoundError):
            raise JobFailed(str(error)) from None
        if isinstance(error, FFmpegError):
            raise JobFailed(f"ffmpeg couldn't make the audio: {error}") from None
        if isinstance(error, ValueError) and "no text" in str(error):
            raise JobFailed(str(error)) from None
        raise


def _generator(
    run: Run,
    chapters: list[dict[str, Any]],
    client: SpeechClient,
    ffmpeg: FFmpeg,
    cover: Path | None,
    author: str,
) -> AudiobookGenerator:
    params = run.ctx.params
    return AudiobookGenerator(
        [Chapter(title=c["title"], text=c["text"], href=c["href"]) for c in chapters],
        BookMetadata(title=run.book.title, author=author, cover=cover, language=run.book.language),
        VoiceSettings(
            model=run.provider.model, voice=str(params["voice"]), speed=float(params["speed"])
        ),
        client=client,
        ffmpeg=ffmpeg,
        work_dir=run.work / "audio",
        options=GenerationOptions(
            max_chunk_chars=run.provider.max_chunk_chars,
            read_titles=bool(params.get("read_titles", True)),
        ),
    )


def _reporter(run: Run, task: TaskHandle | None) -> Any:
    last = 0.0

    async def report(p: Progress) -> None:
        nonlocal last
        now = time.monotonic()
        if p.stage == "chunk_done" and now - last < PROGRESS_EVERY:
            return
        last = now
        if task is not None and p.chunks_total:
            await task.progress(100 * p.chunks_done / p.chunks_total)
        share = p.characters_done / p.characters_total if p.characters_total else 0
        where = (
            f"Chapter {p.chapter_index + 1} of {p.chapter_count}"
            if p.chapter_index is not None
            else "Assembling the audiobook"
        )
        await run.ctx.progress(95 * share, where)

    return report


# -- storing -----------------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _m4b_chapters(alignment: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for chapter in alignment.get("chapters", []):
        start = chapter.get("m4b_start_ms")
        if start is None:
            continue
        out.append(
            {
                "title": chapter.get("title") or f"Chapter {chapter['index'] + 1}",
                "start": start / 1000,
                "end": (start + chapter["duration_ms"]) / 1000,
            }
        )
    return out


async def _store(
    run: Run, m4b: Path, alignment_path: Path, chapters: list[dict[str, Any]]
) -> dict[str, Any]:
    """Copy the M4B into the book's folder as a file of the book, charged to the repo's quota,
    write `alignment.json` beside it (a sidecar, like metadata.opf, its offsets moved into the
    spine items), and queue the read-along sync job that reads it. An M4B already added by an
    earlier run (same content) is kept."""
    alignment = json.loads(await asyncio.to_thread(alignment_path.read_text, "utf-8"))
    to_spine(alignment, chapters)
    title = safe_name(run.book.title, "Audiobook")[:100]
    size = m4b.stat().st_size
    sha = await asyncio.to_thread(_sha256, m4b)
    async with run.ctx.sessionmaker() as session:
        where = await library.place(session, run.box, run.repo)
        existing = await session.scalar(
            select(BookFile).where(BookFile.book_id == run.book.id, BookFile.sha256 == sha)
        )
        if existing is None:
            try:
                await ingest_service.check_room(session, run.repo, size)
            except (ingest_service.NoRoom, Forbidden) as exc:
                raise JobFailed(str(exc)) from None
            book = await session.get(Book, run.book.id)
            if book is None:
                raise JobFailed(GONE)
            name = await library.free_name(session, where, book, f"{title}.m4b", {ALIGNMENT})
            target = f"{book.folder}/{name}"
            positions = await session.scalars(
                select(BookFile.position).where(BookFile.book_id == book.id)
            )
            position = max([*positions, -1]) + 1
    if existing is None:
        with m4b.open("rb") as fh:
            await library.copy_in(where.op, fh, where.full(target))
        async with run.ctx.owned() as session:
            if not await library.lock_book(session, run.book.id, BookStatus.READY):
                await library.remove_quietly(where.op, where.full(target))
                raise JobFailed(GONE)
            row = BookFile(
                book_id=run.book.id,
                path=target,
                name=name,
                position=position,
                format="m4b",
                media_type="audio/mp4",
                size=size,
                sha256=sha,
                duration_ms=alignment.get("duration_ms"),
                chapters=_m4b_chapters(alignment),
            )
            session.add(row)
            await library.charge(session, run.repo, size)
        existing = row
    alignment["m4b"] = existing.name  # the sync job matches the audio by this name
    document = json.dumps(alignment, ensure_ascii=False, indent=1).encode("utf-8")
    async with run.ctx.owned() as session:
        if not await library.lock_book(session, run.book.id, BookStatus.READY):
            raise JobFailed(GONE)
        fresh = await session.get(Book, run.book.id, populate_existing=True)
        assert fresh is not None
        await where.op.write(where.full(f"{fresh.folder}/{ALIGNMENT}"), document)
        await library.write_sidecar(session, where, fresh)
        sync = None
        if await readalong_jobs.wanted(session, where, fresh):
            sync = await readalong_jobs.enqueue(session, run.ctx.owner_user_id, fresh)
    return {
        "book_id": str(run.book.id),
        "m4b_file_id": str(existing.id),
        "alignment": ALIGNMENT,
        "duration_ms": alignment.get("duration_ms"),
        "sync_job_id": str(sync.id) if sync is not None else None,
    }


# -- the job -----------------------------------------------------------------------------------


@default_registry.handler(service.JOB_KIND, concurrency=1)
async def generate(ctx: JobContext) -> dict[str, Any]:
    settings, box = _resources(ctx)
    run = await _load(ctx, settings, box)
    try:
        return await _generate(run)
    except (JobFailed, Cancelled):
        # For good: nothing to resume, so free the scratch space.
        await asyncio.to_thread(shutil.rmtree, run.work, True)
        raise


async def _generate(run: Run) -> dict[str, Any]:
    ctx = run.ctx
    await ctx.plan([("text", "Read the book")])
    counted = await ctx.run_task("text", lambda task: _text_step(run))
    chapters = await _chapters(run)
    labels = [
        (f"chapter:{i}", f"Chapter {i + 1}" + (f": {c['title'][:80]}" if c["title"] else ""))
        for i, c in enumerate(chapters)
    ]
    await ctx.plan(
        [*labels, ("assemble", "Assemble the audiobook"), ("store", "Add it to the book")]
    )
    ctx.auto_progress = False  # progress follows characters spoken, not tasks

    try:
        ffmpeg = service.locate_ffmpeg(run.settings)
    except FFmpegNotFoundError as exc:
        raise JobFailed(str(exc)) from None
    client = service.client_for(run.provider, run.box)
    try:
        cover = await _cover(run)
        generator = _generator(run, chapters, client, ffmpeg, cover, await _author(run))
        for i in range(len(chapters)):

            async def speak(task: TaskHandle, i: int = i) -> dict[str, Any]:
                result = await _engine(
                    run, generator.generate_chapter(i, progress=_reporter(run, task))
                )
                return {"duration_ms": result.duration_ms, "characters": result.text_length}

            await ctx.run_task(f"chapter:{i}", speak)

        async def assemble(task: TaskHandle | None = None) -> dict[str, Any]:
            for index in generator.pending():  # the work directory was lost: make them again
                await ctx.checkpoint()
                await _engine(run, generator.generate_chapter(index, progress=_reporter(run, None)))
            book = await _engine(run, generator.assemble(progress=_reporter(run, task)))
            return {"duration_ms": book.duration_ms}

        await ctx.run_task("assemble", assemble)

        async def store(task: TaskHandle) -> dict[str, Any]:
            m4b = generator.work_dir / "book.m4b"
            alignment = generator.work_dir / ALIGNMENT
            if not (m4b.is_file() and alignment.is_file()):
                await assemble()
            return await _store(run, m4b, alignment, chapters)

        stored = await ctx.run_task("store", store) or {}
    finally:
        await service.close_client(client)
    await asyncio.to_thread(shutil.rmtree, run.work, True)
    await ctx.progress(100, "Done")
    return {**stored, "chapters": len(chapters), "characters": (counted or {}).get("characters")}


async def _text_step(run: Run) -> dict[str, Any]:
    chapters = await _chapters(run)
    return {"chapters": len(chapters), "characters": sum(len(c["text"]) for c in chapters)}


# -- scratch space -----------------------------------------------------------------------------


async def sweep(maker: async_sessionmaker[AsyncSession], settings: Settings) -> list[str]:
    """Remove work directories no job will resume: the job is gone, done, cancelled, or failed
    longer ago than a failed job may be retried (`failed_retention_hours`). Each server process
    sweeps its own `tts_work_dir` (it may be local to the machine). Returns what it removed."""
    root = settings.resolved_tts_work_dir()
    if not root.is_dir():
        return []
    names: dict[uuid.UUID, Path] = {}
    for path in await asyncio.to_thread(lambda: list(root.iterdir())):
        try:
            names[uuid.UUID(path.name)] = path
        except ValueError:
            continue  # not ours
    if not names:
        return []
    cutoff = utcnow() - timedelta(hours=settings.failed_retention_hours)
    async with maker() as session:
        rows = (
            await session.execute(
                select(Job.id, Job.status, Job.finished_at).where(Job.id.in_(list(names)))
            )
        ).all()
    found = {row.id: row for row in rows}
    removed = []
    for job_id, path in names.items():
        row = found.get(job_id)
        stale = (
            row is None
            or row.status in (JobStatus.DONE, JobStatus.CANCELLED)
            or (
                row.status == JobStatus.FAILED
                and (row.finished_at is None or row.finished_at < cutoff)
            )
        )
        if stale:
            await asyncio.to_thread(shutil.rmtree, path, True)
            removed.append(path.name)
    return removed


async def sweep_loop(
    maker: async_sessionmaker[AsyncSession], settings: Settings, every: float
) -> None:
    """Sweep the work directory every `every` seconds, for as long as the process runs."""
    while True:
        with contextlib.suppress(Exception):
            await sweep(maker, settings)
        await asyncio.sleep(every)
