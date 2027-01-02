"""/api/v1/tts and /api/v1/books/{id}/audiobook: audiobook generation (ARCHITECTURE.md §2.10).

Administrators manage text-to-speech providers; API keys go in and never come out (responses
say only whether one is set). Every signed-in user sees the enabled providers and keeps
preferences. Generating an audiobook for a book needs write permission on its repo: review the
detected chapters, get an estimate, then start the job and follow it with the job event stream
(`/api/v1/jobs/{id}/events`). The result is added to the book as an M4B file, with
`alignment.json` (read-along timings) beside it in the book's folder."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from ..config import Settings
from ..models import Permission, TtsPreference, TtsProvider, User
from ..services import ingest, library
from ..services import tts as service
from ..tts import SpeechRequest, TTSError
from ..tts.extract import Detection
from .deps import AdminUser, Box, CurrentUser, Session
from .errors import service_errors

router = APIRouter(prefix="/api/v1", tags=["tts"])

VoiceName = Annotated[str, Field(max_length=128)]
CHECK_PHRASE = "EchoBook can read to you."
SAMPLE_PHRASE = "This is how your audiobook will sound."


class ProviderOut(BaseModel):
    id: uuid.UUID
    name: str
    model: str
    voices: list[str]
    default_voice: str
    has_api_key: bool  # the key itself is never returned
    # Decimal text, in the admin's currency; null when not set.
    price_per_million_chars: str | None
    max_chunk_chars: int
    max_concurrency: int
    enabled: bool
    base_url: str | None  # administrators only
    created_at: datetime
    updated_at: datetime


class NewProvider(BaseModel):
    name: str = Field(max_length=128)
    base_url: str = Field(max_length=1024, description="Including the API version: .../v1")
    model: str = Field(max_length=128)
    voices: list[VoiceName] = Field(default_factory=list, max_length=500)
    default_voice: VoiceName = ""
    api_key: str | None = Field(default=None, max_length=4096, description="Write-only")
    price_per_million_chars: str | None = Field(default=None, max_length=32)
    max_chunk_chars: int = 4096
    max_concurrency: int = 2
    enabled: bool = True


class ProviderPatch(BaseModel):
    """Omitted fields stay as they are. `api_key` replaces the key; `clear_api_key` removes it."""

    name: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=1024)
    model: str | None = Field(default=None, max_length=128)
    voices: list[VoiceName] | None = Field(default=None, max_length=500)
    default_voice: VoiceName | None = None
    api_key: str | None = Field(default=None, max_length=4096, description="Write-only")
    clear_api_key: bool = False
    price_per_million_chars: str | None = Field(default=None, max_length=32)
    max_chunk_chars: int | None = None
    max_concurrency: int | None = None
    enabled: bool | None = None


class ProviderCheck(BaseModel):
    ok: bool
    error: str | None
    voices: list[str] | None  # what the provider lists (null: it has no voice list)
    audio_bytes: int  # size of the test phrase's audio


class CheckRequest(BaseModel):
    voice: VoiceName | None = None


class SampleRequest(BaseModel):
    voice: VoiceName | None = None
    speed: float = 1.0
    text: str = Field(default="", max_length=service.SAMPLE_MAX_CHARS)


class Preferences(BaseModel):
    provider_id: uuid.UUID | None = None
    voice: VoiceName = ""
    speed: float = 1.0
    read_titles: bool = True


class ChapterOut(BaseModel):
    index: int
    title: str
    href: str | None  # EPUB: path in the archive (and #fragment); PDF: page=N
    characters: int
    preview: str  # the chapter's first 200 characters
    include: bool  # suggested: empty chapters and front/back matter are left out


class ChaptersOut(BaseModel):
    file_id: uuid.UUID
    format: str
    method: Detection  # how the chapters were found: toc, spine, outline, headings, pages
    chapters: list[ChapterOut]


class ChapterChoice(BaseModel):
    index: int = Field(ge=0)
    title: str | None = Field(default=None, max_length=500)
    include: bool | None = None


class GenerationIn(BaseModel):
    """Every field is optional: the defaults come from your preferences, then the provider."""

    file_id: uuid.UUID | None = None
    provider_id: uuid.UUID | None = None
    voice: VoiceName | None = None
    speed: float | None = None
    read_titles: bool | None = None
    # Changes to the detected chapters; chapters not listed keep the suggested `include`.
    chapters: list[ChapterChoice] | None = Field(default=None, max_length=5000)


class EstimateOut(BaseModel):
    file_id: uuid.UUID
    provider_id: uuid.UUID
    voice: str
    speed: float
    read_titles: bool
    chapters: int
    characters: int  # what the provider bills
    requests: int
    duration_seconds: int  # rough
    m4b_bytes: int  # rough
    cost: str | None  # decimal text, in the provider's price currency
    room_left_bytes: int | None  # in the repo's quota (null: no limit)
    fits: bool  # whether the audiobook should fit in the room left


class GenerationOut(BaseModel):
    job_id: uuid.UUID
    estimate: EstimateOut


def _provider_out(row: TtsProvider, admin: bool) -> ProviderOut:
    return ProviderOut(
        id=row.id,
        name=row.name,
        model=row.model,
        voices=list(row.voices or []),
        default_voice=row.default_voice,
        has_api_key=bool(row.api_key_sealed),
        price_per_million_chars=row.price_per_million_chars,
        max_chunk_chars=row.max_chunk_chars,
        max_concurrency=row.max_concurrency,
        enabled=row.enabled,
        base_url=row.base_url if admin else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


# -- providers ---------------------------------------------------------------------------------


@router.get("/tts/providers")
async def list_providers(user: CurrentUser, session: Session) -> list[ProviderOut]:
    """Enabled providers (administrators see all, with their base URLs)."""
    rows = await service.list_providers(session, enabled_only=not user.is_admin)
    return [_provider_out(r, user.is_admin) for r in rows]


@router.post("/tts/providers", status_code=status.HTTP_201_CREATED)
async def create_provider(
    body: NewProvider, _admin: AdminUser, session: Session, box: Box
) -> ProviderOut:
    """Add a provider (administrators). The API key is sealed and never returned."""
    async with service_errors(session):
        row = TtsProvider(api_key_sealed=None)
        service.set_fields(row, box, body.model_dump())
        await service.save_provider(session, row)
    await session.commit()
    return _provider_out(row, True)


@router.get("/tts/providers/{provider_id}")
async def get_provider(provider_id: uuid.UUID, user: CurrentUser, session: Session) -> ProviderOut:
    async with service_errors(session):
        row = await service.get_provider(session, provider_id, enabled_only=not user.is_admin)
    return _provider_out(row, user.is_admin)


@router.patch("/tts/providers/{provider_id}")
async def update_provider(
    provider_id: uuid.UUID, body: ProviderPatch, _admin: AdminUser, session: Session, box: Box
) -> ProviderOut:
    async with service_errors(session):
        row = await service.get_provider(session, provider_id)
        service.set_fields(row, box, body.model_dump(exclude_unset=True))
        await service.save_provider(session, row)
    await session.commit()
    return _provider_out(row, True)


@router.delete("/tts/providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider(provider_id: uuid.UUID, _admin: AdminUser, session: Session) -> None:
    """Remove a provider. Jobs that were going to use it fail with a message."""
    async with service_errors(session):
        row = await service.get_provider(session, provider_id)
    await session.delete(row)
    await session.commit()


@router.post("/tts/providers/{provider_id}/check")
async def check_provider(
    provider_id: uuid.UUID,
    _admin: AdminUser,
    session: Session,
    box: Box,
    body: CheckRequest | None = None,
) -> ProviderCheck:
    """Ask the provider for its voices and speak a short test phrase. A failure is reported in
    the body (with the API key removed), not as an HTTP error."""
    async with service_errors(session):
        row = await service.get_provider(session, provider_id)
    voice = (body.voice if body else None) or row.default_voice or (row.voices or ["alloy"])[0]
    secret = service.api_key(box, row)
    client = service.client_for(row, box)
    try:
        voices = await client.list_voices()
        audio = await client.synthesize(
            SpeechRequest(model=row.model, voice=voice, input=CHECK_PHRASE)
        )
    except TTSError as exc:
        message = str(exc).replace(secret, "***") if secret else str(exc)
        return ProviderCheck(ok=False, error=message[:1000], voices=None, audio_bytes=0)
    finally:
        await service.close_client(client)
    return ProviderCheck(ok=True, error=None, voices=voices, audio_bytes=len(audio))


@router.post(
    "/tts/providers/{provider_id}/sample",
    response_class=Response,
    responses={200: {"content": {"audio/mpeg": {}}, "description": "MP3 audio"}},
)
async def sample(
    provider_id: uuid.UUID,
    body: SampleRequest,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> Response:
    """Hear a voice: a short MP3 of `text` (or a standard phrase), at most 300 characters. Each
    user may ask for `ECHOBOOK_TTS_SAMPLES_PER_HOUR` new samples an hour (429 with Retry-After
    beyond that); asking again for the same sample is served from a cache and doesn't count."""
    async with service_errors(session):
        row = await service.get_provider(session, provider_id, enabled_only=True)
        voice, speed, _ = await service.choose_voice(
            session, user, row, body.voice, body.speed, True
        )
    text = body.text.strip() or SAMPLE_PHRASE
    desk = _sample_desk(request)
    key = desk.key(row, voice, speed, text)
    audio = desk.cached(key)
    if audio is None:
        wait = desk.claim(user.id)
        if wait is not None:
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "you've heard enough samples for now: try again later",
                headers={"Retry-After": str(int(wait))},
            )
        client = service.client_for(row, box)
        try:
            audio = await client.synthesize(
                SpeechRequest(model=row.model, voice=voice, input=text, speed=speed)
            )
        except TTSError:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "the provider didn't answer") from None
        finally:
            await service.close_client(client)
        desk.keep(key, audio)
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})


def _sample_desk(request: Request) -> service.SampleDesk:
    desk: service.SampleDesk | None = getattr(request.app.state, "tts_samples", None)
    if desk is None:
        desk = service.SampleDesk(_settings(request).tts_samples_per_hour)
        request.app.state.tts_samples = desk
    return desk


# -- preferences -------------------------------------------------------------------------------


def _preferences(row: TtsPreference) -> Preferences:
    return Preferences(
        provider_id=row.provider_id, voice=row.voice, speed=row.speed, read_titles=row.read_titles
    )


@router.get("/tts/preferences")
async def get_preferences(user: CurrentUser, session: Session) -> Preferences:
    """Your defaults for new audiobooks."""
    return _preferences(await service.preference(session, user))


@router.put("/tts/preferences")
async def put_preferences(body: Preferences, user: CurrentUser, session: Session) -> Preferences:
    async with service_errors(session):
        row = await service.save_preference(
            session, user, body.provider_id, body.voice, body.speed, body.read_titles
        )
    await session.commit()
    return _preferences(row)


# -- generating --------------------------------------------------------------------------------


@router.get("/books/{book_id}/audiobook/chapters")
async def chapters(
    book_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
    file_id: uuid.UUID | None = None,
) -> ChaptersOut:
    """The chapters found in the book's EPUB or PDF (or in `file_id`), to review before
    generating (write permission)."""
    async with service_errors(session):
        book = await service.writable_book(session, user, book_id)
        file = await service.source_file(session, book, file_id)
        found = await service.detect(session, _settings(request), box, book, file)
    return ChaptersOut(
        file_id=file.id,
        format=found.format,
        method=found.method,
        chapters=[
            ChapterOut(
                index=i,
                title=c.title,
                href=c.href,
                characters=len(c.text),
                preview=c.text[:200],
                include=c.include,
            )
            for i, c in enumerate(found.chapters)
        ],
    )


async def _estimate(
    request: Request, user: User, session: Session, box: Box, book_id: uuid.UUID, body: GenerationIn
) -> tuple[EstimateOut, service.Plan, list[service.Choice] | None]:
    book, acc = await library.book_access(session, user, book_id, Permission.WRITE)
    choices = (
        [service.Choice(c.index, c.title, c.include) for c in body.chapters]
        if body.chapters is not None
        else None
    )
    chosen = await service.plan(
        session,
        _settings(request),
        box,
        user,
        book,
        file_id=body.file_id,
        provider_id=body.provider_id,
        voice=body.voice,
        speed=body.speed,
        read_titles=body.read_titles,
        choices=choices,
    )
    guess = chosen.estimate()
    left = await ingest.room_left(session, acc.repo)
    out = EstimateOut(
        file_id=chosen.file.id,
        provider_id=chosen.provider.id,
        voice=chosen.voice,
        speed=chosen.speed,
        read_titles=chosen.read_titles,
        chapters=guess.chapters,
        characters=guess.characters,
        requests=guess.requests,
        duration_seconds=guess.duration_seconds,
        m4b_bytes=guess.m4b_bytes,
        cost=str(guess.cost) if guess.cost is not None else None,
        room_left_bytes=left,
        fits=left is None or guess.m4b_bytes <= left,
    )
    return out, chosen, choices


@router.post("/books/{book_id}/audiobook/estimate")
async def estimate(
    book_id: uuid.UUID,
    body: GenerationIn,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> EstimateOut:
    """What generating would take and cost: characters (what providers bill), requests, a rough
    length and size, and whether it fits in the repo's quota."""
    async with service_errors(session):
        out, _, _ = await _estimate(request, user, session, box, book_id, body)
    return out


@router.post("/books/{book_id}/audiobook", status_code=status.HTTP_202_ACCEPTED)
async def generate(
    book_id: uuid.UUID,
    body: GenerationIn,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> GenerationOut:
    """Start generating the audiobook (write permission on the book's repo). Follow the job at
    `/api/v1/jobs/{job_id}` or its event stream. One generation per book at a time (409); 413
    when the estimate doesn't fit in the quota."""
    async with service_errors(session):
        out, chosen, choices = await _estimate(request, user, session, box, book_id, body)
        if not out.fits:
            raise ingest.NoRoom("the audiobook won't fit in the space left in your storage quota")
        book = await service.writable_book(session, user, book_id)
        job = await service.enqueue_generation(
            session, user, book, service.job_params(book, chosen, choices)
        )
    await session.commit()
    if request.app.state.worker is not None:
        request.app.state.worker.wake()
    return GenerationOut(job_id=job.id, estimate=out)
