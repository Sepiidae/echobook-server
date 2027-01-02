"""/api/v1/imports: bring books (and reading progress) in from another library server.

1. `GET /api/v1/imports/kinds` lists what can be imported from and what each needs.
2. `POST /api/v1/imports` saves a connection: a kind, the repo to fill (one you manage), the
   server's URL (or, for administrators, a Calibre library folder inside ECHOBOOK_IMPORT_ROOTS)
   and credentials. Credentials are sealed on the server and never returned: answers list only
   which ones are saved. Kinds that sign in when saved (`signs_in`, Jellyfin) exchange a
   password for an access token at once and keep only the token.
3. `POST .../test` signs in; `POST .../preview` shows the source's libraries and users, and what
   importing its first books would do (new, already here, changed...), changing nothing.
4. `PATCH` to pick libraries (`config.library_ids`) and map the source's users to EchoBook users
   for their progress (`user_map`; administrators may map anyone who can read the repo, others
   only themselves).
5. `POST .../sync` queues the import job (follow `job.id` on /api/v1/jobs). Books go through
   ingest like uploads (identify, review unless approved automatically, organise). Run it again
   to re-sync: only books changed since the last clean run are looked at, unless `full`.
   `GET .../records` says what became of each of the source's books.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from ..config import Settings
from ..imports.connections import KINDS
from ..models import ImportConnection, ImportRecord
from ..services import imports
from .deps import Box, CurrentUser, Session
from .errors import service_errors
from .jobs import job_out
from .schemas import JobOut

router = APIRouter(prefix="/api/v1/imports", tags=["imports"])

KindName = Literal[
    "audiobookshelf",
    "calibre-server",
    "calibre-library",
    "jellyfin",
    "kavita",
    "komga",
    "booklore",
    "storyteller",
]
RecordStatus = Literal["queued", "imported", "duplicate", "rejected", "failed"]
Verdict = Literal[
    "new", "changed", "unchanged", "pending", "duplicate", "rejected", "removed", "no_files"
]


# -- schemas -----------------------------------------------------------------------------------


class ImportKindOut(BaseModel):
    """One kind of server (or folder) books can be imported from, and what its form needs."""

    kind: KindName = Field(description="The `kind` to send when saving a connection.")
    label: str = Field(description="The name to show, such as `Jellyfin`.")
    url: bool = Field(
        description="Reached at a URL (`config.url`). False: a folder on this server "
        "(`config.path`), for administrators only."
    )
    username: bool = Field(description="Takes a username (`config.username`).")
    credentials: list[Literal["token", "api_key", "password"]] = Field(
        description="The credential fields it takes, all write-only."
    )
    required: list[list[str]] = Field(
        description="Each inner list: at least one of these credentials must be given."
    )
    admin_only: bool = Field(description="Only administrators can save this kind.")
    signs_in: bool = Field(
        default=False,
        description="A password is used once, when the connection is saved, to sign in and "
        "get an access token; only the token is kept, and saving fails with 422 if the "
        "server refuses the sign-in. Give the password again (or a new token) to sign in "
        "again. Jellyfin works this way.",
    )


class ImportConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str | None = Field(default=None, max_length=2048)
    path: str | None = Field(default=None, max_length=4096)  # calibre-library only
    username: str | None = Field(default=None, max_length=255)
    library_ids: list[str] | None = Field(default=None, max_length=100)  # None: all libraries
    # null (default): the repo's approval rule decides. false: review every imported book.
    # true behaves as null: a connection never approves what the repo's rule wouldn't.
    auto_approve: bool | None = None
    import_progress: bool | None = None  # bring reading progress along (default true)


class ImportCredentials(BaseModel):
    """Write-only. In a PATCH, a field set to null or "" removes that credential."""

    model_config = ConfigDict(extra="forbid")

    token: str | None = Field(default=None, max_length=8192)
    api_key: str | None = Field(default=None, max_length=8192)
    password: str | None = Field(default=None, max_length=8192)


class NewImport(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    kind: KindName
    repo_id: uuid.UUID
    config: ImportConfig
    credentials: ImportCredentials = Field(default_factory=ImportCredentials)


class ImportPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    repo_id: uuid.UUID | None = None
    config: ImportConfig | None = None
    credentials: ImportCredentials | None = None
    # Source user id -> EchoBook user id (null unmaps). Replaces the whole mapping.
    user_map: dict[str, uuid.UUID | None] | None = None


class ImportConfigOut(BaseModel):
    url: str | None = None
    path: str | None = None
    username: str | None = None
    library_ids: list[str] | None = None
    auto_approve: bool | None
    import_progress: bool


class ImportOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    repo_id: uuid.UUID
    config: ImportConfigOut
    credentials: list[str]  # names of the saved credentials, never their values
    user_map: dict[str, uuid.UUID]
    cursor: datetime | None  # a re-sync looks at books the source changed after this
    last_synced_at: datetime | None
    last_checked_at: datetime | None
    last_error: str
    last_job_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class SourceServerOut(BaseModel):
    name: str
    version: str | None
    user: str | None  # who the credentials belong to on the source
    is_admin: bool
    capabilities: list[str]


class ImportTestOut(BaseModel):
    ok: bool
    error: str
    server: SourceServerOut | None


class SourceLibraryOut(BaseModel):
    id: str
    name: str
    kind: str
    selected: bool  # imported with the current settings


class SourceUserOut(BaseModel):
    id: str
    username: str
    email: str | None
    display_name: str | None
    is_admin: bool
    disabled: bool
    mapped_to: uuid.UUID | None  # from the connection's user_map
    suggested: uuid.UUID | None  # an EchoBook user with the same username or email


class PreviewBookOut(BaseModel):
    source_id: str
    title: str
    authors: list[str]
    kind: str
    formats: list[str]  # asset kinds: ebook, audio, comic, read_along
    files: int
    size: int | None  # bytes to download, when the source says
    updated_at: datetime | None
    status: Verdict
    book_id: uuid.UUID | None  # the EchoBook book it is, or duplicates


class ImportPreviewOut(BaseModel):
    server: SourceServerOut
    libraries: list[SourceLibraryOut]
    users: list[SourceUserOut]
    books: list[PreviewBookOut]
    more: bool  # the source has more books than shown
    counts: dict[str, int]  # of the books shown, by status


class ImportSync(BaseModel):
    full: bool = False  # look at every book, not only those changed since the last import


class ImportStarted(BaseModel):
    connection: ImportOut
    job: JobOut


class ImportRecordOut(BaseModel):
    id: uuid.UUID
    source_id: str
    title: str
    status: RecordStatus
    book_id: uuid.UUID | None
    item_id: uuid.UUID | None  # the ingest item (GET /api/v1/ingest/{id})
    error: str
    source_updated_at: datetime | None
    updated_at: datetime


class ImportRecordPage(BaseModel):
    items: list[ImportRecordOut]
    total: int


# -- helpers -----------------------------------------------------------------------------------


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _out(row: ImportConnection, credentials: list[str]) -> ImportOut:
    config = row.config or {}
    return ImportOut(
        id=row.id,
        name=row.name,
        kind=row.kind,
        repo_id=row.repo_id,
        config=ImportConfigOut(
            url=config.get("url"),
            path=config.get("path"),
            username=config.get("username"),
            library_ids=config.get("library_ids"),
            auto_approve=config.get("auto_approve"),
            import_progress=bool(config.get("import_progress", True)),
        ),
        credentials=credentials,
        user_map={k: uuid.UUID(v) for k, v in (row.user_map or {}).items()},
        cursor=row.sync_cursor,
        last_synced_at=row.last_synced_at,
        last_checked_at=row.last_checked_at,
        last_error=row.last_error,
        last_job_id=row.last_job_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _server(info: Any) -> SourceServerOut:
    return SourceServerOut(
        name=info.name,
        version=info.version,
        user=info.user,
        is_admin=info.is_admin,
        capabilities=sorted(str(c) for c in info.capabilities),
    )


def _bad_gateway(exc: imports.SourceFailed) -> HTTPException:
    return HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))


# -- routes ------------------------------------------------------------------------------------


@router.get("/kinds")
async def list_kinds(_user: CurrentUser) -> list[ImportKindOut]:
    """What can be imported from and what each kind of connection needs."""
    return [
        ImportKindOut(
            kind=k.slug,  # type: ignore[arg-type]
            label=k.label,
            url=k.url,
            username=k.username,
            credentials=list(k.secrets),  # type: ignore[arg-type]
            required=[list(r) for r in k.required],
            admin_only=k.admin_only,
            signs_in=k.sign_in is not None,
        )
        for k in KINDS.values()
    ]


@router.get("")
async def list_imports(user: CurrentUser, session: Session, box: Box) -> list[ImportOut]:
    """Your import connections."""
    rows = await imports.list_connections(session, user)
    return [_out(row, imports.credential_fields(box, row)) for row in rows]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_import(
    body: NewImport, request: Request, user: CurrentUser, session: Session, box: Box
) -> ImportOut:
    """Save a connection to a repo you manage. Nothing is fetched until you test, preview or
    sync it, except for kinds that sign in when saved (`signs_in` in /kinds, such as Jellyfin):
    a password given is exchanged for an access token now, and only the token is kept."""
    async with service_errors(session):
        row = await imports.create(
            session,
            _settings(request),
            box,
            user,
            body.name,
            body.kind,
            body.repo_id,
            body.config.model_dump(exclude_none=True),
            body.credentials.model_dump(),
        )
    await session.commit()
    return _out(row, imports.credential_fields(box, row))


@router.get("/{connection_id}")
async def get_import(
    connection_id: uuid.UUID, user: CurrentUser, session: Session, box: Box
) -> ImportOut:
    async with service_errors(session):
        row = await imports.get(session, user, connection_id)
    return _out(row, imports.credential_fields(box, row))


@router.patch("/{connection_id}")
async def update_import(
    connection_id: uuid.UUID,
    body: ImportPatch,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
) -> ImportOut:
    """Change a connection. Changing the URL needs the credentials again. For a kind that signs
    in when saved (Jellyfin), a password given here signs in again and replaces the saved
    token; 422 if the server refuses it."""
    async with service_errors(session):
        row = await imports.update(
            session,
            _settings(request),
            box,
            user,
            connection_id,
            name=body.name,
            repo_id=body.repo_id,
            config=body.config.model_dump(exclude_unset=True) if body.config else None,
            credentials=body.credentials.model_dump(exclude_unset=True)
            if body.credentials
            else None,
            user_map={k: str(v) if v else None for k, v in body.user_map.items()}
            if body.user_map is not None
            else None,
        )
    await session.commit()
    return _out(row, imports.credential_fields(box, row))


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_import(connection_id: uuid.UUID, user: CurrentUser, session: Session) -> Response:
    """Forget a connection (the books it brought in stay)."""
    async with service_errors(session):
        await imports.delete(session, user, connection_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{connection_id}/test")
async def test_import(
    connection_id: uuid.UUID, request: Request, user: CurrentUser, session: Session, box: Box
) -> ImportTestOut:
    """Connect and sign in. A failure is an answer (`ok: false` with the reason), not an error."""
    async with service_errors(session):
        _, info, error = await imports.test(session, _settings(request), box, user, connection_id)
    await session.commit()
    return ImportTestOut(
        ok=info is not None, error=error, server=_server(info) if info is not None else None
    )


@router.post("/{connection_id}/preview")
async def preview_import(
    connection_id: uuid.UUID,
    request: Request,
    user: CurrentUser,
    session: Session,
    box: Box,
    limit: Annotated[int, Query(ge=1, le=imports.PREVIEW_LIMIT)] = 25,
) -> ImportPreviewOut:
    """What an import would do, for the source's first `limit` books. Changes nothing. 502 if
    the source can't be reached or refuses the credentials."""
    async with service_errors(session):
        try:
            found = await imports.preview(
                session, _settings(request), box, user, connection_id, limit
            )
        except imports.SourceFailed as exc:
            raise _bad_gateway(exc) from None
    return ImportPreviewOut(
        server=_server(found.info),
        libraries=[
            SourceLibraryOut(id=lib.source_id, name=lib.name, kind=str(lib.kind), selected=chosen)
            for lib, chosen in found.libraries
        ],
        users=[
            SourceUserOut(
                id=m.user.source_id,
                username=m.user.username,
                email=m.user.email,
                display_name=m.user.display_name,
                is_admin=m.user.is_admin,
                disabled=m.user.disabled,
                mapped_to=m.mapped_to,
                suggested=m.suggested,
            )
            for m in found.users
        ],
        books=[
            PreviewBookOut(
                source_id=book.source_id,
                title=book.title,
                authors=[c.name for c in book.contributors if c.role == "author"],
                kind=str(book.kind),
                formats=sorted({str(a.kind) for a in verdict.assets} or set()),
                files=len(verdict.assets),
                size=sum(a.size for a in verdict.assets if a.size) or None,
                updated_at=book.updated_at,
                status=verdict.status,  # type: ignore[arg-type]
                book_id=verdict.book_id,
            )
            for book, verdict in found.books
        ],
        more=found.more,
        counts=found.counts,
    )


@router.post("/{connection_id}/sync", status_code=status.HTTP_202_ACCEPTED)
async def sync_import(
    connection_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    box: Box,
    body: ImportSync | None = None,
) -> ImportStarted:
    """Queue an import (or re-sync). 409 while one from this connection is running."""
    async with service_errors(session):
        row, job = await imports.start(session, user, connection_id, full=bool(body and body.full))
    await session.commit()
    await session.refresh(row)
    await session.refresh(job)
    return ImportStarted(
        connection=_out(row, imports.credential_fields(box, row)), job=job_out(job)
    )


@router.get("/{connection_id}/records")
async def list_records(
    connection_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    status_: Annotated[RecordStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ImportRecordPage:
    """What became of each of the source's books, oldest first."""
    async with service_errors(session):
        rows, total = await imports.records(session, user, connection_id, status_, limit, offset)
    await session.commit()
    return ImportRecordPage(items=[_record_out(r) for r in rows], total=total)


def _record_out(row: ImportRecord) -> ImportRecordOut:
    return ImportRecordOut(
        id=row.id,
        source_id=row.source_id,
        title=row.title,
        status=row.status,  # type: ignore[arg-type]
        book_id=row.book_id,
        item_id=row.item_id,
        error=row.error,
        source_updated_at=row.source_updated_at,
        updated_at=row.updated_at,
    )
