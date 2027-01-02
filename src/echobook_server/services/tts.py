"""Audiobook generation as users and admins see it: TTS providers, preferences, chapter review,
estimates, and queueing the job (the job itself is in `tts.jobs`).

Provider API keys are sealed with the server's SecretBox under API_KEY_PURPOSE. They are opened
only to build a client, and never logged, put in an error or returned."""

import asyncio
import contextlib
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import (
    FINISHED,
    Book,
    BookFile,
    BookStatus,
    Job,
    Permission,
    Repo,
    TtsPreference,
    TtsProvider,
    User,
)
from ..security.crypto import SecretBox
from ..tts import Chapter, Estimate, FFmpeg, OpenAISpeechClient, SpeechClient, estimate
from ..tts.extract import SUPPORTED, Detected, UnsupportedBook, detect_chapters
from ..tts.text import DEFAULT_MAX_CHARS
from . import jobs, library
from .auth import Conflict, InvalidInput
from .orgs import NotFound

API_KEY_PURPOSE = "tts-api-key"
JOB_KIND = "audiobook"
MIN_SPEED, MAX_SPEED = 0.25, 4.0
SAMPLE_MAX_CHARS = 300


# -- clients -----------------------------------------------------------------------------------


def api_key(box: SecretBox, provider: TtsProvider) -> str | None:
    if not provider.api_key_sealed:
        return None
    return box.open(provider.api_key_sealed, API_KEY_PURPOSE).decode()


def client_for(provider: TtsProvider, box: SecretBox) -> SpeechClient:
    """A client for the provider. Tests replace this to keep off the network."""
    return OpenAISpeechClient(
        provider.base_url,
        api_key(box, provider),
        max_concurrency=max(1, provider.max_concurrency),
    )


async def close_client(client: SpeechClient) -> None:
    close = getattr(client, "aclose", None)
    if close is not None:
        await close()


def locate_ffmpeg(settings: Settings) -> FFmpeg:
    """ffmpeg and ffprobe, or FFmpegNotFoundError saying how to install them. Tests replace
    this with a fake."""
    return FFmpeg.locate(settings.ffmpeg_path or None, settings.ffprobe_path or None)


# -- providers ---------------------------------------------------------------------------------


def check_base_url(value: str) -> str:
    url = value.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise InvalidInput("the base URL must start with http:// or https://")
    if parts.username or parts.password:
        raise InvalidInput("put the API key in its own field, not in the URL")
    return url


def check_price(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    try:
        price = Decimal(value.strip())
    except InvalidOperation:
        raise InvalidInput("the price must be a number") from None
    if price < 0 or not price.is_finite():
        raise InvalidInput("the price can't be negative")
    return str(price)


def check_voices(voices: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for voice in voices:
        name = voice.strip()
        if name and name not in seen:
            seen.append(name[:128])
    return seen


def _name(value: str) -> str:
    name = value.strip()
    if not name:
        raise InvalidInput("the name can't be empty")
    return name


async def list_providers(session: AsyncSession, enabled_only: bool) -> Sequence[TtsProvider]:
    query = select(TtsProvider).order_by(TtsProvider.name)
    if enabled_only:
        query = query.where(TtsProvider.enabled.is_(True))
    return (await session.scalars(query)).all()


async def get_provider(
    session: AsyncSession, provider_id: uuid.UUID, enabled_only: bool = False
) -> TtsProvider:
    provider = await session.get(TtsProvider, provider_id)
    if provider is None or (enabled_only and not provider.enabled):
        raise NotFound()
    return provider


async def save_provider(session: AsyncSession, provider: TtsProvider) -> None:
    if not provider.model.strip():
        raise InvalidInput("the model can't be empty")
    if provider.default_voice and provider.voices and provider.default_voice not in provider.voices:
        raise InvalidInput("the default voice must be one of the voices")
    if not 1 <= provider.max_concurrency <= 16:
        raise InvalidInput("max_concurrency must be between 1 and 16")
    if not 100 <= provider.max_chunk_chars <= 100_000:
        raise InvalidInput("max_chunk_chars must be between 100 and 100000")
    session.add(provider)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise Conflict("a provider with that name exists already") from None


def set_fields(provider: TtsProvider, box: SecretBox, changes: dict[str, Any]) -> None:
    """Apply validated changes. `api_key`: a new key (sealed); `clear_api_key`: forget it."""
    if "name" in changes:
        provider.name = _name(changes["name"])
    if "base_url" in changes:
        provider.base_url = check_base_url(changes["base_url"])
    if "model" in changes:
        provider.model = changes["model"].strip()
    if "voices" in changes:
        provider.voices = check_voices(changes["voices"])
    if "default_voice" in changes:
        provider.default_voice = (changes["default_voice"] or "").strip()
    if "price_per_million_chars" in changes:
        provider.price_per_million_chars = check_price(changes["price_per_million_chars"])
    for key in ("max_chunk_chars", "max_concurrency", "enabled"):
        if key in changes and changes[key] is not None:
            setattr(provider, key, changes[key])
    if changes.get("clear_api_key"):
        provider.api_key_sealed = None
    new_key = changes.get("api_key")
    if new_key:
        provider.api_key_sealed = box.seal(new_key.encode(), API_KEY_PURPOSE)


# -- preferences -------------------------------------------------------------------------------


async def preference(session: AsyncSession, user: User) -> TtsPreference:
    """The user's saved choices, or unsaved defaults."""
    found = await session.scalar(select(TtsPreference).where(TtsPreference.user_id == user.id))
    return found or TtsPreference(
        user_id=user.id, provider_id=None, voice="", speed=1.0, read_titles=True
    )


def check_speed(speed: float) -> float:
    if not MIN_SPEED <= speed <= MAX_SPEED:
        raise InvalidInput(f"the speed must be between {MIN_SPEED} and {MAX_SPEED}")
    return speed


async def save_preference(
    session: AsyncSession,
    user: User,
    provider_id: uuid.UUID | None,
    voice: str,
    speed: float,
    read_titles: bool,
) -> TtsPreference:
    if provider_id is not None:
        provider = await get_provider(session, provider_id, enabled_only=True)
        _check_voice(provider, voice)
    row = await preference(session, user)
    row.provider_id = provider_id
    row.voice = voice.strip()
    row.speed = check_speed(speed)
    row.read_titles = read_titles
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:  # saved twice at once: the other request won
        await session.rollback()
        raise Conflict("your preferences changed meanwhile: try again") from None
    return row


def _check_voice(provider: TtsProvider, voice: str) -> None:
    if voice and provider.voices and voice not in provider.voices:
        raise InvalidInput(f"{provider.name} has no voice {voice!r}")


# -- what a generation uses ---------------------------------------------------------------------


@dataclass(frozen=True)
class Choice:
    """The reviewer's change to one detected chapter."""

    index: int
    title: str | None = None
    include: bool | None = None


@dataclass(frozen=True)
class Plan:
    provider: TtsProvider
    voice: str
    speed: float
    read_titles: bool
    file: BookFile
    chapters: list[tuple[int, Chapter]]  # (detected index, chapter), included only

    @property
    def chunk_chars(self) -> int:
        return self.provider.max_chunk_chars or DEFAULT_MAX_CHARS

    def estimate(self) -> Estimate:
        price = self.provider.price_per_million_chars
        return estimate(
            [c for _, c in self.chapters],
            max_chunk_chars=self.chunk_chars,
            read_titles=self.read_titles,
            speed=self.speed,
            price_per_million_chars=Decimal(price) if price else None,
        )


async def choose_provider(
    session: AsyncSession, user: User, provider_id: uuid.UUID | None
) -> TtsProvider:
    """The provider asked for, else the user's preferred one, else the first enabled one."""
    if provider_id is not None:
        return await get_provider(session, provider_id, enabled_only=True)
    pref = await preference(session, user)
    if pref.provider_id is not None:
        found = await session.get(TtsProvider, pref.provider_id)
        if found is not None and found.enabled:
            return found
    providers = await list_providers(session, enabled_only=True)
    if not providers:
        raise Conflict("no text-to-speech provider is set up: ask an administrator to add one")
    return providers[0]


async def choose_voice(
    session: AsyncSession,
    user: User,
    provider: TtsProvider,
    voice: str | None,
    speed: float | None,
    read_titles: bool | None,
) -> tuple[str, float, bool]:
    pref = await preference(session, user)
    if not voice and pref.provider_id == provider.id:
        voice = pref.voice
    voice = (voice or provider.default_voice or (provider.voices or [""])[0]).strip()
    if not voice:
        raise InvalidInput("choose a voice")
    _check_voice(provider, voice)
    return (
        voice,
        check_speed(speed if speed is not None else pref.speed),
        pref.read_titles if read_titles is None else read_titles,
    )


async def source_file(session: AsyncSession, book: Book, file_id: uuid.UUID | None) -> BookFile:
    """The file to read aloud: the one asked for, else the book's first EPUB, else its PDF."""
    files = (
        await session.scalars(
            select(BookFile).where(BookFile.book_id == book.id).order_by(BookFile.position)
        )
    ).all()
    if file_id is not None:
        found = next((f for f in files if f.id == file_id), None)
        if found is None:
            raise NotFound()
        if found.format not in SUPPORTED:
            raise InvalidInput(
                f"{found.format.upper()} files can't be read aloud (EPUB and PDF can)"
            )
        return found
    for fmt in SUPPORTED:
        found = next((f for f in files if f.format == fmt), None)
        if found is not None:
            return found
    raise InvalidInput("the book has no EPUB or PDF to read aloud")


@contextlib.asynccontextmanager
async def scratch(settings: Settings) -> AsyncIterator[Path]:
    root = settings.data_dir / "tmp"
    root.mkdir(parents=True, exist_ok=True)
    path = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="tts-", dir=root))
    try:
        yield path
    finally:
        await asyncio.to_thread(shutil.rmtree, path, True)


async def download(where: library.Place, file: BookFile, target: Path) -> None:
    """Copy a book file from storage to a local path (ffmpeg and the parsers need real files)."""
    tmp = target.with_name(target.name + ".part")
    with tmp.open("wb") as out:
        async for block in library.read_range(where.op, where.full(file.path), 0, file.size):
            await asyncio.to_thread(out.write, block)
    tmp.replace(target)


async def detect_in(path: Path, fmt: str) -> Detected:
    try:
        return await asyncio.to_thread(detect_chapters, path, fmt)
    except UnsupportedBook as exc:
        raise InvalidInput(str(exc)) from None


async def detect(
    session: AsyncSession, settings: Settings, box: SecretBox, book: Book, file: BookFile
) -> Detected:
    """Chapters of a book file, read from the repo's storage."""
    repo = await session.get(Repo, book.repo_id)
    if repo is None:
        raise NotFound()
    where = await library.place(session, box, repo)
    async with scratch(settings) as folder:
        local = folder / f"source.{file.format}"
        await download(where, file, local)
        return await detect_in(local, file.format)


def apply_choices(found: Detected, choices: Sequence[Choice] | None) -> list[tuple[int, Chapter]]:
    """The chapters to read, in order, with the reviewer's titles. Without choices, what the
    detection marked included."""
    by_index = {c.index: c for c in choices or ()}
    for index in by_index:
        if not 0 <= index < len(found.chapters):
            raise InvalidInput(f"there is no chapter {index}")
    result: list[tuple[int, Chapter]] = []
    for index, detected in enumerate(found.chapters):
        choice = by_index.get(index)
        include = detected.include
        title = None
        if choice is not None:
            include = detected.include if choice.include is None else choice.include
            title = None if choice.title is None else choice.title.strip()[:500]
        if include and detected.text.strip():
            result.append((index, detected.as_chapter(title)))
    if not result:
        raise InvalidInput("choose at least one chapter with text")
    return result


async def active_job(session: AsyncSession, book: Book, lock: bool = False) -> Job | None:
    """The book's unfinished audiobook job, if any. With `lock`, a locking read (it sees what
    other transactions committed, even under MariaDB's repeatable read)."""
    query = select(Job).where(
        Job.kind == JOB_KIND, Job.repo_id == book.repo_id, Job.status.not_in(FINISHED)
    )
    if lock:
        query = query.with_for_update()
    rows = await session.scalars(query.execution_options(populate_existing=True))
    return next((j for j in rows if (j.params or {}).get("book_id") == str(book.id)), None)


async def enqueue_generation(
    session: AsyncSession, user: User, book: Book, params: dict[str, Any]
) -> Job:
    """Queue the book's audiobook job, unless one is queued or running (Conflict). The book's
    row lock is taken first, so two requests for one book check one after the other: the second
    sees the first's job. The caller commits, which releases the lock."""
    if not await library.lock_book(session, book.id, BookStatus.READY):
        raise NotFound()
    if await active_job(session, book, lock=True) is not None:
        raise Conflict("an audiobook is being made for this book already")
    return await jobs.enqueue(
        session,
        JOB_KIND,
        user,
        params,
        repo_id=book.repo_id,
        message=f"Audiobook: {book.title}"[:255],
    )


async def writable_book(session: AsyncSession, user: User, book_id: uuid.UUID) -> Book:
    book, _ = await library.book_access(session, user, book_id, Permission.WRITE)
    return book


async def plan(
    session: AsyncSession,
    settings: Settings,
    box: SecretBox,
    user: User,
    book: Book,
    *,
    file_id: uuid.UUID | None,
    provider_id: uuid.UUID | None,
    voice: str | None,
    speed: float | None,
    read_titles: bool | None,
    choices: Sequence[Choice] | None,
) -> Plan:
    provider = await choose_provider(session, user, provider_id)
    chosen_voice, chosen_speed, titles = await choose_voice(
        session, user, provider, voice, speed, read_titles
    )
    file = await source_file(session, book, file_id)
    found = await detect(session, settings, box, book, file)
    return Plan(provider, chosen_voice, chosen_speed, titles, file, apply_choices(found, choices))


def job_params(book: Book, chosen: Plan, choices: Sequence[Choice] | None) -> dict[str, Any]:
    return {
        "book_id": str(book.id),
        "file_id": str(chosen.file.id),
        "file_sha256": chosen.file.sha256,
        "provider_id": str(chosen.provider.id),
        "voice": chosen.voice,
        "speed": chosen.speed,
        "read_titles": chosen.read_titles,
        "choices": [
            {"index": c.index, "title": c.title, "include": c.include} for c in choices or ()
        ],
    }


# -- voice samples -----------------------------------------------------------------------------


class SampleDesk:
    """Voice samples cost the admin money, so each user may ask for `limit` new ones per
    `window` seconds, and samples already made (same provider settings, voice, speed and text)
    are served from a small in-memory cache without counting. Per server process: with several
    replicas each keeps its own count. Checks and records happen without an await in between,
    so concurrent requests in one process can't both slip under the limit."""

    def __init__(
        self,
        limit: int,
        window: float = 3600.0,
        max_bytes: int = 32 * 1024 * 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window = window
        self.max_bytes = max_bytes
        self.clock = clock
        self._asked: dict[uuid.UUID, deque[float]] = {}
        self._cache: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def key(provider: TtsProvider, voice: str, speed: float, text: str) -> tuple[Any, ...]:
        return (provider.id, provider.updated_at, provider.model, voice, speed, text)

    def cached(self, key: tuple[Any, ...]) -> bytes | None:
        audio = self._cache.get(key)
        if audio is not None:
            self._cache.move_to_end(key)
        return audio

    def claim(self, user_id: uuid.UUID) -> float | None:
        """Count a new sample for the user, or the seconds to wait when they've had enough."""
        now = self.clock()
        asked = self._asked.setdefault(user_id, deque())
        while asked and asked[0] <= now - self.window:
            asked.popleft()
        if len(asked) >= self.limit:
            return max(1.0, asked[0] + self.window - now)
        asked.append(now)
        return None

    def keep(self, key: tuple[Any, ...], audio: bytes) -> None:
        if len(audio) > self.max_bytes // 4 or key in self._cache:
            return
        self._cache[key] = audio
        self._bytes += len(audio)
        while self._bytes > self.max_bytes:
            _, dropped = self._cache.popitem(last=False)
            self._bytes -= len(dropped)
