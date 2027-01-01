"""Server settings: environment variables (ECHOBOOK_*) override the defaults."""

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ECHOBOOK_", env_file=".env", extra="ignore")

    data_dir: Path = Path("./data")
    # SQLite by default. PostgreSQL and MariaDB are supported through the same migrations;
    # move between them with `echobook backup` + `echobook restore --database <url>`.
    database_url: str = ""
    # SQLite journal mode. WAL is faster, but needs shared memory that network filesystems (NFS,
    # SMB) don't provide: use "delete" when the data directory is on one. The Helm chart does.
    sqlite_journal_mode: Literal["wal", "delete", "truncate"] = "wal"
    # Apply pending migrations when the server starts. Safe with one replica. With several (on
    # PostgreSQL or MariaDB) the Helm pre-upgrade job migrates first, so startup has nothing to do.
    auto_migrate: bool = True
    # Master key for secrets stored in the database (at least 32 characters). If unset, a key is
    # generated in <data_dir>/secret.key. Every replica must share it.
    secret_key: SecretStr | None = None
    host: str = "127.0.0.1"
    port: int = 8080
    # DLNA/UPnP sharing is off unless the admin turns it on for this server AND the repo owner
    # turns it on for each repo (repo.dlna_enabled, also false by default). Both are required.
    dlna_enabled: bool = False
    # ffmpeg and ffprobe make audiobooks (text to speech). They are external programs found on
    # PATH unless these name them; EchoBook doesn't bundle them.
    ffmpeg_path: str = ""
    ffprobe_path: str = ""

    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'echobook.db').as_posix()}"


def dlna_shares_repo(settings: Settings, repo_dlna_enabled: bool) -> bool:
    """A repo is visible over DLNA only when both the server and the repo allow it."""
    return settings.dlna_enabled and repo_dlna_enabled
