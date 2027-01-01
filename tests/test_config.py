from pathlib import Path

from echobook_server.config import Settings


def test_sqlite_is_default(tmp_path: Path) -> None:
    url = Settings(data_dir=tmp_path).resolved_database_url()
    assert url.startswith("sqlite+aiosqlite:///") and url.endswith("echobook.db")


def test_explicit_url_wins() -> None:
    url = "postgresql+asyncpg://u:p@db/echobook"
    assert Settings(database_url=url).resolved_database_url() == url
