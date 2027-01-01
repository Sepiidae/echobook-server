import asyncio
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from echobook_server import migrate
from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker, uuid7
from echobook_server.models import ServerSetting


def test_uuid7_layout_and_order() -> None:
    ids = [uuid7() for _ in range(200)]
    assert all(u.version == 7 and u.variant == uuid.RFC_4122 for u in ids)
    # The first 48 bits are the millisecond clock, so ids made later never sort earlier.
    stamps = [u.int >> 80 for u in ids]
    assert stamps == sorted(stamps)
    assert len(set(ids)) == len(ids)


def test_migrations_up_down_up(database_url: str) -> None:
    async def run() -> list[str | None]:
        engine = make_engine(database_url)
        seen = []
        await migrate.upgrade(engine)
        seen.append(await migrate.current_revision(engine))
        await migrate.downgrade(engine, "base")
        seen.append(await migrate.current_revision(engine))
        await migrate.upgrade(engine)
        seen.append(await migrate.current_revision(engine))
        await engine.dispose()
        return seen

    head = migrate.head_revision()
    assert asyncio.run(run()) == [head, None, head]


def test_datetimes_come_back_as_utc(database_url: str) -> None:
    eastern = timezone(timedelta(hours=-5))
    written = datetime(2027, 1, 1, 7, 30, 15, 123456, tzinfo=eastern)

    async def run() -> datetime:
        engine = make_engine(database_url)
        await migrate.upgrade(engine)
        maker = make_sessionmaker(engine)
        async with maker() as session:
            session.add(ServerSetting(key="t", value={"a": [1, "two"]}, updated_at=written))
            await session.commit()
        async with maker() as session:
            row = (await session.execute(select(ServerSetting))).scalar_one()
            assert row.value == {"a": [1, "two"]}
            result = row.updated_at
        await engine.dispose()
        return result

    read = asyncio.run(run())
    assert read == written and read.tzinfo == UTC


def test_naive_datetimes_are_refused(database_url: str) -> None:
    async def run() -> None:
        engine = make_engine(database_url)
        await migrate.upgrade(engine)
        try:
            async with make_sessionmaker(engine)() as session:
                session.add(ServerSetting(key="n", value={}, updated_at=datetime(2027, 1, 1)))
                await session.commit()
        finally:
            await engine.dispose()

    with pytest.raises(Exception, match="naive datetime"):
        asyncio.run(run())


def test_not_ready_when_schema_is_behind(settings: Settings) -> None:
    settings.auto_migrate = False
    with TestClient(create_app(settings)) as client:
        response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["status"] == "schema out of date"
