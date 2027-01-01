"""Server settings: environment variables (ECHOBOOK_*) override the defaults."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ECHOBOOK_", env_file=".env", extra="ignore")

    data_dir: Path = Path("./data")
    # SQLite by default. PostgreSQL and MariaDB are supported through the same migrations;
    # move between them with `echobook backup` + `echobook restore --database <url>`.
    database_url: str = ""
    host: str = "127.0.0.1"
    port: int = 8080

    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'echobook.db').as_posix()}"
