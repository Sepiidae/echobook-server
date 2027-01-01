"""FastAPI application factory."""

from fastapi import FastAPI
from pydantic import BaseModel

from . import __version__
from .config import Settings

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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(
        title="EchoBook API",
        version=__version__,
        openapi_url="/api/v1/openapi.json",
        docs_url="/api/v1/docs",
    )
    app.state.settings = settings

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/meta", tags=["meta"])
    async def meta() -> Meta:
        return Meta(
            version=__version__,
            api=ApiRange(min=API_VERSION_MIN, max=API_VERSION_MAX),
            min_client=MinClient(web="0.1.0", desktop="0.1.0", mobile="0.1.0"),
        )

    return app
