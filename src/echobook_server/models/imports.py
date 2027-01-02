"""Imports from other library servers (ARCHITECTURE.md §2.11): a saved connection to a source,
what each of its books became here, and the reading progress it brought along.

A connection belongs to the user who made it and brings books into one repo they manage. Its
credentials are sealed (`secrets_sealed`, SecretBox, purpose `import-secrets`) and never leave the
server. Ids of ingest items and jobs are kept without foreign keys (as `book_file.ingest_item_id`
does), so the library section of a backup restores without the job history.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Double, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class ImportConnection(IdMixin, TimestampMixin, Base):
    __tablename__ = "import_connection"

    name: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(32))  # imports.connections.KINDS
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    repo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repo.id", ondelete="CASCADE"), index=True
    )
    # Non-secret settings: url or path, username, library ids to import, options.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    secrets_sealed: Mapped[str | None] = mapped_column(Text)
    # Source user id -> EchoBook user id (as strings), for progress.
    user_map: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Re-sync from here: the newest change time seen in the last run that had no failures.
    sync_cursor: Mapped[datetime | None]
    last_job_id: Mapped[uuid.UUID | None]
    last_synced_at: Mapped[datetime | None]
    last_checked_at: Mapped[datetime | None]
    last_error: Mapped[str] = mapped_column(Text, default="")


class ImportRecord(IdMixin, TimestampMixin, Base):
    """One book of the source and what became of it: queued as an ingest item, added as a book,
    matched to a book that was already here, or failed."""

    __tablename__ = "import_record"
    __table_args__ = (UniqueConstraint("connection_id", "source_id"),)

    connection_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("import_connection.id", ondelete="CASCADE")
    )
    source_id: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16))  # queued | imported | duplicate | failed
    book_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("book.id", ondelete="SET NULL"), index=True
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(index=True)  # the latest ingest item
    # Which of the source's files came in (their keys), and a digest of the whole set, so a
    # re-sync adds only new files.
    assets: Mapped[list[Any]] = mapped_column(JSON, default=list)
    fingerprint: Mapped[str] = mapped_column(String(64), default="")
    # The source's metadata (library.metadata.BookMetadata), which the identify job prefers to
    # what it finds in the files.
    metadata_hint: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    source_updated_at: Mapped[datetime | None]
    error: Mapped[str] = mapped_column(Text, default="")


class ImportProgress(IdMixin, TimestampMixin, Base):
    """Where a user was in one of the source's books, as of its last import. It hangs off the
    book's record, so progress for a book still on its way in is kept until the book arrives
    (`import_record.book_id`). A re-sync updates it."""

    __tablename__ = "import_progress"
    __table_args__ = (UniqueConstraint("record_id", "user_id"),)

    record_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_record.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    # Double precision: MariaDB FLOAT is single precision.
    fraction: Mapped[float | None] = mapped_column(Double)  # 0..1
    seconds: Mapped[float | None] = mapped_column(Double)  # into the whole audiobook
    page: Mapped[int | None]
    locator: Mapped[str | None] = mapped_column(Text)  # an EPUB CFI or the source's own
    finished: Mapped[bool] = mapped_column(default=False)
    source_updated_at: Mapped[datetime | None]
