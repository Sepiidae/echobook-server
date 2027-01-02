"""Data for the backup tests: every table filled, with the values most likely to change on the
way through another database (microseconds, time zones, nested JSON, unicode, sealed secrets)."""

import contextlib
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from echobook_server.backup.dbcopy import TableCheck, digests
from echobook_server.db import make_sessionmaker
from echobook_server.imports.connections import IMPORT_SECRETS_PURPOSE
from echobook_server.models import (
    Author,
    Book,
    BookAuthor,
    BookFile,
    Bookmark,
    Cover,
    Credential,
    Group,
    GroupMember,
    ImportConnection,
    ImportProgress,
    ImportRecord,
    IngestFile,
    IngestItem,
    Job,
    JobTask,
    Organization,
    OrgMember,
    ReadingProgress,
    RefreshToken,
    Repo,
    RepoShare,
    Series,
    StorageGrant,
    StorageLocation,
    SyncMap,
    TtsPreference,
    TtsProvider,
    User,
)
from echobook_server.security.crypto import SecretBox
from echobook_server.services.auth import TOTP_PURPOSE, load_issuer
from echobook_server.services.tts import API_KEY_PURPOSE
from echobook_server.storage.backends import SECRETS_PURPOSE

# Server URLs for the cross-database tests. The tests make their own databases on these servers
# and drop them afterwards; they never touch the database named in the URL.
POSTGRES = os.environ.get("ECHOBOOK_TEST_POSTGRES_URL", "")
MARIADB = os.environ.get("ECHOBOOK_TEST_MARIADB_URL", "")

WHEN = datetime(2027, 1, 1, 3, 4, 5, 123456, tzinfo=UTC)
LATER = datetime(2030, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
TOTP_SEED = b"JBSWY3DPEHPK3PXPTOTPSEEDPLAINTEXT"
STORAGE_SECRET = b'{"secret_access_key": "PLAINTEXT-CLOUD-SECRET"}'
TTS_API_KEY = b"PLAINTEXT-TTS-API-KEY"
IMPORT_SECRET = b'{"token": "PLAINTEXT-IMPORT-TOKEN"}'
UNICODE = "Ünïcødé 📚 家族の本 — «ñ» \u200b"
JSON_VALUE = {"nested": {"list": [1, 2.5, None, True, "ü", {"deep": "📖"}]}, "empty": {}}


def key(n: int = 0) -> SecretBox:
    return SecretBox(f"backup-test-key-{n}-".ljust(40, "k").encode())


async def populate(engine: AsyncEngine, box: SecretBox) -> None:
    """One or more rows in every table (the schema must be at head)."""
    maker = make_sessionmaker(engine)
    async with maker() as session:
        await load_issuer(session, box)  # the sealed jwt_signing_key in server_setting
        admin = User(
            username="admin",
            email="admin@example.com",
            display_name=UNICODE,
            is_admin=True,
            created_at=WHEN,
            updated_at=WHEN,
        )
        user = User(username="ana", display_name="Ana 🙂", locked_until=LATER)
        session.add_all([admin, user])
        await session.flush()
        session.add_all(
            [
                Credential(user_id=admin.id, kind="password", secret="$argon2id$v=19$fakehash"),
                Credential(
                    user_id=admin.id,
                    kind="totp",
                    secret=box.seal(TOTP_SEED, TOTP_PURPOSE),
                    data={"confirmed": True, "last_step": 123},
                ),
                RefreshToken(
                    user_id=user.id,
                    family_id=uuid.uuid4(),
                    token_hash=secrets.token_hex(32),
                    device_name="phone 📱",
                    created_at=WHEN,
                    expires_at=LATER,
                ),
            ]
        )
        org = Organization(slug="family", name=UNICODE, require_mfa=True)
        session.add(org)
        await session.flush()
        group = Group(org_id=org.id, name="Kids ✨")
        session.add_all([group, OrgMember(org_id=org.id, user_id=user.id, role="admin")])
        await session.flush()
        session.add(GroupMember(group_id=group.id, user_id=user.id))
        provider = TtsProvider(
            name="Speech ✨",
            base_url="http://tts.example.test/v1",
            model="tts-1",
            voices=["alloy", "ünï"],
            default_voice="alloy",
            api_key_sealed=box.seal(TTS_API_KEY, API_KEY_PURPOSE),
            price_per_million_chars="15.50",
        )
        session.add(provider)
        await session.flush()
        session.add(
            TtsPreference(user_id=user.id, provider_id=provider.id, voice="ünï", speed=1.25)
        )
        location = StorageLocation(
            name="Main",
            kind="fs",
            config={"root": "/srv/books", **JSON_VALUE},
            secrets_sealed=box.seal(STORAGE_SECRET, SECRETS_PURPOSE),
            quota_bytes=10**15,
            used_bytes=2**40,
            last_checked_at=WHEN,
        )
        session.add(location)
        await session.flush()
        grant = StorageGrant(location_id=location.id, group_id=group.id, granted_by=admin.id)
        session.add(grant)
        await session.flush()
        repo = Repo(
            name="Bücher",
            slug="books",
            description=UNICODE * 3,
            owner_org_id=org.id,
            location_id=location.id,
            grant_id=grant.id,
            path=f"orgs/{org.id}/books-1234abcd",
        )
        session.add(repo)
        await session.flush()
        session.add(RepoShare(repo_id=repo.id, user_id=admin.id, permission="write"))
        job = Job(
            kind="ingest",
            owner_user_id=admin.id,
            repo_id=repo.id,
            params=JSON_VALUE,
            result=None,
            eta_at=LATER,
            message=UNICODE,
            started_at=WHEN,
        )
        session.add(job)
        await session.flush()
        session.add(JobTask(job_id=job.id, key="t1", label="Step 1", result={"ok": "✓"}))
        author = Author(
            repo_id=repo.id, name="Ünï Author", sort_name="Author, Ünï", key="ünï author"
        )
        series = Series(repo_id=repo.id, name="Saga ✨", key="saga ✨")
        session.add_all([author, series])
        await session.flush()
        book = Book(
            repo_id=repo.id,
            folder="Author, Ünï/Saga ✨/01 - Bücher",
            status="ready",
            title=UNICODE,
            sort_title="bücher",
            identifiers={"isbn": "9780306406157"},
            subjects=["Fantasy", "家族"],
            series_id=series.id,
            series_index=1.5,
            added_by=admin.id,
        )
        session.add(book)
        await session.flush()
        sha = "ab" * 32
        audio = BookFile(
            book_id=book.id,
            path=f"{book.folder}/Bücher.m4b",
            name="Bücher.m4b",
            format="m4b",
            media_type="audio/mp4",
            size=2**33,
            sha256=sha,
            duration_ms=36_000_123,
            chapters=[{"title": "Eins 📖", "start": 0.0, "end": 12.5}],
        )
        session.add(audio)
        await session.flush()
        locator = {"type": "epub", "href": "OEBPS/ch1.xhtml", "progression": 0.25, "note": "ü"}
        session.add_all(
            [
                BookAuthor(book_id=book.id, author_id=author.id),
                ReadingProgress(
                    user_id=admin.id,
                    book_id=book.id,
                    file_id=audio.id,
                    locator=locator,
                    percent=0.125,
                    audio_file_id=audio.id,
                    audio_seconds=12.5,
                    audio_total_seconds=3600.25,
                    device_name="Pixel ✨",
                    updated_at=WHEN,
                ),
                Bookmark(
                    user_id=admin.id,
                    book_id=book.id,
                    kind="highlight",
                    locator=locator,
                    end_locator={**locator, "progression": 0.3},
                    text="家族",
                    note="A note 📖",
                    color="#ffcc00",
                    deleted_at=WHEN,
                ),
                SyncMap(
                    book_id=book.id,
                    source="generated",
                    text_file_id=audio.id,
                    anchor_count=1,
                    document={"version": 1, "anchors": [{"audio": {"ms": 0}}]},
                    sha256=sha,
                ),
                Cover(
                    book_id=book.id,
                    kind="original",
                    source="embedded",
                    path=f"{book.folder}/cover.jpg",
                    name="cover.jpg",
                    media_type="image/jpeg",
                    size=1234,
                    width=900,
                    height=1200,
                    sha256=sha,
                ),
            ]
        )
        item = IngestItem(
            repo_id=repo.id,
            uploader_id=admin.id,
            status="done",
            name=UNICODE,
            staging_path=uuid.uuid4().hex,
            total_size=2**33,
            detected=JSON_VALUE,
            proposed={"title": UNICODE},
            book_id=book.id,
            job_id=job.id,
            reviewed_at=WHEN,
        )
        session.add(item)
        await session.flush()
        session.add(
            IngestFile(item_id=item.id, position=0, path="CD1/Bücher.m4b", size=2**33, role="book")
        )
        connection = ImportConnection(
            name="ABS 🎧",
            kind="audiobookshelf",
            owner_user_id=admin.id,
            repo_id=repo.id,
            config={"url": "https://abs.example", **JSON_VALUE},
            secrets_sealed=box.seal(IMPORT_SECRET, IMPORT_SECRETS_PURPOSE),
            user_map={"abs-user": str(user.id)},
            sync_cursor=WHEN,
            last_job_id=job.id,
        )
        session.add(connection)
        await session.flush()
        record = ImportRecord(
            connection_id=connection.id,
            source_id="li-1",
            title=UNICODE,
            status="imported",
            book_id=book.id,
            item_id=item.id,
            assets=["audio:ino-1"],
            fingerprint="cd" * 32,
            metadata_hint={"title": UNICODE},
            source_updated_at=WHEN,
        )
        session.add(record)
        await session.flush()
        session.add(
            ImportProgress(
                record_id=record.id,
                user_id=user.id,
                fraction=0.5,
                seconds=1234.5,
                locator="epubcfi(/6/4!/4/2)",
                source_updated_at=LATER,
            )
        )
        await session.commit()


async def contents(engine: AsyncEngine) -> list[TableCheck]:
    return await digests(engine)


# -- scratch databases on the shared test servers ----------------------------------------------


async def _admin_execute(server_url: str, statement: str) -> None:
    url = make_url(server_url)
    if url.get_backend_name() == "postgresql":
        url = url.set(database="postgres")
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(statement))
    finally:
        await engine.dispose()


@contextlib.asynccontextmanager
async def scratch_database(server_url: str, tmp: str) -> AsyncIterator[str]:
    """A new, empty database: an SQLite file, or one made on a PostgreSQL or MariaDB server."""
    if server_url == "sqlite":
        yield f"sqlite+aiosqlite:///{tmp}/scratch-{secrets.token_hex(4)}.db"
        return
    name = f"echobook_backup_test_{secrets.token_hex(4)}"
    url = make_url(server_url)
    if url.get_backend_name() == "postgresql":
        await _admin_execute(server_url, f'CREATE DATABASE "{name}"')
        drop = f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
    else:
        create = f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        await _admin_execute(server_url, create)
        drop = f"DROP DATABASE IF EXISTS `{name}`"
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        await _admin_execute(server_url, drop)
