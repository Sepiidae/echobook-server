"""Books on their way in: uploaded, identified, reviewed, then organised (ARCHITECTURE.md §2.4).

Uploads feed this table today. Imports, catalog downloads and audiobook generation will feed the
same rows (`source`), so everything new goes through the same identify, review and organise path.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class IngestStatus(StrEnum):
    UPLOADING = "uploading"  # waiting for its bytes
    IDENTIFYING = "identifying"  # the identify job is reading it
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"  # the organise job is queued
    ORGANIZING = "organizing"
    DONE = "done"
    FAILED = "failed"
    REJECTED = "rejected"


# Still holding staged bytes (and counted against the quota).
ACTIVE = frozenset(
    {
        IngestStatus.UPLOADING,
        IngestStatus.IDENTIFYING,
        IngestStatus.NEEDS_REVIEW,
        IngestStatus.APPROVED,
        IngestStatus.ORGANIZING,
    }
)


class IngestSource(StrEnum):
    UPLOAD = "upload"
    CATALOG = "catalog"  # downloaded from a public-domain catalog by a job
    IMPORT = "import"  # from another library server (echobook_server.imports)
    # Later: tts


class IngestItem(IdMixin, TimestampMixin, Base):
    """One book being added: a single file, a folder of audio files or an unpacked zip."""

    __tablename__ = "ingest_item"
    __table_args__ = (
        Index("ix_ingest_item_repo_id_status", "repo_id", "status"),
        Index("ix_ingest_item_status_expires_at", "status", "expires_at"),
    )

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repo.id", ondelete="CASCADE"))
    uploader_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(16), default=IngestSource.UPLOAD)
    status: Mapped[str] = mapped_column(String(16), default=IngestStatus.UPLOADING)
    name: Mapped[str] = mapped_column(String(255))  # what the user called it, sanitised
    # Its folder in the staging area, relative to the staging root.
    staging_path: Mapped[str] = mapped_column(String(64))
    total_size: Mapped[int] = mapped_column(BigInteger)  # declared, then what was unpacked
    # An upload nobody has added to by then is abandoned and cleaned up.
    expires_at: Mapped[datetime | None]
    # What the identify job found (metadata.Extracted without the cover bytes), its proposal
    # (api.schemas.BookMetadata) as edited by reviewers, and books it may duplicate.
    detected: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    proposed: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    duplicates: Mapped[list[Any]] = mapped_column(JSON, default=list)
    confidence: Mapped[float | None]
    cover_file: Mapped[str | None] = mapped_column(String(64))  # in the staging folder
    # Approve onto this existing book, or the book the organise job made.
    book_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("book.id", ondelete="SET NULL"), index=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("job.id", ondelete="SET NULL"), index=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None]
    error: Mapped[str] = mapped_column(Text, default="")
    # Whether a failed item's job may run again (its staged files are kept meanwhile). False
    # once a failure can't be fixed by trying again (a wrong format, no space left).
    retryable: Mapped[bool] = mapped_column(default=True)


class IngestFile(IdMixin, Base):
    """One file of an item. `path` is its sanitised path within the item ('CD1/01.mp3')."""

    __tablename__ = "ingest_file"
    __table_args__ = (UniqueConstraint("item_id", "position"),)

    item_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ingest_item.id", ondelete="CASCADE"))
    position: Mapped[int]
    path: Mapped[str] = mapped_column(String(512))
    size: Mapped[int] = mapped_column(BigInteger)
    received: Mapped[int] = mapped_column(BigInteger, default=0)
    # Set by the identify job.
    format: Mapped[str | None] = mapped_column(String(16))
    sha256: Mapped[str | None] = mapped_column(String(64))
    # "book" (a file of the book), "cover" (an image beside it) or "skipped" (anything else).
    role: Mapped[str | None] = mapped_column(String(16))
    # Its name in the book's folder, chosen by the organise job once, before the copy starts,
    # so a resumed job copies to the same place.
    target_path: Mapped[str | None] = mapped_column(String(700))
    target_position: Mapped[int | None]
