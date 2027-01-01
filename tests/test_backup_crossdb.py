"""Moving data between SQLite, PostgreSQL and MariaDB: `echobook db migrate --to` and restoring a
backup made on one database into another. The PostgreSQL and MariaDB cases need
ECHOBOOK_TEST_POSTGRES_URL and ECHOBOOK_TEST_MARIADB_URL (servers on which the tests make and
drop their own databases); CI sets both."""

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from echobook_server import migrate
from echobook_server.backup.archive import BackupError, write_backup
from echobook_server.backup.dbcopy import copy_database
from echobook_server.backup.restore import restore
from echobook_server.backup.sections import Section
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.models import Organization, StorageLocation, User

from .backup_fixtures import (
    JSON_VALUE,
    LATER,
    MARIADB,
    POSTGRES,
    UNICODE,
    WHEN,
    contents,
    key,
    populate,
    scratch_database,
)

SERVERS = {"sqlite": "sqlite", "postgresql": POSTGRES, "mariadb": MARIADB}
PAIRS = [("sqlite", "postgresql"), ("postgresql", "mariadb"), ("mariadb", "sqlite")]


def _server(name: str) -> str:
    url = SERVERS[name]
    if not url:
        pytest.skip(f"set ECHOBOOK_TEST_{name.upper()}_URL to test {name}")
    return url


async def _same_values(url: str) -> None:
    """Spot checks by value, beyond the digests: what the application reads back."""
    engine = make_engine(url)
    try:
        async with make_sessionmaker(engine)() as session:
            org = await session.scalar(select(Organization))
            assert org is not None and org.name == UNICODE
            admin = await session.scalar(select(User).where(User.username == "admin"))
            assert admin is not None and admin.created_at == WHEN
            ana = await session.scalar(select(User).where(User.username == "ana"))
            assert ana is not None and ana.locked_until == LATER
            location = await session.scalar(select(StorageLocation))
            assert location is not None
            assert location.config == {"root": "/srv/books", **JSON_VALUE}
            assert location.quota_bytes == 10**15
    finally:
        await engine.dispose()


@pytest.mark.parametrize(("source", "target"), PAIRS, ids=[f"{a}-to-{b}" for a, b in PAIRS])
def test_db_migrate(source: str, target: str, tmp_path: Path) -> None:
    source_server, target_server = _server(source), _server(target)

    async def main() -> None:
        async with (
            scratch_database(source_server, str(tmp_path)) as source_url,
            scratch_database(target_server, str(tmp_path)) as target_url,
        ):
            src = make_engine(source_url)
            dst = make_engine(target_url)
            try:
                await migrate.upgrade(src)
                await populate(src, key(0))
                checks = await copy_database(src, dst, batch=3)
                assert await contents(dst) == await contents(src) == checks
                assert await migrate.current_revision(dst) == migrate.head_revision()
                with pytest.raises(BackupError, match="isn't empty"):
                    await copy_database(src, dst)
            finally:
                await src.dispose()
                await dst.dispose()
            await _same_values(target_url)

    asyncio.run(asyncio.wait_for(main(), 180))


@pytest.mark.parametrize(("source", "target"), PAIRS, ids=[f"{a}-to-{b}" for a, b in PAIRS])
def test_backup_from_one_database_restores_into_another(
    source: str, target: str, tmp_path: Path
) -> None:
    source_server, target_server = _server(source), _server(target)

    async def main() -> None:
        async with (
            scratch_database(source_server, str(tmp_path)) as source_url,
            scratch_database(target_server, str(tmp_path)) as target_url,
        ):
            src = make_engine(source_url)
            dst = make_engine(target_url)
            try:
                await migrate.upgrade(src)
                await populate(src, key(0))
                out = tmp_path / "b.zip"
                await write_backup(src, out, set(Section), key(0))
                await restore(dst, target_url, out, key(0), backup_dir=tmp_path)
                assert await contents(dst) == await contents(src)
            finally:
                await src.dispose()
                await dst.dispose()
            await _same_values(target_url)

    asyncio.run(asyncio.wait_for(main(), 180))
