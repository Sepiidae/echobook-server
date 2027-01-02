"""Request and response bodies for /api/v1. Additive changes only (see AGENTS.md)."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..library.metadata import BookMetadata, Contributor, RoleName


class UserOut(BaseModel):
    id: uuid.UUID
    username: str
    email: str | None
    display_name: str
    is_admin: bool
    is_active: bool
    mfa_enabled: bool
    created_at: datetime


class SetupStatus(BaseModel):
    needs_setup: bool


class NewUser(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)
    email: str | None = Field(default=None, max_length=320)
    display_name: str = Field(default="", max_length=128)


class NewUserByAdmin(NewUser):
    is_admin: bool = False


class UserPatch(BaseModel):
    """Fields an admin may change. Omitted fields stay as they are."""

    display_name: str | None = Field(default=None, max_length=128)
    email: str | None = Field(default=None, max_length=320)
    is_admin: bool | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, max_length=1024)


class ProfilePatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    email: str | None = Field(default=None, max_length=320)


class LoginRequest(BaseModel):
    username: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    device_name: str = Field(default="", max_length=128)


class MfaRequest(BaseModel):
    mfa_token: str = Field(max_length=4096)
    code: str = Field(max_length=64)
    device_name: str = Field(default="", max_length=128)


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LoginResult(BaseModel):
    """Either tokens, or `mfa_required` with a ticket for POST /auth/login/mfa."""

    mfa_required: bool = False
    mfa_token: str | None = None
    tokens: Tokens | None = None


class RefreshRequest(BaseModel):
    refresh_token: str = Field(max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)
    device_name: str = Field(default="", max_length=128)


class TotpSetup(BaseModel):
    secret: str
    otpauth_uri: str


class CodeRequest(BaseModel):
    code: str = Field(max_length=64)


class TotpDisable(BaseModel):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=64)


class RecoveryCodes(BaseModel):
    codes: list[str]


class SessionOut(BaseModel):
    id: uuid.UUID  # the session (token family); DELETE it to sign that device out
    device_name: str
    last_refreshed_at: datetime
    expires_at: datetime
    current: bool  # true for the session the request's access token belongs to


class OrgOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    require_mfa: bool
    my_role: str | None  # None when a server admin looks at an organization they aren't in
    created_at: datetime


class NewOrg(BaseModel):
    name: str = Field(max_length=128)
    slug: str = Field(max_length=64)


class OrgPatch(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    require_mfa: bool | None = None


class MemberOut(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str
    role: str


class NewMember(BaseModel):
    username: str = Field(max_length=64)
    role: Literal["owner", "admin", "member"] = "member"


class RoleChange(BaseModel):
    role: Literal["owner", "admin", "member"]


class GroupOut(BaseModel):
    id: uuid.UUID
    name: str
    member_count: int


class GroupIn(BaseModel):
    name: str = Field(max_length=128)


class GroupMemberOut(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str


class StorageOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    config: dict[str, Any] | None  # for administrators only; never includes credentials
    scope: Literal["server", "user", "org"]
    quota_bytes: int | None
    used_bytes: int
    healthy: bool
    last_checked_at: datetime | None
    last_error: str | None  # for administrators only


class NewStorage(BaseModel):
    name: str = Field(max_length=128)
    kind: Literal["fs"]
    config: dict[str, Any]
    quota_bytes: int | None = Field(default=None, ge=0)


class StoragePatch(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    quota_bytes: int | None = Field(default=None, ge=0)
    clear_quota: bool = False  # set to remove the location's quota


class GrantOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None
    group_id: uuid.UUID | None
    org_id: uuid.UUID | None
    quota_bytes: int | None
    used_bytes: int
    created_at: datetime


class NewGrant(BaseModel):
    """Exactly one of user_id, group_id and org_id."""

    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None
    org_id: uuid.UUID | None = None
    quota_bytes: int | None = Field(default=None, ge=0)


class GrantPatch(BaseModel):
    """Omitted fields stay as they are."""

    quota_bytes: int | None = Field(default=None, ge=0)
    clear_quota: bool = False  # set to remove the grant's quota (the location's still applies)


class RepoOut(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    description: str
    owner_user_id: uuid.UUID | None
    owner_org_id: uuid.UUID | None
    location_id: uuid.UUID
    path: str
    path_template: str
    dlna_enabled: bool  # the repo's own switch
    dlna_active: bool  # whether it is actually shared: the server must allow DLNA too
    my_permission: Literal["read", "write", "manage"]
    created_at: datetime
    # Approve uploads without review when their metadata is confident and unique.
    auto_approve: bool = False


class NewRepo(BaseModel):
    name: str = Field(max_length=128)
    location_id: uuid.UUID
    org_id: uuid.UUID | None = None  # an organization's repo instead of your own
    description: str = Field(default="", max_length=4000)
    path_template: str | None = Field(default=None, max_length=255)


class RepoPatch(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=4000)
    path_template: str | None = Field(default=None, max_length=255)
    dlna_enabled: bool | None = None
    auto_approve: bool | None = None


class ShareOut(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID | None
    group_id: uuid.UUID | None
    label: str  # username or group name
    permission: Literal["read", "write", "manage"]


class NewShare(BaseModel):
    """Exactly one of username and group_id."""

    username: str | None = Field(default=None, max_length=64)
    group_id: uuid.UUID | None = None
    permission: Literal["read", "write", "manage"] = "read"


class SharePatch(BaseModel):
    permission: Literal["read", "write", "manage"]


JobStatusName = Literal[
    "queued", "running", "paused", "waiting_for_user", "done", "failed", "cancelled"
]


class JobOut(BaseModel):
    id: uuid.UUID
    kind: str
    owner_user_id: uuid.UUID
    repo_id: uuid.UUID | None
    status: JobStatusName
    # What the user asked a running job to do; it happens at the job's next checkpoint.
    requested: Literal["cancel", "pause"] | None
    progress: int = Field(ge=0, le=100)
    eta_at: datetime | None  # estimated finish, while running
    message: str
    priority: int  # higher runs first, then the oldest
    attempts: int  # runs lost to a worker that died or stalled; it fails at max_attempts
    max_attempts: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class JobTaskOut(BaseModel):
    id: uuid.UUID
    key: str
    label: str
    position: int
    status: Literal["pending", "running", "done", "failed"]
    progress: int = Field(ge=0, le=100)
    message: str
    started_at: datetime | None
    finished_at: datetime | None


class JobDetail(JobOut):
    result: dict[str, Any] | None
    tasks: list[JobTaskOut]


class JobReorder(BaseModel):
    """Administrators: -1000 to 1000. Owners: -100 to 0, to let their other jobs go first."""

    priority: int


BackupSectionName = Literal["users", "orgs", "storage", "library", "jobs", "settings"]


class BackupOut(BaseModel):
    """A backup file. Backups hold password hashes and sealed secrets: keep them as safe as the
    database."""

    name: str
    size: int
    created_at: datetime | None
    scheduled: bool  # made by the daily schedule (and pruned by its retention)


class BackupRequest(BaseModel):
    # None: the schedule's sections. Sections that the chosen ones depend on are added.
    sections: list[BackupSectionName] | None = None


class BackupDestination(BaseModel):
    """`directory`: a directory on the server (`path`; none means `<data dir>/backups`).
    `storage`: a server storage location (`location_id`), under `prefix`."""

    kind: Literal["directory", "storage"] = "directory"
    path: str | None = None
    location_id: uuid.UUID | None = None
    prefix: str = Field(default="backups", max_length=200)


class BackupSchedule(BaseModel):
    enabled: bool = True
    time: str = Field(default="03:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")  # daily, UTC
    sections: list[BackupSectionName] = Field(min_length=1)
    retention: int = Field(default=7, ge=1, le=3650)  # scheduled backups to keep
    destination: BackupDestination = Field(default_factory=BackupDestination)


# -- ingest ------------------------------------------------------------------------------------

IngestStatusName = Literal[
    "uploading",
    "identifying",
    "needs_review",
    "approved",
    "organizing",
    "done",
    "failed",
    "rejected",
]


class UploadFile(BaseModel):
    path: str = Field(min_length=1, max_length=1024)  # its name, or path within the folder
    size: int = Field(ge=1)  # bytes


class NewUpload(BaseModel):
    """One book: a single file, or every file of a folder (an audiobook's MP3s). A zip of audio
    files is one file; the server unpacks it."""

    repo_id: uuid.UUID
    name: str = Field(default="", max_length=255)  # the file or folder name; default the first path
    files: list[UploadFile] = Field(min_length=1, max_length=10_000)


class IngestFileOut(BaseModel):
    position: int  # PUT chunks to /api/v1/ingest/{id}/files/{position}
    path: str  # cleaned of anything unsafe
    size: int
    received: int  # the next chunk starts here
    format: str | None  # what the content is (after identify)
    role: Literal["book", "cover", "skipped", "archive"] | None


class DuplicateOut(BaseModel):
    book_id: uuid.UUID
    title: str
    reasons: list[Literal["same_file", "same_isbn", "same_title_and_author"]]


class IngestItemOut(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    uploader_id: uuid.UUID
    source: str  # upload (later also import, catalog, tts)
    status: IngestStatusName
    name: str
    total_size: int
    received: int
    expires_at: datetime | None  # an unfinished upload is abandoned then
    job_id: uuid.UUID | None  # the identify or organise job, to follow on /api/v1/jobs
    book_id: uuid.UUID | None  # the book it went (or is going) to
    proposed: BookMetadata | None
    confidence: float | None  # 0 to 1: how far to trust the title and authors found
    duplicates: list[DuplicateOut]
    has_cover: bool  # GET /api/v1/ingest/{id}/cover
    error: str
    created_at: datetime
    updated_at: datetime
    formats: list[str] = []  # of its book files, once identified: epub, mp3, ...
    has_duplicates: bool = False  # duplicates is not empty: bulk approval skips it by default


class IngestItemDetail(IngestItemOut):
    files: list[IngestFileOut]
    # What identify found: metadata.Extracted (fields, per-field sources and confidence,
    # warnings) plus per-file details, as JSON.
    detected: dict[str, Any] | None
    chunk_bytes: int  # the largest chunk the server accepts


class IngestPage(BaseModel):
    items: list[IngestItemOut]
    total: int


class Approval(BaseModel):
    proposed: BookMetadata | None = None  # a last edit, saved with the approval
    book_id: uuid.UUID | None = None  # add the files to this existing book instead


IngestSort = Literal["created", "-created", "confidence", "-confidence", "name", "-name"]


class BulkApproval(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    include_duplicates: bool = False  # else items with possible duplicates are skipped


class BulkRejection(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=500)


class BulkItemResult(BaseModel):
    id: uuid.UUID
    # ok; conflict (already handled, or its status changed); not_found (or not yours to
    # review); skipped (possible duplicates); error (see detail).
    outcome: Literal["ok", "conflict", "not_found", "skipped", "error"]
    detail: str
    status: IngestStatusName | None  # the item's status afterwards, when known
    job_id: uuid.UUID | None  # an approval's organise job, to follow on /api/v1/jobs


class BulkOutcome(BaseModel):
    results: list[BulkItemResult]  # one per distinct id, in the order sent
    ok: int
    conflict: int
    not_found: int
    skipped: int
    error: int


# -- library -----------------------------------------------------------------------------------


class PersonOut(BaseModel):
    id: uuid.UUID  # the author id, for /repos/{id}/books?author_id=
    name: str
    sort_name: str
    role: RoleName


class SeriesRef(BaseModel):
    id: uuid.UUID
    name: str
    index: float | None


class BookFileOut(BaseModel):
    id: uuid.UUID  # GET /api/v1/books/{book_id}/files/{id}
    name: str
    position: int
    format: str
    media_type: str
    size: int
    sha256: str
    duration_ms: int | None
    page_count: int | None
    chapters: list[dict[str, Any]]  # audio: title, start, end (seconds)
    toc: list[dict[str, Any]]  # ebooks: title, level, href or page
    media_overlays: bool


class CoverOut(BaseModel):
    kind: Literal["original", "thumbnail"]  # GET /api/v1/books/{id}/cover?size=
    media_type: str
    width: int | None
    height: int | None


class BookOut(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    title: str
    subtitle: str | None
    sort_title: str
    contributors: list[PersonOut]
    series: SeriesRef | None
    language: str | None
    published: str | None
    formats: list[str]
    duration_ms: int | None  # audio, all files together
    has_cover: bool
    created_at: datetime
    updated_at: datetime


class BookDetail(BookOut):
    status: Literal["organizing", "ready", "deleting"]
    description: str | None
    publisher: str | None
    identifiers: dict[str, str]
    subjects: list[str]
    folder: str  # within the repo
    files: list[BookFileOut]
    covers: list[CoverOut]


class BookEdited(BookDetail):
    move_job_id: uuid.UUID | None  # set when the files are moving to a new folder


class BookPage(BaseModel):
    items: list[BookOut]
    total: int


class BookPatch(BaseModel):
    """Omitted fields stay as they are. `contributors` replaces the whole list."""

    title: str | None = Field(default=None, min_length=1, max_length=512)
    subtitle: str | None = Field(default=None, max_length=512)
    sort_title: str | None = Field(default=None, max_length=512)
    contributors: list[Contributor] | None = Field(default=None, max_length=100)
    series: str | None = Field(default=None, max_length=255)
    series_index: float | None = Field(default=None, ge=0, le=100_000)
    language: str | None = Field(default=None, max_length=35)
    publisher: str | None = Field(default=None, max_length=255)
    published: str | None = Field(default=None, max_length=10)
    description: str | None = Field(default=None, max_length=20_000)
    identifiers: dict[str, str] | None = None
    subjects: list[str] | None = None
    # Move the files when the path template now gives another folder.
    move_files: bool = True


class AuthorOut(BaseModel):
    id: uuid.UUID
    name: str
    sort_name: str
    books: int


class AuthorPage(BaseModel):
    items: list[AuthorOut]
    total: int


class SeriesOut(BaseModel):
    id: uuid.UUID
    name: str
    books: int


class SeriesPage(BaseModel):
    items: list[SeriesOut]
    total: int
