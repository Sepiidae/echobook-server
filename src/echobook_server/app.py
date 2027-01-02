"""FastAPI application factory."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from . import __version__, dlna, migrate
from .api import auth as auth_api
from .api import backups as backups_api
from .api import catalogs as catalogs_api
from .api import imports as imports_api
from .api import ingest as ingest_api
from .api import jobs as jobs_api
from .api import library as library_api
from .api import me as me_api
from .api import opds as opds_api
from .api import orgs as orgs_api
from .api import reading as reading_api
from .api import repos as repos_api
from .api import storage as storage_api
from .api import tts as tts_api
from .api import users as users_api
from .backup import service as backup_service
from .catalogs import CatalogHttp, MemoryCache
from .config import Settings
from .db import make_engine, make_sessionmaker
from .imports import sync as _import_jobs  # noqa: F401 - registers the import job kind
from .ingest import catalog as catalog_jobs  # registers the catalog job kinds
from .ingest import jobs as ingest_jobs  # registers the ingest job kinds
from .jobs import Registry, Worker, default_registry
from .security.crypto import SecretBox, load_master_key
from .services import catalogs as catalog_service
from .services.auth import load_issuer
from .services.dlna import LibraryProvider
from .tts import jobs as tts_jobs  # registers the audiobook job kind

API_VERSION_MIN = 1
API_VERSION_MAX = 1


class ApiRange(BaseModel):
    min: int
    max: int


class MinClient(BaseModel):
    web: str
    desktop: str
    mobile: str


class Meta(BaseModel):
    """What a client checks before it talks to this server."""

    version: str
    api: ApiRange
    min_client: MinClient


def create_app(
    settings: Settings | None = None,
    registry: Registry | None = None,
    catalog_http: CatalogHttp | None = None,
) -> FastAPI:
    """`catalog_http` replaces the client catalogs use (tests pass one that never goes out)."""
    settings = settings or Settings()
    registry = registry or default_registry

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        url = settings.resolved_database_url()
        if url.startswith("sqlite"):
            settings.data_dir.mkdir(parents=True, exist_ok=True)
        engine = make_engine(url, settings.sqlite_journal_mode)
        if settings.auto_migrate:
            await migrate.upgrade(engine)
        secret = settings.secret_key.get_secret_value() if settings.secret_key else None
        master_key = load_master_key(secret, settings.data_dir)
        box = SecretBox(master_key)
        maker = make_sessionmaker(engine)
        http = catalog_http or CatalogHttp(
            cache=MemoryCache(max_entries=512),
            min_interval=settings.catalog_request_interval_seconds,
        )
        app.state.catalogs = catalog_service.Catalogs(
            http, settings.data_dir, catalog_service.cover_key(master_key)
        )
        app.state.engine = engine
        app.state.sessionmaker = maker
        app.state.box = box
        app.state.issuer = None
        app.state.worker = None
        app.state.backup_scheduler = None
        cleanup = None
        refresh = None
        sweeper = None
        if await migrate.current_revision(engine) == migrate.head_revision():
            async with maker() as session:
                app.state.issuer = await load_issuer(session, box)
            if settings.workers:
                app.state.worker = Worker(
                    maker,
                    registry,
                    slots=settings.workers,
                    lease_seconds=settings.job_lease_seconds,
                    poll_seconds=settings.job_poll_seconds,
                    limits=settings.job_limits,
                    resources={
                        "settings": settings,
                        "box": box,
                        "catalogs": app.state.catalogs,
                    },
                )
                app.state.worker.start()
            app.state.backup_scheduler = backup_service.Scheduler(
                maker, settings.backup_schedule_poll_seconds
            )
            app.state.backup_scheduler.start()
            cleanup = asyncio.create_task(
                ingest_jobs.cleanup_loop(maker, settings.ingest_cleanup_seconds)
            )
            if settings.catalog_index_refresh_hours > 0:
                hours = settings.catalog_index_refresh_hours
                refresh = asyncio.create_task(
                    catalog_jobs.refresh_loop(maker, box, hours, min(3600.0, hours * 3600))
                )
            sweeper = asyncio.create_task(
                tts_jobs.sweep_loop(maker, settings, settings.tts_sweep_seconds)
            )
        # Setting-gated: off unless ECHOBOOK_DLNA_ENABLED; each repo opts in too.
        app.state.dlna_provider = LibraryProvider(settings, maker, box)
        app.state.dlna = await dlna.start_if_enabled(settings, master_key, app.state.dlna_provider)
        try:
            yield
        finally:
            for loop in (cleanup, refresh, sweeper):
                if loop is not None:
                    loop.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await loop
            if app.state.dlna is not None:
                await app.state.dlna.stop()
            if app.state.backup_scheduler is not None:
                await app.state.backup_scheduler.stop()
            if app.state.worker is not None:
                await app.state.worker.stop()
            if catalog_http is None:
                await http.aclose()
            await engine.dispose()

    app = FastAPI(
        title="EchoBook API",
        version=__version__,
        openapi_url="/api/v1/openapi.json",
        docs_url="/api/v1/docs",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.registry = registry
    app.state.event_streams = 0  # open job event streams, for tests and diagnostics

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request) -> JSONResponse:
        """Ready when the database answers and its schema is at this version's head."""
        engine = request.app.state.engine
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            current = await migrate.current_revision(engine)
        except Exception:
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        head = migrate.head_revision()
        if current != head:
            body = {"status": "schema out of date", "current": current, "head": head}
            return JSONResponse(body, status_code=503)
        return JSONResponse({"status": "ok", "schema": current})

    @app.get("/api/v1/meta", tags=["meta"])
    async def meta() -> Meta:
        return Meta(
            version=__version__,
            api=ApiRange(min=API_VERSION_MIN, max=API_VERSION_MAX),
            min_client=MinClient(web="0.1.0", desktop="0.1.0", mobile="0.1.0"),
        )

    for router in (
        auth_api.router,
        me_api.router,
        users_api.router,
        orgs_api.router,
        storage_api.router,
        repos_api.router,
        jobs_api.router,
        backups_api.router,
        ingest_api.router,
        catalogs_api.router,
        imports_api.router,
        library_api.router,
        reading_api.router,
        opds_api.api_router,
        opds_api.router,
        tts_api.router,
    ):
        app.include_router(router)
    return app
