"""A quick SQLite snapshot taken before a migration.

This is the stop-gap until the portable backups of milestone M4 (manifest + NDJSON per table).
PostgreSQL and MariaDB are left to their own backup tools until then.
"""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

KEEP = 5


def sqlite_path(database_url: str) -> Path | None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return Path(url.database)


def snapshot_sqlite(database_url: str, backup_dir: Path, reason: str) -> Path | None:
    """Copy a live SQLite database with SQLite's online backup API. Returns None if there is
    nothing to copy (not SQLite, or no database yet). Keeps the newest KEEP snapshots per reason."""
    source = sqlite_path(database_url)
    if source is None or not source.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = backup_dir / f"{reason}-{stamp}.sqlite3"
    with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
    for old in sorted(backup_dir.glob(f"{reason}-*.sqlite3"))[:-KEEP]:
        old.unlink()
    return target
