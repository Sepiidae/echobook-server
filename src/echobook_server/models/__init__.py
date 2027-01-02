"""All tables. Import every model module here so Alembic and backups see the full schema."""

from .book import (
    Author,
    Book,
    BookAuthor,
    BookFile,
    BookStatus,
    Cover,
    CoverKind,
    Role,
    Series,
    name_key,
)
from .imports import ImportConnection, ImportProgress, ImportRecord
from .ingest import ACTIVE, IngestFile, IngestItem, IngestSource, IngestStatus
from .job import FINISHED, Job, JobControl, JobStatus, JobTask, TaskStatus
from .org import Group, GroupMember, Organization, OrgMember, OrgRole
from .reading import Bookmark, ReadingProgress, SyncMap
from .repo import DEFAULT_PATH_TEMPLATE, Permission, Repo, RepoShare
from .server import ServerSetting
from .storage import StorageGrant, StorageKind, StorageLocation
from .tts import TtsPreference, TtsProvider
from .user import Credential, CredentialKind, RefreshToken, User

__all__ = [
    "ACTIVE",
    "DEFAULT_PATH_TEMPLATE",
    "FINISHED",
    "Author",
    "Book",
    "BookAuthor",
    "BookFile",
    "BookStatus",
    "Bookmark",
    "Cover",
    "CoverKind",
    "Credential",
    "CredentialKind",
    "Group",
    "GroupMember",
    "ImportConnection",
    "ImportProgress",
    "ImportRecord",
    "IngestFile",
    "IngestItem",
    "IngestSource",
    "IngestStatus",
    "Job",
    "JobControl",
    "JobStatus",
    "JobTask",
    "OrgMember",
    "OrgRole",
    "Organization",
    "Permission",
    "ReadingProgress",
    "RefreshToken",
    "Repo",
    "RepoShare",
    "Role",
    "Series",
    "ServerSetting",
    "StorageGrant",
    "StorageKind",
    "StorageLocation",
    "SyncMap",
    "TaskStatus",
    "TtsPreference",
    "TtsProvider",
    "User",
    "name_key",
]
