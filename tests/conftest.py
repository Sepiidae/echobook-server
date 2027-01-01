"""Shared fixtures. Tests run on SQLite unless ECHOBOOK_TEST_DATABASE_URL names another database
(CI runs the suite on PostgreSQL and MariaDB too). That database is wiped before each test."""

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.db import make_engine
from echobook_server.dlna import DlnaServer

EXTERNAL_DB = os.environ.get("ECHOBOOK_TEST_DATABASE_URL", "")


async def _wipe(url: str) -> None:
    engine = make_engine(url)
    async with engine.begin() as connection:
        meta = MetaData()
        await connection.run_sync(meta.reflect)
        await connection.run_sync(meta.drop_all)
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_dlna_network(monkeypatch: pytest.MonkeyPatch) -> list[DlnaServer]:
    """Tests never bind DLNA ports or send multicast. Returns the servers that were "started"."""
    started: list[DlnaServer] = []

    async def start(self: DlnaServer) -> None:
        started.append(self)

    async def stop(self: DlnaServer) -> None:
        if self in started:
            started.remove(self)

    monkeypatch.setattr(DlnaServer, "start", start)
    monkeypatch.setattr(DlnaServer, "stop", stop)
    return started


@pytest.fixture
def database_url(tmp_path: Path) -> str:
    if EXTERNAL_DB:
        asyncio.run(_wipe(EXTERNAL_DB))
        return EXTERNAL_DB
    return f"sqlite+aiosqlite:///{(tmp_path / 'echobook.db').as_posix()}"


@pytest.fixture
def settings(tmp_path: Path, database_url: str) -> Settings:
    return Settings(data_dir=tmp_path, database_url=database_url, _env_file=None)  # type: ignore[call-arg]


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings)) as test_client:
        yield test_client
