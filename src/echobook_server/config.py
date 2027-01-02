"""Server settings: environment variables (ECHOBOOK_*) override the defaults."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ECHOBOOK_", env_file=".env", extra="ignore")

    data_dir: Path = Path("./data")
    # SQLite by default. PostgreSQL and MariaDB are supported through the same migrations;
    # move between them with `echobook db migrate --to <url>`.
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
    # DLNA has no authentication, so it runs on its own port and only on LAN interfaces: the IPv4
    # addresses listed here as JSON (ECHOBOOK_DLNA_INTERFACES='["192.168.1.10"]'), or else the
    # private address of the default route. Never expose this port to the internet.
    dlna_interfaces: list[str] = Field(default_factory=list)
    dlna_port: int = Field(default=8200, ge=1, le=65535)
    dlna_name: str = "EchoBook"  # what TVs and apps list the server as
    dlna_multicast_ttl: int = Field(default=2, ge=1, le=255)  # SSDP hops; 2 is UPnP 1.1's default
    dlna_uuid: str = ""  # the device UUID; derived from the host name and data dir when empty
    # ffmpeg and ffprobe make audiobooks (text to speech). They are external programs found on
    # PATH unless these name them; EchoBook doesn't bundle them.
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    # Scratch space for audiobook generation (chunk audio, chapter files), default
    # <data_dir>/tts. A job resumes from what is here, so keep it on a persistent disk.
    tts_work_dir: Path | None = None
    # Voice samples (POST /api/v1/tts/providers/{id}/sample) each user may ask for per hour;
    # repeats of a sample already made are served from a cache and don't count.
    tts_samples_per_hour: int = Field(default=20, ge=0)
    # How often each server process removes work directories no audiobook job will resume.
    tts_sweep_seconds: float = Field(default=3600, gt=0)
    # Job queue. Each server process runs a worker with this many slots (0: none; then run
    # `echobook worker` processes instead). Several replicas and workers can share one queue.
    workers: int = Field(default=2, ge=0)
    # A worker renews the lease on each job it runs every third of this. When a worker dies, its
    # jobs wait this long before another worker picks them up and resumes them.
    job_lease_seconds: float = Field(default=60, gt=0)
    job_poll_seconds: float = Field(default=2, gt=0)  # how often an idle worker looks for work
    job_events_poll_seconds: float = Field(default=1, gt=0)  # how often event streams look
    # Per-kind limits on jobs running at once across the whole server, overriding each kind's
    # default, as JSON: ECHOBOOK_JOB_LIMITS='{"tts": 1}'.
    job_limits: dict[str, int] = Field(default_factory=dict)
    # How often each server process checks whether the daily backup is due (the schedule itself
    # is set by admins: GET/PUT /api/v1/backups/schedule).
    backup_schedule_poll_seconds: float = Field(default=60, gt=0)
    # Uploads (ARCHITECTURE.md §2.4). Staged files wait here until they're organised into the
    # repo's storage; default <data_dir>/staging. With several replicas it must be shared.
    staging_dir: Path | None = None
    max_upload_bytes: int = Field(default=8 * 1024**3, gt=0)  # one book, all its files
    max_upload_files: int = Field(default=1000, gt=0)  # files in one book (a folder, a zip)
    upload_chunk_bytes: int = Field(default=32 * 1024**2, gt=0)  # the largest chunk accepted
    # An upload nobody has added to for this long is abandoned and its staged bytes removed.
    upload_expiry_hours: float = Field(default=24, gt=0)
    # A failed item may be retried (from the Queue) this long; then it is rejected and what it
    # left (staged files, a half-made book) is removed.
    failed_retention_hours: float = Field(default=168, gt=0)
    # How often each server queues the job that removes abandoned uploads and leftovers.
    ingest_cleanup_seconds: float = Field(default=3600, gt=0)
    # Formats accepted, recognised by their content (metadata.Format names). Empty: all of them.
    ingest_formats: list[str] = Field(default_factory=list)
    # Public-domain catalogs (admins turn each on or off: /api/v1/catalogs/settings). The least
    # time between two requests to one catalog host, to stay polite.
    catalog_request_interval_seconds: float = Field(default=0.25, ge=0)
    # How often Project Gutenberg's offline catalog is downloaded again (0: only when an admin
    # asks). It is kept in <data_dir>/catalogs; with several replicas, share the data directory.
    catalog_index_refresh_hours: float = Field(default=24, ge=0)
    # Imports (ARCHITECTURE.md §2.11). Folders on this server that administrators may import a
    # library folder from (a Calibre library), as JSON: ECHOBOOK_IMPORT_ROOTS='["/srv/calibre"]'.
    # Empty: no folder imports, only imports over the network.
    import_roots: list[Path] = Field(default_factory=list)
    # Whether imports may reach servers on private networks (10/8, 172.16/12, 192.168/16,
    # 100.64/10, IPv6 ULA). On by default: the servers people import from usually run beside
    # EchoBook. Loopback, link-local (cloud metadata) and the like are never reachable.
    import_allow_private: bool = True

    def resolved_staging_dir(self) -> Path:
        return self.staging_dir or self.data_dir / "staging"

    def resolved_tts_work_dir(self) -> Path:
        return self.tts_work_dir or self.data_dir / "tts"

    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite+aiosqlite:///{(self.data_dir / 'echobook.db').as_posix()}"


def dlna_shares_repo(settings: Settings, repo_dlna_enabled: bool) -> bool:
    """A repo is visible over DLNA only when both the server and the repo allow it."""
    return settings.dlna_enabled and repo_dlna_enabled
