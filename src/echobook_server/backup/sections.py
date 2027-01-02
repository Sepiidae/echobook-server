"""Which tables a backup holds. Tables are grouped into sections an admin can pick.

Every table in the metadata must be in TABLE_SECTIONS: a test fails when one isn't, so a new table
can't silently go unbacked-up. Add new tables here when you add their model.
"""

from collections.abc import Iterable
from enum import StrEnum

from sqlalchemy import Table

from .. import models  # noqa: F401 - registers every table on Base.metadata
from ..db import Base


class Section(StrEnum):
    USERS = "users"  # accounts, credentials (password hashes, sealed TOTP seeds), sessions
    ORGS = "orgs"  # organizations, members, groups
    STORAGE = "storage"  # storage locations (credentials stay sealed) and grants
    LIBRARY = "library"  # repos, shares and library metadata
    JOBS = "jobs"  # the job queue and its history; off by default
    SETTINGS = "settings"  # server-wide settings (the sealed token signing key, schedules)


DEFAULT_SECTIONS = frozenset(Section) - {Section.JOBS}

TABLE_SECTIONS: dict[str, Section] = {
    "user_account": Section.USERS,
    "credential": Section.USERS,
    "refresh_token": Section.USERS,
    "organization": Section.ORGS,
    "org_member": Section.ORGS,
    "user_group": Section.ORGS,
    "group_member": Section.ORGS,
    "storage_location": Section.STORAGE,
    "storage_grant": Section.STORAGE,
    "repo": Section.LIBRARY,
    "repo_share": Section.LIBRARY,
    "book": Section.LIBRARY,
    "author": Section.LIBRARY,
    "book_author": Section.LIBRARY,
    "series": Section.LIBRARY,
    "book_file": Section.LIBRARY,
    "cover": Section.LIBRARY,
    # Each user's place in their books, bookmarks and highlights, and read-along maps.
    "reading_progress": Section.LIBRARY,
    "bookmark": Section.LIBRARY,
    "sync_map": Section.LIBRARY,
    # Import connections (credentials stay sealed), what each source book became, and progress.
    "import_connection": Section.LIBRARY,
    "import_record": Section.LIBRARY,
    "import_progress": Section.LIBRARY,
    # Uploads in progress and their history: work state like the job queue (an item points at its
    # job), and unfinished ones need staged bytes that live outside the database.
    "ingest_item": Section.JOBS,
    "ingest_file": Section.JOBS,
    "job": Section.JOBS,
    "job_task": Section.JOBS,
    "server_setting": Section.SETTINGS,
    "tts_provider": Section.SETTINGS,  # sealed API keys
    "tts_preference": Section.USERS,
}


class UnmappedTable(RuntimeError):
    pass


def unmapped_tables() -> list[str]:
    return sorted(set(Base.metadata.tables) - set(TABLE_SECTIONS))


def section_of(table: Table) -> Section:
    try:
        return TABLE_SECTIONS[table.name]
    except KeyError:
        raise UnmappedTable(
            f"table {table.name!r} has no backup section: add it to backup/sections.py"
        ) from None


def parse_sections(names: Iterable[str] | None) -> frozenset[Section]:
    """A user's choice (None: the defaults). Raises ValueError for an unknown name."""
    if names is None:
        return DEFAULT_SECTIONS
    chosen = set()
    for name in names:
        try:
            chosen.add(Section(name.strip()))
        except ValueError:
            known = ", ".join(s.value for s in Section)
            raise ValueError(f"unknown backup section {name!r} (known: {known})") from None
    return frozenset(chosen)


def with_dependencies(sections: Iterable[Section]) -> frozenset[Section]:
    """The sections plus every section their tables' foreign keys point into, so a selective
    backup always restores (repos need their owners and storage, jobs need their users)."""
    result = set(sections)
    changed = True
    while changed:
        changed = False
        for table in Base.metadata.sorted_tables:
            if section_of(table) not in result:
                continue
            for fk in table.foreign_keys:
                needed = section_of(fk.column.table)
                if needed not in result:
                    result.add(needed)
                    changed = True
    return frozenset(result)


def tables_for(sections: Iterable[Section]) -> list[Table]:
    """The sections' tables in dependency order (parents before children)."""
    chosen = set(sections)
    return [t for t in Base.metadata.sorted_tables if section_of(t) in chosen]
