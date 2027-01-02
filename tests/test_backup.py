"""Portable backups and restore, on the database under test (see conftest.py: SQLite, or the
PostgreSQL or MariaDB named by ECHOBOOK_TEST_DATABASE_URL)."""

import asyncio
import json
import re
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Column, Integer, Table, func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from echobook_server import migrate
from echobook_server.backup import codec, keys
from echobook_server.backup.archive import (
    MANIFEST,
    BackupError,
    BackupReader,
    CorruptBackup,
    write_backup,
)
from echobook_server.backup.keys import WrongSecretKey
from echobook_server.backup.restore import NotEmpty, restore, wipe
from echobook_server.backup.sections import (
    DEFAULT_SECTIONS,
    TABLE_SECTIONS,
    Section,
    UnmappedTable,
    parse_sections,
    unmapped_tables,
    with_dependencies,
)
from echobook_server.db import Base, make_engine, make_sessionmaker
from echobook_server.models import Credential, ServerSetting, StorageLocation, TtsProvider
from echobook_server.services.auth import (
    SIGNING_KEY_SETTING,
    SIGNING_PURPOSE,
    TOTP_PURPOSE,
    load_issuer,
)
<<<<<<< HEAD
from echobook_server.services.catalogs import PATRON_PURPOSE
=======
from echobook_server.services.tts import API_KEY_PURPOSE
>>>>>>> 1e7b01a (Audiobook generation API: TTS providers, preferences, chapter review, estimate and job)
from echobook_server.storage.backends import SECRETS_PURPOSE

from .backup_fixtures import STORAGE_SECRET, TOTP_SEED, TTS_API_KEY, contents, key, populate

SRC = Path(__file__).parents[1] / "src" / "echobook_server"


def run(url: str, test: Callable[[AsyncEngine], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = make_engine(url)
        try:
            await asyncio.wait_for(test(engine), 120)
        finally:
            await engine.dispose()

    asyncio.run(main())


async def _filled(engine: AsyncEngine) -> None:
    await migrate.upgrade(engine)
    await populate(engine, key(0))


def _rewrite(path: Path, change: Callable[[str, bytes], bytes]) -> None:
    """Rewrite a backup's members through `change(name, data)`."""
    with zipfile.ZipFile(path) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, change(name, data))


def test_every_table_is_in_a_section() -> None:
    """The guard: a new table must be given a section (backup/sections.py)."""
    assert unmapped_tables() == []
    assert set(TABLE_SECTIONS) == set(Base.metadata.tables)


def test_every_column_has_a_portable_kind() -> None:
    for table in Base.metadata.sorted_tables:
        codec.columns_of(table)  # raises for a type backups don't know


def test_an_unmapped_table_fails_the_guard_and_the_backup(
    database_url: str, tmp_path: Path
) -> None:
    extra = Table("not_yet_mapped", Base.metadata, Column("id", Integer, primary_key=True))
    try:
        assert unmapped_tables() == ["not_yet_mapped"]

        async def test(engine: AsyncEngine) -> None:
            with pytest.raises((UnmappedTable, BackupError)):
                await write_backup(engine, tmp_path / "b.zip", DEFAULT_SECTIONS, key(0))

        run(database_url, test)
    finally:
        Base.metadata.remove(extra)
    assert unmapped_tables() == []


def test_every_sealed_purpose_is_known_to_the_rekey() -> None:
    """Each `.seal(..., PURPOSE)` in the code must be listed in backup/keys.py."""
    seal = re.compile(r"\.seal\(\s*[^,]+,\s*([A-Z_]+)\s*\)")
    used = set()
    for path in SRC.rglob("*.py"):
        used.update(seal.findall(path.read_text()))
    known = {"TOTP_PURPOSE": TOTP_PURPOSE, "SIGNING_PURPOSE": SIGNING_PURPOSE}
    known["SECRETS_PURPOSE"] = SECRETS_PURPOSE
<<<<<<< HEAD
    known["PATRON_PURPOSE"] = PATRON_PURPOSE
=======
    known["API_KEY_PURPOSE"] = API_KEY_PURPOSE
>>>>>>> 1e7b01a (Audiobook generation API: TTS providers, preferences, chapter review, estimate and job)
    assert used, "the pattern no longer finds seal() calls"
    assert used <= set(known), f"add these to SEALED_FIELDS in backup/keys.py: {used - set(known)}"
    assert set(known.values()) == keys.PURPOSES


def test_round_trip(database_url: str, tmp_path: Path) -> None:
    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        before = await contents(engine)
        assert all(check.rows for check in before), before  # every table has rows
        out = tmp_path / "full.zip"
        manifest = await write_backup(engine, out, set(Section), key(0), batch=2)
        assert manifest["alembic_revision"] == migrate.head_revision()
        assert [t["name"] for t in manifest["tables"]] == [
            t.name for t in Base.metadata.sorted_tables
        ]

        await wipe(engine)
        result = await restore(engine, database_url, out, key(0), backup_dir=tmp_path, batch=2)
        assert result.rows == sum(c.rows for c in before)
        assert await contents(engine) == before
        assert await migrate.current_revision(engine) == migrate.head_revision()

        with pytest.raises(NotEmpty):
            await restore(engine, database_url, out, key(0), backup_dir=tmp_path)
        forced = await restore(engine, database_url, out, key(0), backup_dir=tmp_path, force=True)
        assert forced.snapshot is not None and forced.snapshot.exists()
        assert await contents(engine) == before

    run(database_url, test)


def test_values_come_back_exactly(database_url: str, tmp_path: Path) -> None:
    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        out = tmp_path / "b.zip"
        await write_backup(engine, out, DEFAULT_SECTIONS, key(0))
        with zipfile.ZipFile(out) as zf:
            line = zf.read("tables/storage_location.jsonl").decode().splitlines()[0]
        row = json.loads(line)
        assert row["config"]["nested"]["list"] == [1, 2.5, None, True, "ü", {"deep": "📖"}]
        assert row["last_checked_at"] == "2027-01-01T03:04:05.123456+00:00"
        assert re.fullmatch(r"[0-9a-f-]{36}", row["id"])

        await wipe(engine)
        await restore(engine, database_url, out, key(0), backup_dir=tmp_path)
        async with make_sessionmaker(engine)() as session:
            location = await session.scalar(select(StorageLocation))
            assert location is not None
            assert location.config["nested"]["list"][5] == {"deep": "📖"}
            assert location.last_checked_at is not None
            assert location.last_checked_at.isoformat() == "2027-01-01T03:04:05.123456+00:00"

    run(database_url, test)


def test_selective_backup(database_url: str, tmp_path: Path) -> None:
    assert with_dependencies({Section.ORGS}) == {Section.ORGS, Section.USERS}
    assert with_dependencies({Section.SETTINGS}) == {Section.SETTINGS}
    assert Section.JOBS not in DEFAULT_SECTIONS
    with pytest.raises(ValueError):
        parse_sections(["everything"])

    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        out = tmp_path / "orgs.zip"
        manifest = await write_backup(engine, out, {Section.ORGS}, key(0))
        assert manifest["sections"] == ["orgs", "users"]
        names = {t["name"] for t in manifest["tables"]}
        assert names == {n for n, s in TABLE_SECTIONS.items() if s in ("orgs", "users")}

        default = await write_backup(engine, tmp_path / "default.zip", DEFAULT_SECTIONS, key(0))
        assert "job" not in {t["name"] for t in default["tables"]}

        await wipe(engine)
        await restore(engine, database_url, out, key(0), backup_dir=tmp_path)
        counts = {c.table: c.rows for c in await contents(engine)}
        assert counts["organization"] == 1 and counts["user_account"] == 2
        assert counts["repo"] == 0 and counts["server_setting"] == 0

    run(database_url, test)


def test_secrets_stay_sealed_and_a_wrong_key_is_refused(database_url: str, tmp_path: Path) -> None:
    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        out = tmp_path / "b.zip"
        await write_backup(engine, out, DEFAULT_SECTIONS, key(0))
        with zipfile.ZipFile(out) as zf:
            everything = b"".join(zf.read(name) for name in zf.namelist())
        assert TOTP_SEED not in everything and b"PLAINTEXT-CLOUD-SECRET" not in everything

        await wipe(engine)
        with pytest.raises(WrongSecretKey, match="different secret key"):
            await restore(engine, database_url, out, key(1), backup_dir=tmp_path)
        with pytest.raises(WrongSecretKey, match="isn't the one"):
            await restore(engine, database_url, out, key(1), backup_dir=tmp_path, old_box=key(2))
        assert await migrate.current_revision(engine) is None  # nothing was touched

        # The re-key path: the old key opens, the new key seals.
        result = await restore(
            engine, database_url, out, key(1), backup_dir=tmp_path, old_box=key(0)
        )
        assert result.resealed == 4
        async with make_sessionmaker(engine)() as session:
            totp = await session.scalar(select(Credential).where(Credential.kind == "totp"))
            assert totp is not None
            assert key(1).open(totp.secret, TOTP_PURPOSE) == TOTP_SEED
            location = await session.scalar(select(StorageLocation))
            assert location is not None and location.secrets_sealed is not None
            assert key(1).open(location.secrets_sealed, SECRETS_PURPOSE) == STORAGE_SECRET
            provider = await session.scalar(select(TtsProvider))
            assert provider is not None and provider.api_key_sealed is not None
            assert key(1).open(provider.api_key_sealed, API_KEY_PURPOSE) == TTS_API_KEY
            signing = await session.get(ServerSetting, SIGNING_KEY_SETTING)
            assert signing is not None
            await load_issuer(session, key(1))  # opens with the new key

    run(database_url, test)


def test_a_corrupted_backup_is_refused_before_anything_changes(
    database_url: str, tmp_path: Path
) -> None:
    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        out = tmp_path / "b.zip"
        await write_backup(engine, out, DEFAULT_SECTIONS, key(0))
        await wipe(engine)

        def tamper(name: str, data: bytes) -> bytes:
            return (
                data.replace(b'"admin"', b'"mallory"') if name.endswith("account.jsonl") else data
            )

        _rewrite(out, tamper)
        with pytest.raises(CorruptBackup, match="checksum"):
            await restore(engine, database_url, out, key(0), backup_dir=tmp_path)
        assert await migrate.current_revision(engine) is None

        (tmp_path / "junk.zip").write_bytes(b"not a zip")
        with pytest.raises(CorruptBackup):
            BackupReader(tmp_path / "junk.zip")

    run(database_url, test)


def test_an_older_backup_is_restored_then_upgraded(database_url: str, tmp_path: Path) -> None:
    first = "870d8e1abb32"  # the first revision: server_setting only

    async def test(engine: AsyncEngine) -> None:
        await _filled(engine)
        out = tmp_path / "b.zip"
        await write_backup(engine, out, {Section.SETTINGS}, key(0))

        def older(name: str, data: bytes) -> bytes:
            if name != MANIFEST:
                return data
            manifest: dict[str, Any] = json.loads(data)
            manifest["alembic_revision"] = first
            # That revision had no other settings tables, so its backups hold none.
            manifest["tables"] = [t for t in manifest["tables"] if t["name"] == "server_setting"]
            return json.dumps(manifest).encode()

        _rewrite(out, older)
        await wipe(engine)
        result = await restore(engine, database_url, out, key(0), backup_dir=tmp_path)
        assert result.from_revision == first
        assert result.to_revision == migrate.head_revision()
        async with engine.connect() as conn:
            count = await conn.scalar(select(func.count()).select_from(ServerSetting))
        assert count == 1

        def newer(name: str, data: bytes) -> bytes:
            if name != MANIFEST:
                return data
            manifest: dict[str, Any] = json.loads(data)
            manifest["alembic_revision"] = "ffffffffffff"
            return json.dumps(manifest).encode()

        _rewrite(out, newer)
        await wipe(engine)
        with pytest.raises(BackupError, match="newer server"):
            await restore(engine, database_url, out, key(0), backup_dir=tmp_path)

    run(database_url, test)
