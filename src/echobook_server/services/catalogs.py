"""Public-domain catalogs as the server offers them (ARCHITECTURE.md §2.12): which ones are turned
on, the clients built for them, signed cover links, and "add to library", which queues a job that
downloads the book into the staging area and hands it to the usual identify, review and organise
path (`ingest.catalog` has the jobs).

Settings live in `server_setting`, one row per switch, so two administrators changing different
switches never overwrite each other. The Standard Ebooks patron email is sealed at rest.
"""

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..catalogs import (
    Acquisition,
    Catalog,
    CatalogEntry,
    CatalogError,
    CatalogHttp,
    GutenbergCatalog,
    LibriVoxCatalog,
    StandardEbooksCatalog,
    UnsafeURL,
)
from ..catalogs.http import check_url
from ..config import Settings
from ..db import utcnow
from ..ingest import staging
from ..ingest.paths import safe_name
from ..library.metadata import BookMetadata, Contributor
from ..metadata import Confidence
from ..models import IngestItem, IngestSource, IngestStatus, Job, JobStatus, Permission, User
from ..models.server import ServerSetting
from ..security.crypto import SecretBox
from . import jobs, repos
from .auth import InvalidInput
from .ingest import NoRoom, check_room
from .orgs import NotFound

ADD = "catalog.add"
REFRESH = "catalog.gutenberg_refresh"
SLUGS = ("gutenberg", "standard-ebooks", "librivox")
ENABLED_KEY = "catalogs.enabled.{slug}"
PATRON_KEY = "catalogs.standard_ebooks_patron"
INDEX_KEY = "catalogs.gutenberg_index"
PATRON_PURPOSE = "catalogs.standard_ebooks_patron"
MAX_COVER_BYTES = 5 * 1024 * 1024
COVER_TTL = 24 * 3600.0


class CatalogOff(Exception):
    """The catalog exists but an administrator turned it off."""


@dataclass(frozen=True)
class CatalogConfig:
    enabled: dict[str, bool]
    patron_email: str | None

    def on(self, slug: str) -> bool:
        return self.enabled.get(slug, True)


# -- settings ----------------------------------------------------------------------------------


async def _put(session: AsyncSession, key: str, value: dict[str, Any]) -> None:
    """Set one setting row, inserting it if it's new. The caller commits."""
    row = await session.get(ServerSetting, key, with_for_update=True, populate_existing=True)
    if row is not None:
        row.value = value
        row.updated_at = utcnow()
        await session.flush()
        return
    try:
        async with session.begin_nested():
            session.add(ServerSetting(key=key, value=value))
    except IntegrityError:  # another request added it first: change theirs
        row = await session.get(ServerSetting, key, with_for_update=True, populate_existing=True)
        assert row is not None
        row.value = value
        row.updated_at = utcnow()
        await session.flush()


async def _values(session: AsyncSession, prefix: str) -> dict[str, dict[str, Any]]:
    rows = await session.scalars(
        select(ServerSetting)
        .where(ServerSetting.key.startswith(prefix, autoescape=True))
        .execution_options(populate_existing=True)
    )
    return {row.key: row.value for row in rows.all()}


async def load_config(session: AsyncSession, box: SecretBox) -> CatalogConfig:
    values = await _values(session, "catalogs.")
    enabled = {
        slug: bool(values.get(ENABLED_KEY.format(slug=slug), {}).get("enabled", True))
        for slug in SLUGS
    }
    patron = None
    sealed = values.get(PATRON_KEY, {}).get("sealed")
    if isinstance(sealed, str) and sealed:
        try:
            patron = box.open(sealed, PATRON_PURPOSE).decode()
        except Exception:  # sealed with another key (a restore elsewhere): ask for it again
            patron = None
    return CatalogConfig(enabled, patron)


async def save_config(
    session: AsyncSession,
    box: SecretBox,
    enabled: dict[str, bool] | None = None,
    patron_email: str | None = None,
    clear_patron: bool = False,
) -> None:
    """Change the switches given; leave the rest. The caller commits."""
    for slug, on in (enabled or {}).items():
        if slug not in SLUGS:
            raise InvalidInput(f"there is no catalog called {slug!r}")
        await _put(session, ENABLED_KEY.format(slug=slug), {"enabled": bool(on)})
    if clear_patron:
        await _put(session, PATRON_KEY, {"sealed": None})
    elif patron_email is not None:
        email = patron_email.strip()
        if not email or "@" not in email or len(email) > 320:
            raise InvalidInput("the Patrons Circle email address doesn't look right")
        await _put(session, PATRON_KEY, {"sealed": box.seal(email.encode(), PATRON_PURPOSE)})


@dataclass(frozen=True)
class IndexStatus:
    refreshed_at: datetime | None
    books: int | None
    error: str | None


async def index_status(session: AsyncSession) -> IndexStatus:
    row = await session.get(ServerSetting, INDEX_KEY, populate_existing=True)
    value = row.value if row is not None else {}
    when = value.get("refreshed_at")
    books = value.get("books")
    error = value.get("error")
    return IndexStatus(
        refreshed_at=datetime.fromisoformat(when) if isinstance(when, str) else None,
        books=books if isinstance(books, int) else None,
        error=error if isinstance(error, str) and error else None,
    )


async def record_index(session: AsyncSession, books: int | None, error: str | None = None) -> None:
    """Note a refresh (or a failed one, which keeps the last good time). The caller commits."""
    previous = await index_status(session)
    value: dict[str, Any] = {
        "refreshed_at": (utcnow() if error is None else previous.refreshed_at),
        "books": books if error is None else previous.books,
        "error": error or "",
    }
    if isinstance(value["refreshed_at"], datetime):
        value["refreshed_at"] = value["refreshed_at"].isoformat()
    await _put(session, INDEX_KEY, value)


# -- the catalogs --------------------------------------------------------------------------------


class Catalogs:
    """The catalog clients of one server process, sharing one `CatalogHttp` (so per-host rate
    limits hold across them) and, for Gutenberg, one index."""

    def __init__(self, http: CatalogHttp, data_dir: Path, cover_key: bytes) -> None:
        self.http = http
        self._cover_key = cover_key
        self.gutenberg = GutenbergCatalog(
            http, index_path=data_dir / "catalogs" / "gutenberg" / "pg_catalog.csv.gz"
        )
        self.librivox = LibriVoxCatalog(http)
        self._standard_ebooks: tuple[str | None, StandardEbooksCatalog] = (
            None,
            StandardEbooksCatalog(http),
        )

    def build(self, slug: str, config: CatalogConfig) -> Catalog:
        if slug == "gutenberg":
            return self.gutenberg
        if slug == "librivox":
            return self.librivox
        if slug == "standard-ebooks":
            patron, catalog = self._standard_ebooks
            if patron != config.patron_email:
                catalog = StandardEbooksCatalog(self.http, patron_email=config.patron_email)
                self._standard_ebooks = (config.patron_email, catalog)
            return catalog
        raise NotFound()

    async def get(self, session: AsyncSession, box: SecretBox, slug: str) -> Catalog:
        """The catalog if it is turned on; NotFound or CatalogOff otherwise."""
        if slug not in SLUGS:
            raise NotFound()
        config = await load_config(session, box)
        if not config.on(slug):
            raise CatalogOff(slug)
        return self.build(slug, config)

    # -- covers: only links this server handed out are fetched ---------------------------------

    def _signature(self, slug: str, url: str) -> str:
        message = f"{slug}\n{url}".encode()
        return hmac.new(self._cover_key, message, hashlib.sha256).hexdigest()[:32]

    def cover_link(self, slug: str, url: str | None) -> str | None:
        if not url:
            return None
        query = urlencode({"src": url, "sig": self._signature(slug, url)})
        return f"/api/v1/catalogs/{slug}/cover?{query}"

    async def cover(self, catalog: Catalog, url: str, signature: str) -> tuple[bytes, str]:
        """A cover image (checked to be a raster image by its bytes) from a link we signed,
        on one of the catalog's own hosts. Kept in the response cache for a day."""
        if not hmac.compare_digest(self._signature(catalog.slug, url), signature):
            raise NotFound()
        try:
            check_url(url, catalog.download_hosts)
        except UnsafeURL:
            raise NotFound() from None
        fetched = await self.http.get(
            url,
            allowed_hosts=catalog.download_hosts,
            cache_ttl=COVER_TTL,
            max_bytes=MAX_COVER_BYTES,
            ok_statuses=(200, 404, 403, 410),
        )
        media_type = staging.image_type(fetched.body[:16]) if fetched.status == 200 else None
        if media_type is None:
            raise NotFound()
        return fetched.body, media_type


def cover_key(master_key: bytes) -> bytes:
    """The key cover links are signed with, derived from the server's master key (so every
    replica signs alike) and good for nothing else."""
    return hashlib.sha256(b"echobook-catalog-cover-v1\x00" + master_key).digest()


# -- add to library -----------------------------------------------------------------------------


def hints(entry: CatalogEntry) -> dict[str, Any]:
    """What the catalog says about a book, kept with the job and the ingest item: it fills the
    proposal and keeps the attribution (source page and rights statement)."""
    return {
        "catalog": entry.catalog,
        "id": entry.id,
        "title": entry.title,
        "kind": entry.kind.value,
        "authors": list(entry.authors),
        "narrators": list(entry.narrators),
        "language": entry.language,
        "subjects": list(entry.subjects[:50]),
        "description": (entry.description or "")[:20_000] or None,
        "source_url": entry.source_url,
        "rights": entry.rights,
        "related_urls": list(entry.related_urls),
    }


def apply_hints(meta: BookMetadata, found: dict[str, Any]) -> BookMetadata:
    """The proposal with the catalog's curated metadata over what the files said: title,
    authors, narrators, language and description when the catalog has them, its subjects
    added, and the catalog id as an identifier."""

    def text(key: str) -> str | None:
        value = found.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def names(key: str) -> list[str]:
        value = found.get(key)
        if not isinstance(value, list):
            return []
        return [n.strip()[:255] for n in value if isinstance(n, str) and n.strip()]

    data = meta.model_dump()
    if title := text("title"):
        data["title"] = title[:512]
    authors, narrators = names("authors"), names("narrators")
    people: list[dict[str, Any]] = []
    if authors:
        people += [{"name": n, "role": "author"} for n in authors]
    else:
        people += [c for c in data["contributors"] if c["role"] == "author"]
    if narrators:
        people += [{"name": n, "role": "narrator"} for n in narrators]
    else:
        people += [c for c in data["contributors"] if c["role"] == "narrator"]
    people += [c for c in data["contributors"] if c["role"] not in ("author", "narrator")]
    data["contributors"] = [Contributor.model_validate(p) for p in people][:100]
    if language := text("language"):
        data["language"] = language[:35]
    if description := text("description"):
        data["description"] = description[:20_000]
    subjects = list(dict.fromkeys([*data["subjects"], *names("subjects")]))
    data["subjects"] = subjects[:100]
    catalog, book = text("catalog"), text("id")
    if catalog and book:
        data["identifiers"] = {**data["identifiers"], catalog: book}
    return BookMetadata.model_validate(data)


HINTED_CONFIDENCE = Confidence.EMBEDDED


async def queue_add(
    session: AsyncSession,
    settings: Settings,
    user: User,
    catalog: Catalog,
    entry: CatalogEntry,
    acquisitions: tuple[Acquisition, ...],
    repo_id: uuid.UUID,
    acquisition_url: str | None,
) -> tuple[IngestItem, Job]:
    """Queue the download of one format of a book into a repo the user may write to. The ingest
    item is made now (source `catalog`, waiting for its bytes) so it shows in the queue and its
    declared size counts against the quota from the start. The caller commits."""
    acc = await repos.access(session, user, repo_id, Permission.WRITE)
    if not acquisitions:
        raise InvalidInput("the catalog lists no file to download for this book")
    if acquisition_url is None:
        chosen = acquisitions[0]
    else:
        match = [a for a in acquisitions if a.url == acquisition_url]
        if not match:
            raise InvalidInput("that format isn't one the catalog lists for this book")
        chosen = match[0]
    size = chosen.size or 0
    if size > settings.max_upload_bytes:
        raise NoRoom(f"a book can be at most {settings.max_upload_bytes} bytes")
    await check_room(session, acc.repo, size)
    item = IngestItem(
        repo_id=acc.repo.id,
        uploader_id=user.id,
        source=IngestSource.CATALOG,
        status=IngestStatus.UPLOADING,
        name=safe_name(entry.title, "book")[:255],
        staging_path="",
        total_size=size,
        expires_at=None,  # the job, not an uploader, sends the bytes
    )
    session.add(item)
    await session.flush()
    item.staging_path = item.id.hex
    job = await jobs.enqueue(
        session,
        ADD,
        user,
        {
            "item_id": str(item.id),
            "catalog": catalog.slug,
            "url": chosen.url,
            "media_type": chosen.media_type,
            "hints": hints(entry),
        },
        repo_id=acc.repo.id,
        message=f"Download {entry.title[:200]} from {catalog.name}",
    )
    item.job_id = job.id
    await session.flush()
    return item, job


async def schedule_refresh(
    session: AsyncSession, box: SecretBox, owner: uuid.UUID | None = None, *, due_hours: float
) -> Job | None:
    """Queue the Gutenberg catalog refresh unless it is waiting or running, Gutenberg is off, or
    (with `due_hours` > 0) the last refresh is more recent than that. The job belongs to
    `owner`, or the first administrator. The caller commits."""
    config = await load_config(session, box)
    if not config.on("gutenberg"):
        return None
    pending = await session.scalar(
        select(Job.id).where(
            Job.kind == REFRESH, Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING))
        )
    )
    if pending is not None:
        return None
    if due_hours > 0:
        status = await index_status(session)
        if status.refreshed_at is not None:
            age = (utcnow() - status.refreshed_at).total_seconds()
            if age < due_hours * 3600:
                return None
    if owner is None:
        owner = await session.scalar(
            select(User.id).where(User.is_admin, User.is_active).order_by(User.created_at)
        )
        if owner is None:
            return None
    return await jobs.enqueue(
        session, REFRESH, owner, message="Refresh the Project Gutenberg catalog", max_attempts=3
    )


__all__ = [
    "ADD",
    "REFRESH",
    "SLUGS",
    "CatalogConfig",
    "CatalogError",
    "CatalogOff",
    "Catalogs",
    "IndexStatus",
]
