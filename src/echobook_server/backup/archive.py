"""The portable backup format, and reading tables consistently in batches.

A backup is a zip file, `echobook-backup-<UTC time>-<random>.zip`:

    manifest.json        format, versions, Alembic revision, sections, tables, checksums
    tables/<table>.jsonl one JSON object per row, in Base.metadata.sorted_tables order

The manifest (format_version 1):

    {"format": "echobook-backup", "format_version": 1,
     "server_version": "0.3.0", "alembic_revision": "870d8e1abb32",
     "created_at": "2027-01-01T03:00:00+00:00", "source_database": "sqlite",
     "sections": ["library", "orgs", ...], "secret_key_fingerprint": "<32 hex>",
     "tables": [{"name": "user_account", "section": "users", "file": "tables/user_account.jsonl",
                 "rows": 12, "sha256": "<hex of the file>",
                 "columns": [{"name": "id", "kind": "uuid"}, ...]}, ...]}

Values are encoded as described in codec.py. Rows are read and written in batches, so a table of
any size never sits in memory. A backup holds password hashes and sealed secrets: keep it as
safe as the database itself.
"""

import asyncio
import hashlib
import io
import json
import secrets
import zipfile
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .. import __version__, migrate
from ..security.crypto import SecretBox
from . import codec
from .sections import Section, section_of, tables_for, with_dependencies

FORMAT = "echobook-backup"
FORMAT_VERSION = 1
MANIFEST = "manifest.json"
BATCH = 1000
NAME_PATTERN = r"echobook-backup-\d{8}T\d{6}Z-[0-9a-f]{6}(-scheduled)?\.zip"

type Progress = Callable[[str, int], None]


class BackupError(RuntimeError):
    """The backup can't be made or used. The message is safe to show."""


class CorruptBackup(BackupError):
    pass


def backup_name(now: datetime | None = None, *, scheduled: bool = False) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    suffix = "-scheduled" if scheduled else ""
    return f"echobook-backup-{stamp}-{secrets.token_hex(3)}{suffix}.zip"


def created_at_of(name: str) -> datetime | None:
    try:
        return datetime.strptime(name[16:32], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


@asynccontextmanager
async def snapshot(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A read-only connection that sees one consistent state of the whole database, so a backup
    taken while the server runs never holds a child row without its parent."""
    async with engine.connect() as conn:
        dialect = engine.dialect.name
        if dialect == "sqlite":
            # pysqlite doesn't begin a transaction for reads; without one each SELECT would see
            # a different moment.
            await conn.exec_driver_sql("BEGIN")
        else:
            await conn.execution_options(isolation_level="REPEATABLE READ")
            await conn.begin()
            if dialect == "postgresql":
                await conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        try:
            yield conn
        finally:
            await conn.rollback()


async def read_batches(
    conn: AsyncConnection, table: Table, batch: int = BATCH
) -> AsyncIterator[list[Any]]:
    """Rows of a table, in primary-key order, a batch at a time (a server-side cursor)."""
    query = select(table).order_by(*table.primary_key.columns)
    result = await conn.stream(query.execution_options(yield_per=batch))
    async for partition in result.partitions(batch):
        yield list(partition)


async def schema_at_head(engine: AsyncEngine) -> str:
    revision = await migrate.current_revision(engine)
    head = migrate.head_revision()
    if revision != head:
        raise BackupError(
            f"the database schema is at {revision or 'nothing'}, not {head}: "
            "run `echobook migrate` first"
        )
    assert head is not None
    return head


class _HashingWriter:
    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.sha = hashlib.sha256()
        self.rows = 0

    def write_lines(self, lines: list[bytes]) -> None:
        data = b"".join(lines)
        self.sha.update(data)
        self.raw.write(data)
        self.rows += len(lines)


async def write_backup(
    engine: AsyncEngine,
    out: Path,
    sections: Iterable[Section],
    box: SecretBox,
    *,
    batch: int = BATCH,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Write a backup of the chosen sections (plus the sections they depend on) to `out`.
    Returns the manifest. The file appears only once it is complete."""
    revision = await schema_at_head(engine)
    chosen = with_dependencies(sections)
    tables = tables_for(chosen)
    manifest: dict[str, Any] = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "server_version": __version__,
        "alembic_revision": revision,
        "created_at": datetime.now(UTC).isoformat(),
        "source_database": engine.dialect.name,
        "sections": sorted(s.value for s in chosen),
        "secret_key_fingerprint": box.fingerprint,
        "tables": [],
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".partial")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            async with snapshot(engine) as conn:
                for done, table in enumerate(tables):
                    if progress:
                        progress(table.name, round(100 * done / max(1, len(tables))))
                    columns = codec.columns_of(table)
                    name = f"tables/{table.name}.jsonl"
                    with zf.open(name, "w", force_zip64=True) as raw:
                        writer = _HashingWriter(raw)
                        async for rows in read_batches(conn, table, batch):
                            lines = [codec.dump_line(codec.encode_row(columns, r)) for r in rows]
                            await asyncio.to_thread(writer.write_lines, lines)
                    manifest["tables"].append(
                        {
                            "name": table.name,
                            "section": section_of(table).value,
                            "file": name,
                            "rows": writer.rows,
                            "sha256": writer.sha.hexdigest(),
                            "columns": columns,
                        }
                    )
            zf.writestr(MANIFEST, json.dumps(manifest, indent=2, ensure_ascii=False))
        partial.replace(out)
    finally:
        partial.unlink(missing_ok=True)
    return manifest


class BackupReader:
    """Opens a backup and checks its manifest. `verify()` checks every table's checksum and row
    count; call it before loading anything."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise CorruptBackup(f"{path.name} isn't a readable backup: {exc}") from None
        try:
            self.manifest: dict[str, Any] = json.loads(self.zip.read(MANIFEST))
        except (KeyError, ValueError, zipfile.BadZipFile) as exc:
            raise CorruptBackup(f"{path.name} has no readable manifest: {exc}") from None
        if self.manifest.get("format") != FORMAT:
            raise CorruptBackup(f"{path.name} isn't an EchoBook backup")
        version = self.manifest.get("format_version")
        if version != FORMAT_VERSION:
            raise BackupError(
                f"backup format {version} isn't supported by this server "
                f"(it reads format {FORMAT_VERSION}): use a newer server"
            )

    def close(self) -> None:
        self.zip.close()

    def __enter__(self) -> "BackupReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def tables(self) -> list[dict[str, Any]]:
        return list(self.manifest["tables"])

    def verify(self) -> None:
        for entry in self.tables:
            sha = hashlib.sha256()
            rows = 0
            try:
                with self.zip.open(entry["file"]) as raw:
                    for line in raw:
                        sha.update(line)
                        rows += 1
            except (KeyError, zipfile.BadZipFile, OSError) as exc:
                raise CorruptBackup(f"{entry['file']} can't be read: {exc}") from None
            if sha.hexdigest() != entry["sha256"]:
                raise CorruptBackup(f"{entry['file']} doesn't match its checksum")
            if rows != entry["rows"]:
                raise CorruptBackup(
                    f"{entry['file']} has {rows} rows, the manifest says {entry['rows']}"
                )

    def batches(self, entry: dict[str, Any], batch: int = BATCH) -> Iterator[list[dict[str, Any]]]:
        """Decoded rows of one table, a batch at a time."""
        columns = entry["columns"]
        rows: list[dict[str, Any]] = []
        with self.zip.open(entry["file"]) as raw:
            for line in io.TextIOWrapper(raw, encoding="utf-8"):
                rows.append(codec.decode_row(columns, json.loads(line)))
                if len(rows) >= batch:
                    yield rows
                    rows = []
        if rows:
            yield rows
