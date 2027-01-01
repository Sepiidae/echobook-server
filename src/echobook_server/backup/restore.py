"""Restoring a portable backup into any of the three databases.

1. The backup is checked first: its format, every table's checksum and row count, and that this
   server has the key its secrets are sealed with (or the old key is given, to re-seal them).
2. The target must be empty. With `force`, it is snapshotted and then wiped.
3. The schema is created at the backup's Alembic revision, every table is loaded in one
   transaction (parents before children; SQLite defers its foreign-key checks to the commit),
   and then the schema is upgraded to this server's head.

If loading fails, the transaction rolls back and the database is left with an empty schema.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import MetaData, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from .. import migrate
from ..security.crypto import SecretBox
from . import codec
from .archive import BATCH, BackupError, BackupReader, write_backup
from .keys import check_key
from .sections import Section
from .snapshot import snapshot_sqlite

type Say = Callable[[str], None]


class NotEmpty(BackupError):
    pass


@dataclass
class RestoreResult:
    rows: int
    tables: int
    from_revision: str
    to_revision: str | None
    resealed: int
    snapshot: Path | None


def _known_revision(revision: str) -> None:
    script = ScriptDirectory.from_config(migrate.alembic_config())
    try:
        found = script.get_revision(revision)
    except CommandError:
        found = None
    if found is None:
        raise BackupError(
            f"the backup is at schema revision {revision}, which this server doesn't know: "
            "it was made by a newer server. Upgrade this server first."
        )


async def _reflect(engine: AsyncEngine) -> MetaData:
    meta = MetaData()
    async with engine.connect() as conn:
        await conn.run_sync(meta.reflect)
    return meta


async def has_data(engine: AsyncEngine) -> bool:
    meta = await _reflect(engine)
    async with engine.connect() as conn:
        for table in meta.sorted_tables:
            if table.name == "alembic_version":
                continue
            if await conn.scalar(select(func.count()).select_from(table)):
                return True
    return False


async def wipe(engine: AsyncEngine) -> None:
    """Drop every table, the Alembic version included."""
    meta = await _reflect(engine)
    async with engine.begin() as conn:
        await conn.run_sync(meta.drop_all)


async def take_snapshot(
    engine: AsyncEngine, url: str, backup_dir: Path, box: SecretBox
) -> Path | None:
    """A copy of the database before --force wipes it: the file itself for SQLite, else a full
    portable backup (which needs the schema at head)."""
    if engine.dialect.name == "sqlite":
        return snapshot_sqlite(url, backup_dir, "pre-restore")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = backup_dir / f"pre-restore-{stamp}.zip"
    try:
        await write_backup(engine, out, set(Section), box)
    except BackupError as exc:
        raise BackupError(
            f"can't snapshot the database before wiping it ({exc}); "
            "back it up with your database's own tools, then wipe it yourself"
        ) from None
    return out


async def restore(
    engine: AsyncEngine,
    url: str,
    path: Path,
    box: SecretBox,
    *,
    backup_dir: Path,
    force: bool = False,
    old_box: SecretBox | None = None,
    batch: int = BATCH,
    say: Say = lambda _message: None,
) -> RestoreResult:
    with BackupReader(path) as reader:
        manifest = reader.manifest
        revision = str(manifest["alembic_revision"])
        _known_revision(revision)
        rekey = check_key(str(manifest["secret_key_fingerprint"]), box, old_box)
        say("checking checksums")
        reader.verify()

        snap = None
        if await has_data(engine):
            if not force:
                raise NotEmpty(
                    "the database isn't empty: restore into an empty database, or pass --force "
                    "to snapshot it and wipe it first"
                )
            snap = await take_snapshot(engine, url, backup_dir, box)
            say(f"snapshot of the old database: {snap}")
        # Empty of rows, but it may have a schema at another revision: start from nothing.
        await wipe(engine)
        say(f"creating the schema at revision {revision}")
        await migrate.upgrade(engine, revision)

        total = 0
        async with engine.begin() as conn:
            if engine.dialect.name == "sqlite":
                await conn.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
            for entry in reader.tables:
                table = codec.loading_table(entry["name"], entry["columns"])
                loaded = 0
                for rows in reader.batches(entry, batch):
                    if rekey is not None:
                        rows = [rekey.apply(entry["name"], row) for row in rows]
                    await conn.execute(table.insert(), rows)
                    loaded += len(rows)
                if loaded != entry["rows"]:  # verify() counted them; this can't differ
                    raise BackupError(f"{entry['name']}: loaded {loaded} of {entry['rows']} rows")
                say(f"{entry['name']}: {loaded} rows")
                total += loaded
        say("upgrading the schema to this server's version")
        await migrate.upgrade(engine)
        return RestoreResult(
            rows=total,
            tables=len(reader.tables),
            from_revision=revision,
            to_revision=await migrate.current_revision(engine),
            resealed=rekey.resealed if rekey else 0,
            snapshot=snap,
        )
