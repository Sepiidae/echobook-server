"""Moving the whole database to another one (SQLite, PostgreSQL or MariaDB, either way).

`echobook db migrate --to <url>`:

1. brings the target's schema to head (the target must hold no data);
2. copies every table in the metadata, in dependency order and streaming batches, in one
   transaction on the target, from one consistent snapshot of the source;
3. reads both databases back and compares every table's row count and content digest;
4. leaves the server where it is: switching over is a settings change the admin makes.

Stop the server (and workers) first: writes made during the copy aren't copied, and the check in
step 3 would then fail.
"""

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Table
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .. import migrate
from ..db import Base
from . import codec
from .archive import BATCH, BackupError, read_batches, schema_at_head, snapshot
from .restore import has_data, wipe
from .sections import unmapped_tables

type Say = Callable[[str], None]


@dataclass(frozen=True)
class TableCheck:
    table: str
    rows: int
    digest: str


def safe_url(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


async def digests(engine: AsyncEngine, batch: int = BATCH) -> list[TableCheck]:
    """Row count and order-independent content digest of every table, read consistently."""
    checks = []
    async with snapshot(engine) as conn:
        for table in Base.metadata.sorted_tables:
            checks.append(await _digest(conn, table, batch))
    return checks


async def _digest(conn: AsyncConnection, table: Table, batch: int) -> TableCheck:
    columns = codec.columns_of(table)
    digest = codec.ContentDigest()
    async for rows in read_batches(conn, table, batch):
        for row in rows:
            digest.add(codec.dump_line(codec.encode_row(columns, row)))
    return TableCheck(table.name, digest.rows, digest.hexdigest())


async def copy_database(
    source: AsyncEngine,
    target: AsyncEngine,
    *,
    batch: int = BATCH,
    say: Say = lambda _message: None,
) -> list[TableCheck]:
    if unmapped := unmapped_tables():  # the same guard as backups: every table is known
        raise BackupError(f"tables without a backup section: {', '.join(unmapped)}")
    await schema_at_head(source)
    if await has_data(target):
        raise BackupError("the target database isn't empty: migrate into an empty database")
    await wipe(target)  # an empty schema at another revision: start from nothing
    say("creating the schema on the target")
    await migrate.upgrade(target)

    async with snapshot(source) as reading, target.begin() as writing:
        if target.dialect.name == "sqlite":
            await writing.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
        for table in Base.metadata.sorted_tables:
            copied = 0
            async for rows in read_batches(reading, table, batch):
                await writing.execute(table.insert(), [dict(r._mapping) for r in rows])
                copied += len(rows)
            say(f"{table.name}: {copied} rows")

    say("verifying")
    before = await digests(source, batch)
    after = await digests(target, batch)
    for old, new in zip(before, after, strict=True):
        if old != new:
            raise BackupError(
                f"{old.table} differs after the copy ({old.rows} rows, {new.rows} on the "
                "target): was the server still writing? Stop it and migrate again"
            )
    return after
