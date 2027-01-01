from pathlib import Path

from echobook_server.config import Settings, dlna_shares_repo


def test_sqlite_is_default(tmp_path: Path) -> None:
    url = Settings(data_dir=tmp_path).resolved_database_url()
    assert url.startswith("sqlite+aiosqlite:///") and url.endswith("echobook.db")


def test_explicit_url_wins() -> None:
    url = "postgresql+asyncpg://u:p@db/echobook"
    assert Settings(database_url=url).resolved_database_url() == url


def test_dlna_off_by_default() -> None:
    assert Settings(_env_file=None).dlna_enabled is False  # type: ignore[call-arg]
    assert not dlna_shares_repo(Settings(), repo_dlna_enabled=True)


def test_dlna_needs_server_and_repo() -> None:
    on = Settings(dlna_enabled=True)
    assert dlna_shares_repo(on, repo_dlna_enabled=True)
    assert not dlna_shares_repo(on, repo_dlna_enabled=False)


def test_sqlite_journal_mode(tmp_path: Path) -> None:
    import asyncio
    import sqlite3

    from echobook_server.db import make_engine

    async def open_once(mode: str) -> None:
        engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/j.db", mode)
        async with engine.connect() as connection:
            await connection.exec_driver_sql("SELECT 1")
        await engine.dispose()

    asyncio.run(open_once("delete"))
    with sqlite3.connect(tmp_path / "j.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    asyncio.run(open_once("wal"))
    with sqlite3.connect(tmp_path / "j.db") as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
