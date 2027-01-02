"""Import connections as users drive them (ARCHITECTURE.md §2.11): save a connection to another
library server, test it, preview what it would bring, and start an import (the `import.sync`
job, in `echobook_server.imports.sync`).

A connection belongs to its creator and fills one repo that they manage. Only its creator sees
it. Its credentials are sealed and never returned. Administrators may also import from a
folder on the server (inside ECHOBOOK_IMPORT_ROOTS) and send progress to other users.
"""

import contextlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete as sql_delete
from sqlalchemy import func, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from ..catalogs.http import CatalogHttp
from ..config import Settings
from ..db import utcnow
from ..imports import connections
from ..imports.base import ImportSource
from ..imports.http import Secret, source_http
from ..imports.mapping import asset_key, book_assets, fingerprint, proposal
from ..imports.models import Book as SourceBook
from ..imports.models import Capability, ImportSourceError, MediaKind, SourceInfo
from ..imports.models import User as SourceUser
from ..models import (
    ACTIVE,
    FINISHED,
    Book,
    BookStatus,
    ImportConnection,
    ImportRecord,
    IngestItem,
    IngestStatus,
    Job,
    Permission,
    Repo,
    User,
)
from ..security.crypto import SecretBox
from . import jobs, repos
from .auth import Conflict, InvalidInput
from .orgs import NotFound

SYNC = "import.sync"
PREVIEW_LIMIT = 100


class SourceFailed(Exception):
    """The source couldn't be reached or refused. The message is safe to show."""


# -- connections -------------------------------------------------------------------------------


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > 128:
        raise InvalidInput("the name must be 1 to 128 characters")
    return name


def _kind(slug: str) -> connections.Kind:
    try:
        return connections.kind_of(slug)
    except connections.SettingsError as exc:
        raise InvalidInput(str(exc)) from None


def _clean_secrets(values: dict[str, str | None]) -> dict[str, str]:
    return {k: v for k, v in values.items() if v}


async def _signed_in(
    settings: Settings,
    kind: connections.Kind,
    config: dict[str, Any],
    secrets: dict[str, str],
    http: CatalogHttp | None = None,
) -> dict[str, str]:
    """For a kind that keeps only a token: sign in with a password just given, and keep the
    token in its place. The password is never stored."""
    if kind.sign_in is None or not secrets.get("password"):
        return secrets
    client = http or source_http(allow_private=settings.import_allow_private)
    try:
        exchanged = await kind.sign_in(
            client, config, {k: Secret(v) for k, v in secrets.items() if v}
        )
    except connections.SettingsError as exc:
        raise InvalidInput(str(exc)) from None
    except ImportSourceError as exc:
        raise InvalidInput(f"couldn't sign in to {kind.label}: {exc}") from None
    finally:
        if http is None:
            await client.aclose()
    kept = {k: v for k, v in secrets.items() if k not in ("password", "token")}
    return {**kept, **exchanged}


async def _managed_repo(session: AsyncSession, user: User, repo_id: uuid.UUID) -> None:
    await repos.access(session, user, repo_id, Permission.MANAGE)


async def create(
    session: AsyncSession,
    settings: Settings,
    box: SecretBox,
    user: User,
    name: str,
    kind_slug: str,
    repo_id: uuid.UUID,
    config: dict[str, Any],
    credentials: dict[str, str | None],
) -> ImportConnection:
    """Save a connection. The caller commits."""
    kind = _kind(kind_slug)
    await _managed_repo(session, user, repo_id)
    secrets = _clean_secrets(credentials)
    try:
        clean = connections.clean_config(kind, config, settings.import_roots, user.is_admin)
        connections.check_secrets(kind, secrets, clean)
    except connections.SettingsError as exc:
        raise InvalidInput(str(exc)) from None
    secrets = await _signed_in(settings, kind, clean, secrets)
    row = ImportConnection(
        name=_name(name),
        kind=kind.slug,
        owner_user_id=user.id,
        repo_id=repo_id,
        config=clean,
        secrets_sealed=connections.seal(box, secrets),
        user_map={},
    )
    session.add(row)
    await session.flush()
    return row


async def list_connections(session: AsyncSession, user: User) -> list[ImportConnection]:
    rows = await session.scalars(
        select(ImportConnection)
        .where(ImportConnection.owner_user_id == user.id)
        .order_by(ImportConnection.name, ImportConnection.id)
    )
    return list(rows.all())


async def get(
    session: AsyncSession, user: User, connection_id: uuid.UUID, lock: bool = False
) -> ImportConnection:
    """The user's own connection. With `lock`, its row is locked until the commit, so two
    requests that start or change it go one after the other."""
    if lock:
        # A write first: it takes the row's lock (the database's write lock on SQLite), so
        # what is read next is what the previous request committed.
        await session.execute(
            sql_update(ImportConnection)
            .where(ImportConnection.id == connection_id)
            .values(updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
    row = await session.get(
        ImportConnection, connection_id, populate_existing=True, with_for_update=lock
    )
    if row is None or row.owner_user_id != user.id:
        raise NotFound()
    return row


def credential_fields(box: SecretBox, row: ImportConnection) -> list[str]:
    """Which credentials are saved (their names only)."""
    return sorted(connections.unseal(box, row.secrets_sealed))


async def check_user_map(
    session: AsyncSession, user: User, repo_id: uuid.UUID, mapping: dict[str, str | None]
) -> dict[str, str]:
    """Source user id -> EchoBook user id. Administrators may map to anyone who can read the
    repo; others only to themselves."""
    out: dict[str, str] = {}
    if len(mapping) > 10_000:
        raise InvalidInput("too many users in the mapping")
    for source_id, target in mapping.items():
        if not source_id or len(source_id) > 255 or not target:
            continue
        try:
            target_id = uuid.UUID(str(target))
        except ValueError:
            raise InvalidInput(f"{target!r} isn't a user id") from None
        if target_id != user.id and not user.is_admin:
            raise InvalidInput("only administrators can import progress for other users")
        other = await session.get(User, target_id)
        if other is None or not other.is_active:
            raise InvalidInput(f"no active user {target_id}")
        repo = await session.get(Repo, repo_id)
        assert repo is not None
        perm = await repos.permission(session, other, repo)
        if perm is None:
            raise InvalidInput(f"{other.username} can't read the repo this connection fills")
        out[source_id] = str(target_id)
    return out


async def update(
    session: AsyncSession,
    settings: Settings,
    box: SecretBox,
    user: User,
    connection_id: uuid.UUID,
    *,
    name: str | None = None,
    repo_id: uuid.UUID | None = None,
    config: dict[str, Any] | None = None,
    credentials: dict[str, str | None] | None = None,
    user_map: dict[str, str | None] | None = None,
) -> ImportConnection:
    """Change a connection. Settings given replace the saved ones key by key; a credential set to
    null or "" is removed. The caller commits.

    Credentials only ever go to the server they were given for: when the URL (or folder)
    changes, every saved credential not given again in the same request is dropped, and the
    ones given must satisfy the kind on their own.

    Moving a connection to another repo needs MANAGE on both. It forgets what the connection
    imported before (records, their progress, the re-sync cursor and the user mapping), so a
    re-sync can only ever add to the new repo: it never touches the old repo's books."""
    signed_in_for: str | None = None
    if credentials and credentials.get("password"):
        # Sign in before taking the row's lock: a slow server mustn't hold it.
        before = await get(session, user, connection_id)
        kind = _kind(before.kind)
        if kind.sign_in is not None:
            merged = {**before.config, **(config or {})}
            try:
                target = connections.clean_config(
                    kind, merged, settings.import_roots, user.is_admin
                )
            except connections.SettingsError as exc:
                raise InvalidInput(str(exc)) from None
            exchanged = await _signed_in(
                settings, kind, target, {k: v for k, v in credentials.items() if v}
            )
            credentials = {**credentials, "password": None, **exchanged}
            signed_in_for = target.get("url")
    row = await get(session, user, connection_id, lock=True)
    await _running_guard(session, row)
    kind = _kind(row.kind)
    if name is not None:
        row.name = _name(name)
    moved = repo_id is not None and repo_id != row.repo_id
    if moved:
        assert repo_id is not None
        await _managed_repo(session, user, row.repo_id)
        await _managed_repo(session, user, repo_id)
    merged = dict(row.config)
    if config is not None:
        merged.update(config)
    try:
        clean = connections.clean_config(kind, merged, settings.import_roots, user.is_admin)
    except connections.SettingsError as exc:
        raise InvalidInput(str(exc)) from None
    relocated = clean.get("url") != row.config.get("url") or clean.get("path") != row.config.get(
        "path"
    )
    if signed_in_for is not None and clean.get("url") != signed_in_for:
        raise Conflict("the connection changed while signing in: try again")
    secrets = {} if relocated else connections.unseal(box, row.secrets_sealed)
    for key, value in (credentials or {}).items():
        if value:
            secrets[key] = value
        else:
            secrets.pop(key, None)
    try:
        connections.check_secrets(kind, secrets, clean)
    except connections.SettingsError as exc:
        if relocated:
            raise InvalidInput(
                f"give the credentials again when you change where the connection points: {exc}"
            ) from None
        raise InvalidInput(str(exc)) from None
    row.config = clean
    row.secrets_sealed = connections.seal(box, secrets)
    if moved:
        assert repo_id is not None
        await session.execute(sql_delete(ImportRecord).where(ImportRecord.connection_id == row.id))
        row.repo_id = repo_id
        row.sync_cursor = None
        row.user_map = {}
    if user_map is not None:
        row.user_map = await check_user_map(session, user, row.repo_id, user_map)
    row.updated_at = utcnow()
    await session.flush()
    return row


async def delete(session: AsyncSession, user: User, connection_id: uuid.UUID) -> None:
    """Forget a connection and its records. Books it imported stay. The caller commits."""
    row = await get(session, user, connection_id, lock=True)
    await _running_guard(session, row)
    await session.delete(row)
    await session.flush()


async def active_jobs(
    session: AsyncSession, connection_id: uuid.UUID, exclude: uuid.UUID | None = None
) -> list[Job]:
    """Import jobs for this connection that haven't finished: queued, running, paused, or an old
    one someone retried from the Queue."""
    rows = await session.scalars(
        select(Job)
        .where(Job.kind == SYNC, Job.status.not_in(FINISHED))
        .execution_options(populate_existing=True)
    )
    return [
        job
        for job in rows.all()
        if (job.params or {}).get("connection_id") == str(connection_id) and job.id != exclude
    ]


async def _running(session: AsyncSession, row: ImportConnection) -> Job | None:
    jobs_ = await active_jobs(session, row.id)
    return jobs_[0] if jobs_ else None


async def _running_guard(session: AsyncSession, row: ImportConnection) -> None:
    if await _running(session, row) is not None:
        raise Conflict("an import from this connection is running: wait for it or cancel it")


# -- talking to the source ---------------------------------------------------------------------


@contextlib.asynccontextmanager
async def opened(
    settings: Settings,
    box: SecretBox,
    row: ImportConnection,
    http: CatalogHttp | None = None,
    *,
    user: User,
) -> AsyncIterator[ImportSource]:
    """The connection's source, open for `user`; raises SourceFailed if it can't be made, or if
    it reads a server folder and `user` is no longer an administrator."""
    if _kind(row.kind).admin_only and not user.is_admin:
        raise SourceFailed("only administrators can import from a folder on the server")
    client = http or source_http(allow_private=settings.import_allow_private)
    try:
        try:
            source = connections.open_source(
                client,
                row.kind,
                row.config,
                connections.unseal(box, row.secrets_sealed),
                settings.import_roots,
            )
        except connections.SettingsError as exc:
            raise SourceFailed(str(exc)) from None
        async with source:
            yield source
    finally:
        if http is None:
            await client.aclose()


async def test(
    session: AsyncSession, settings: Settings, box: SecretBox, user: User, connection_id: uuid.UUID
) -> tuple[ImportConnection, SourceInfo | None, str]:
    """Connect and sign in. Records the outcome on the connection. The caller commits."""
    row = await get(session, user, connection_id)
    await _managed_repo(session, user, row.repo_id)
    info: SourceInfo | None = None
    error = ""
    try:
        async with opened(settings, box, row, user=user) as source:
            info = await source.check()
    except SourceFailed as exc:
        error = str(exc)
    except ImportSourceError as exc:
        error = str(exc) or type(exc).__name__
    row.last_checked_at = utcnow()
    row.last_error = error[:2000]
    await session.flush()
    return row, info, error


# -- what a source book is to us ---------------------------------------------------------------


@dataclass
class Classified:
    """What importing one source book would do.

    status: new | changed (new files for a book imported before) | unchanged | pending (an
    ingest item is still on its way) | duplicate (the repo already has it) | rejected (a
    reviewer turned it down) | removed (imported, then deleted here) | no_files."""

    status: str
    record: ImportRecord | None = None
    book_id: uuid.UUID | None = None
    assets: list[Any] = field(default_factory=list)
    stale_item: IngestItem | None = None
    """An item a run that stopped left half downloaded: reused."""


async def refresh_record(session: AsyncSession, record: ImportRecord) -> IngestItem | None:
    """Bring a record up to date with its ingest item's outcome."""
    if record.item_id is None:
        return None
    item = await session.get(IngestItem, record.item_id, populate_existing=True)
    if item is None:
        return None
    if item.status == IngestStatus.DONE and item.book_id is not None:
        if record.status != "imported" or record.book_id != item.book_id:
            record.status, record.book_id, record.error = "imported", item.book_id, ""
    elif item.status == IngestStatus.REJECTED and record.status == "queued":
        record.status = "rejected"
    elif item.status == IngestStatus.FAILED and not item.retryable and record.status == "queued":
        record.status, record.error = "failed", item.error[:2000]
    return item


async def classify(session: AsyncSession, row: ImportConnection, book: SourceBook) -> Classified:
    assets = book_assets(book)
    if not assets:
        return Classified("no_files")
    record = await session.scalar(
        select(ImportRecord).where(
            ImportRecord.connection_id == row.id, ImportRecord.source_id == book.source_id
        )
    )
    if record is None:
        return await _new_or_duplicate(session, row, book, assets)
    item = await refresh_record(session, record)
    if item is not None and item.status in ACTIVE and item.repo_id == row.repo_id:
        if item.status == IngestStatus.UPLOADING:
            status = "changed" if record.book_id else "new"
            return Classified(status, record, record.book_id, assets, stale_item=item)
        return Classified("pending", record, record.book_id)
    if record.status == "rejected":
        if fingerprint(assets) == record.fingerprint:
            return Classified("rejected", record)
        return Classified("new", record, None, assets)
    if record.book_id is not None:
        book_row = await session.get(Book, record.book_id)
        # Only a book of the connection's own repo: files never go to another repo's book.
        if (
            book_row is not None
            and book_row.status != BookStatus.DELETING
            and book_row.repo_id == row.repo_id
        ):
            if record.status == "duplicate":
                return Classified("duplicate", record, record.book_id)
            known = set(record.assets or [])
            fresh = [a for a in assets if asset_key(a) not in known]
            if not fresh or fingerprint(assets) == record.fingerprint:
                return Classified("unchanged", record, record.book_id)
            return Classified("changed", record, record.book_id, fresh)
    if record.status in ("imported", "duplicate"):
        return Classified("removed", record)
    return await _new_or_duplicate(session, row, book, assets, record)


async def _new_or_duplicate(
    session: AsyncSession,
    row: ImportConnection,
    book: SourceBook,
    assets: list[Any],
    record: ImportRecord | None = None,
) -> Classified:
    from ..ingest.jobs import _duplicates  # the same checks identify makes

    hashes = [a.sha256 for a in assets if a.sha256]
    found = await _duplicates(session, row.repo_id, hashes, proposal(book))
    if found:
        return Classified("duplicate", record, uuid.UUID(found[0]["book_id"]))
    return Classified("new", record, None, assets)


# -- preview -----------------------------------------------------------------------------------


@dataclass
class UserMatch:
    user: SourceUser
    mapped_to: uuid.UUID | None
    suggested: uuid.UUID | None


@dataclass
class Preview:
    info: SourceInfo
    libraries: list[tuple[Any, bool]]
    users: list[UserMatch]
    books: list[tuple[SourceBook, Classified]]
    more: bool
    counts: dict[str, int]


async def suggest(
    session: AsyncSession, user: User, info: SourceInfo, users: list[SourceUser]
) -> dict[str, uuid.UUID]:
    """Source users matched to EchoBook users by username or email. For anyone but an
    administrator, only the credentials' own user, matched to themselves."""
    out: dict[str, uuid.UUID] = {}
    if not user.is_admin:
        for source_user in users:
            if info.user and source_user.username.casefold() == info.user.casefold():
                out[source_user.source_id] = user.id
        return out
    for source_user in users:
        match = await session.scalar(
            select(User).where(
                User.is_active,
                func.lower(User.username) == source_user.username.casefold(),
            )
        )
        if match is None and source_user.email:
            match = await session.scalar(
                select(User).where(
                    User.is_active, func.lower(User.email) == source_user.email.lower()
                )
            )
        if match is not None:
            out[source_user.source_id] = match.id
    return out


async def preview(
    session: AsyncSession,
    settings: Settings,
    box: SecretBox,
    user: User,
    connection_id: uuid.UUID,
    limit: int = 25,
) -> Preview:
    """Connect and show what an import would do for the first `limit` books, without changing
    anything here."""
    row = await get(session, user, connection_id)
    await _managed_repo(session, user, row.repo_id)
    wanted = set(row.config.get("library_ids") or [])
    try:
        async with opened(settings, box, row, user=user) as source:
            info = await source.check()
            libraries = [lib async for lib in source.libraries()]
            users = (
                [u async for u in source.users()] if Capability.USERS in info.capabilities else []
            )
            books: list[tuple[SourceBook, Classified]] = []
            more = False
            chosen = [
                lib
                for lib in libraries
                if lib.kind != MediaKind.PODCAST and (not wanted or lib.source_id in wanted)
            ]
            for lib in chosen:
                async for book in source.books(lib.source_id):
                    if len(books) >= limit:
                        more = True
                        break
                    books.append((book, await classify(session, row, book)))
                if more:
                    break
    except SourceFailed:
        raise
    except ImportSourceError as exc:
        raise SourceFailed(str(exc) or type(exc).__name__) from None
    finally:
        await session.rollback()  # classify may have refreshed records: a preview changes nothing
        await session.refresh(user)
    suggested = await suggest(session, user, info, users)
    row = await get(session, user, connection_id)
    matches = [
        UserMatch(
            u,
            uuid.UUID(row.user_map[u.source_id]) if u.source_id in row.user_map else None,
            suggested.get(u.source_id),
        )
        for u in users
    ]
    counts: dict[str, int] = {}
    for _, verdict in books:
        counts[verdict.status] = counts.get(verdict.status, 0) + 1
    return Preview(
        info,
        [(lib, not wanted or lib.source_id in wanted) for lib in libraries],
        matches,
        books,
        more,
        counts,
    )


# -- running -----------------------------------------------------------------------------------


async def start(
    session: AsyncSession, user: User, connection_id: uuid.UUID, full: bool = False
) -> tuple[ImportConnection, Job]:
    """Queue an import. `full` looks at every book again rather than only those changed since
    the last import. Only one runs per connection: the row is locked while this checks. The
    caller commits."""
    row = await get(session, user, connection_id, lock=True)
    await _managed_repo(session, user, row.repo_id)
    await _running_guard(session, row)
    job = await jobs.enqueue(
        session,
        SYNC,
        user,
        {"connection_id": str(row.id), "full": full},
        repo_id=row.repo_id,
        message=f"Import from {row.name}",
    )
    row.last_job_id = job.id
    await session.flush()
    return row, job


async def records(
    session: AsyncSession,
    user: User,
    connection_id: uuid.UUID,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[ImportRecord], int]:
    row = await get(session, user, connection_id)
    stmt = select(ImportRecord).where(ImportRecord.connection_id == row.id)
    if status is not None:
        stmt = stmt.where(ImportRecord.status == status)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = list(
        (
            await session.scalars(
                stmt.order_by(ImportRecord.created_at, ImportRecord.id).limit(limit).offset(offset)
            )
        ).all()
    )
    for record in rows:
        await refresh_record(session, record)  # the caller commits what the items decided
    return rows, int(total or 0)
