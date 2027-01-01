"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import __version__, migrate
from .config import Settings
from .db import make_engine, make_sessionmaker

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


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with maker() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        url = settings.resolved_database_url()
        if url.startswith("sqlite"):
            settings.data_dir.mkdir(parents=True, exist_ok=True)
        engine = make_engine(url)
        if settings.auto_migrate:
            await migrate.upgrade(engine)
        app.state.engine = engine
        app.state.sessionmaker = make_sessionmaker(engine)
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(
        title="EchoBook API",
        version=__version__,
        openapi_url="/api/v1/openapi.json",
        docs_url="/api/v1/docs",
        lifespan=lifespan,
    )
    app.state.settings = settings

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

    return app
