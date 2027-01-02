"""/api/v1/catalogs: search public-domain catalogs and add their books to a library.

1. `GET /api/v1/catalogs` lists the catalogs that are turned on.
2. `GET /api/v1/catalogs/{slug}/search?q=...&page=1` pages through results; without `q`, catalogs
   that can (`browsable`) list their newest books. Entries carry a `cover` link to
   `GET /api/v1/catalogs/{slug}/cover`, which fetches the image through the server (signed links
   only, images only, cached).
3. `GET /api/v1/catalogs/{slug}/entries/{id}` has the details and every downloadable `format`.
4. `POST /api/v1/catalogs/{slug}/add` with `entry_id`, `repo_id` and optionally one format's
   `url` queues a download job. The book then goes through review like an upload: follow
   `job_id` on /api/v1/jobs and `item_id` on /api/v1/ingest.

Administrators turn catalogs on and off, and give the Standard Ebooks Patrons Circle address,
with `/api/v1/catalogs/settings`, and refresh Project Gutenberg's offline catalog with
`POST /api/v1/catalogs/gutenberg/refresh` (it also refreshes itself once a day).
"""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..catalogs import (
    Acquisition,
    Catalog,
    CatalogEntry,
    CatalogError,
    GutenbergCatalog,
    RateLimited,
)
from ..catalogs import NotFound as NotInCatalog
from ..catalogs.download import extension_for
from ..config import Settings
from ..services import catalogs as catalog_service
from .deps import AdminUser, Box, CurrentUser, Session
from .errors import service_errors
from .jobs import job_out
from .schemas import JobOut

router = APIRouter(prefix="/api/v1/catalogs", tags=["catalogs"])

Slug = Literal["gutenberg", "standard-ebooks", "librivox"]
KINDS: dict[str, list[Literal["ebook", "audiobook"]]] = {
    "gutenberg": ["ebook", "audiobook"],
    "standard-ebooks": ["ebook"],
    "librivox": ["audiobook"],
}


class CatalogOut(BaseModel):
    slug: Slug
    name: str
    homepage: str
    enabled: bool
    kinds: list[Literal["ebook", "audiobook"]]
    browsable: bool  # lists its newest books when searched without `q`
    # False when only part of the catalog is reachable (Standard Ebooks without Patrons Circle
    # access: only its newest releases); `note` says why.
    full_catalog: bool
    note: str | None


class FormatOut(BaseModel):
    url: str  # pass it back as `url` to add this format
    media_type: str
    size: int | None  # bytes, as the catalog reports it (approximate or missing)
    title: str | None  # "EPUB3 (with images)", "M4B audiobook", "3: Chapter 3"
    extension: str


class EntryOut(BaseModel):
    catalog: Slug
    id: str  # may contain "/" (Standard Ebooks: "jane-austen/emma")
    title: str
    kind: Literal["ebook", "audiobook"]
    authors: list[str]
    narrators: list[str]
    language: str | None
    subjects: list[str]
    description: str | None
    cover: str | None  # a link to GET /api/v1/catalogs/{slug}/cover; send the bearer token
    source_url: str | None  # the book's page on the catalog's site, for attribution
    rights: str | None
    duration_seconds: int | None
    related_urls: list[str]  # e.g. the Gutenberg text a LibriVox recording was read from
    formats: list[FormatOut]  # best first; search results may leave them out (see details)


class EntryPage(BaseModel):
    entries: list[EntryOut]
    page: int
    has_more: bool
    total: int | None


class AddToLibrary(BaseModel):
    entry_id: str = Field(min_length=1, max_length=300)
    repo_id: uuid.UUID
    url: str | None = Field(default=None, max_length=2000)  # a format's url; default: the best


class AddOut(BaseModel):
    item_id: uuid.UUID  # the ingest item: GET /api/v1/ingest/{item_id}
    job_id: uuid.UUID  # the download job: GET /api/v1/jobs/{job_id}
    format: FormatOut


class IndexStatusOut(BaseModel):
    refreshed_at: datetime | None
    books: int | None
    error: str | None  # why the last refresh failed, if it did


class CatalogSettingsOut(BaseModel):
    enabled: dict[str, bool]
    standard_ebooks_patron: bool  # whether a Patrons Circle address is set (it isn't shown)
    gutenberg_index: IndexStatusOut
    gutenberg_refresh_hours: float  # 0: refreshed only on request


class CatalogSettingsIn(BaseModel):
    enabled: dict[str, bool] | None = None
    # The Patrons Circle email address; null removes it; leave it out to keep it.
    standard_ebooks_patron_email: str | None = Field(default=None, max_length=320)


def _catalogs(request: Request) -> catalog_service.Catalogs:
    found: catalog_service.Catalogs = request.app.state.catalogs
    return found


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _wake(request: Request) -> None:
    worker = request.app.state.worker
    if worker is not None:
        worker.wake()


@asynccontextmanager
async def catalog_errors(session: AsyncSession, name: str = "the catalog") -> AsyncIterator[None]:
    """Service errors as usual; a turned-off catalog or unknown book is a 404, a catalog that
    won't answer a 502 (503 with Retry-After when it is rate limiting us)."""
    async with service_errors(session):
        try:
            yield
        except catalog_service.CatalogOff:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "this catalog is turned off") from None
        except NotInCatalog:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "the catalog has no such book") from None
        except RateLimited:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"{name} is busy: try again in a minute",
                headers={"Retry-After": "60"},
            ) from None
        except CatalogError:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"{name} didn't answer properly: try again later"
            ) from None


def _format(acquisition: Acquisition) -> FormatOut:
    return FormatOut(
        url=acquisition.url,
        media_type=acquisition.media_type,
        size=acquisition.size,
        title=acquisition.title,
        extension=extension_for(acquisition.media_type),
    )


def _entry(
    catalogs: catalog_service.Catalogs,
    entry: CatalogEntry,
    formats: tuple[Acquisition, ...] | None = None,
) -> EntryOut:
    return EntryOut(
        catalog=entry.catalog,  # type: ignore[arg-type]
        id=entry.id,
        title=entry.title,
        kind=entry.kind.value,
        authors=list(entry.authors),
        narrators=list(entry.narrators),
        language=entry.language,
        subjects=list(entry.subjects),
        description=entry.description,
        cover=catalogs.cover_link(entry.catalog, entry.cover_url),
        source_url=entry.source_url,
        rights=entry.rights,
        duration_seconds=entry.duration_seconds,
        related_urls=list(entry.related_urls),
        formats=[_format(a) for a in (entry.acquisitions if formats is None else formats)],
    )


def _describe(catalog: Catalog, config: catalog_service.CatalogConfig, enabled: bool) -> CatalogOut:
    full, note = True, None
    if catalog.slug == "standard-ebooks" and not config.patron_email:
        full = False
        note = (
            "Only the newest releases: searching the whole catalog needs Standard Ebooks "
            "Patrons Circle access, which an administrator can add."
        )
    return CatalogOut(
        slug=catalog.slug,  # type: ignore[arg-type]
        name=catalog.name,
        homepage=catalog.homepage,
        enabled=enabled,
        kinds=KINDS[catalog.slug],
        browsable=catalog.browsable,
        full_catalog=full,
        note=note,
    )


@router.get("")
async def list_catalogs(
    request: Request, user: CurrentUser, session: Session, box: Box
) -> list[CatalogOut]:
    """The catalogs that are turned on (administrators also see those turned off)."""
    catalogs = _catalogs(request)
    config = await catalog_service.load_config(session, box)
    return [
        _describe(catalogs.build(slug, config), config, config.on(slug))
        for slug in catalog_service.SLUGS
        if config.on(slug) or user.is_admin
    ]


@router.get("/settings")
async def get_settings(
    request: Request, admin: AdminUser, session: Session, box: Box
) -> CatalogSettingsOut:
    """Administrators only."""
    config = await catalog_service.load_config(session, box)
    index = await catalog_service.index_status(session)
    return CatalogSettingsOut(
        enabled=config.enabled,
        standard_ebooks_patron=bool(config.patron_email),
        gutenberg_index=IndexStatusOut(
            refreshed_at=index.refreshed_at, books=index.books, error=index.error
        ),
        gutenberg_refresh_hours=_settings(request).catalog_index_refresh_hours,
    )


@router.put("/settings")
async def put_settings(
    body: CatalogSettingsIn, request: Request, admin: AdminUser, session: Session, box: Box
) -> CatalogSettingsOut:
    """Turn catalogs on or off (`{"enabled": {"librivox": false}}`) and set or remove
    (`null`) the Standard Ebooks Patrons Circle address. Fields left out stay as they are."""
    patron_given = "standard_ebooks_patron_email" in body.model_fields_set
    async with service_errors(session):
        await catalog_service.save_config(
            session,
            box,
            enabled=body.enabled,
            patron_email=body.standard_ebooks_patron_email if patron_given else None,
            clear_patron=patron_given and body.standard_ebooks_patron_email is None,
        )
    await session.commit()
    return await get_settings(request, admin, session, box)


@router.post("/gutenberg/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_gutenberg(
    request: Request, admin: AdminUser, session: Session, box: Box
) -> JobOut:
    """Download Project Gutenberg's offline catalog again now. 409 if a refresh is already
    queued or running."""
    async with catalog_errors(session):
        await _catalogs(request).get(session, box, "gutenberg")
        job = await catalog_service.schedule_refresh(session, box, admin.id, due_hours=0)
        if job is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "a refresh is already on its way")
    await session.commit()
    _wake(request)
    return job_out(job)


@router.get("/{slug}/search")
async def search(
    slug: Slug,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
    q: Annotated[str, Query(max_length=200)] = "",
    page: Annotated[int, Query(ge=1, le=1000)] = 1,
) -> EntryPage:
    """Books matching `q` (title, author, subject words), a page at a time; without `q`, the
    newest books of a `browsable` catalog. Search results may have no `formats` yet: the
    details have them. 503 with Retry-After while Gutenberg's offline catalog is first
    downloaded."""
    catalogs = _catalogs(request)
    async with catalog_errors(session):
        catalog = await catalogs.get(session, box, slug)
        if (
            isinstance(catalog, GutenbergCatalog)
            and catalog.search_url is None
            and not await catalog.index.loaded()
        ):
            await catalog_service.schedule_refresh(session, box, user.id, due_hours=0)
            await session.commit()
            _wake(request)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Project Gutenberg's catalog is being downloaded: try again in a minute",
                headers={"Retry-After": "30"},
            )
        found = await (catalog.search(q, page) if q.strip() else catalog.browse(page))
    return EntryPage(
        entries=[_entry(catalogs, e) for e in found.entries],
        page=found.page,
        has_more=found.has_more,
        total=found.total,
    )


@router.get("/{slug}/entries/{entry_id:path}")
async def entry(
    slug: Slug,
    entry_id: Annotated[str, Path(max_length=300)],
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> EntryOut:
    """One book with every format it can be downloaded in, best first."""
    catalogs = _catalogs(request)
    async with catalog_errors(session):
        catalog = await catalogs.get(session, box, slug)
        found = await catalog.get(entry_id)
        formats = await catalog.acquisitions(entry_id)
    return _entry(catalogs, found, formats)


@router.post("/{slug}/add", status_code=status.HTTP_202_ACCEPTED)
async def add(
    slug: Slug,
    body: AddToLibrary,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> AddOut:
    """Download a book into a repo you may write to; it then waits for review like an upload
    (or is approved at once if the repo approves automatically). 413 if its size is known and
    doesn't fit in the space left."""
    catalogs = _catalogs(request)
    async with catalog_errors(session):
        catalog = await catalogs.get(session, box, slug)
        found = await catalog.get(body.entry_id)
        formats = await catalog.acquisitions(body.entry_id)
        item, job = await catalog_service.queue_add(
            session,
            _settings(request),
            user,
            catalog,
            found,
            formats,
            body.repo_id,
            body.url,
        )
    await session.commit()
    _wake(request)
    chosen = next(a for a in formats if a.url == job.params["url"])
    return AddOut(item_id=item.id, job_id=job.id, format=_format(chosen))


@router.get(
    "/{slug}/cover",
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}, "image/png": {}}}},
)
async def cover(
    slug: Slug,
    src: Annotated[str, Query(max_length=2000)],
    sig: Annotated[str, Query(max_length=64)],
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> Response:
    """A cover from an entry's `cover` link, fetched through the server. Only links the server
    handed out work, and only raster images come back."""
    catalogs = _catalogs(request)
    async with catalog_errors(session):
        catalog = await catalogs.get(session, box, slug)
        try:
            body, media_type = await catalogs.cover(catalog, src, sig)
        except CatalogError:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no cover") from None
    return Response(
        body,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )
