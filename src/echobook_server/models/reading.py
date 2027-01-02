"""Reading and listening: each user's place in a book, their bookmarks and highlights, and the
book's read-along sync map (ARCHITECTURE.md §2.1, §2.9, ADR 0005).

Progress and bookmarks are personal: only their user sees them. `updated_at` is always set by the
server and is what offline sync pages by (`?since=`). A deleted bookmark stays as a tombstone
(`deleted_at`) so other devices learn about the delete."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Double, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, utcnow


class ReadingProgress(IdMixin, Base):
    """One row per (user, book): where they are, in the text and in the audio."""

    __tablename__ = "reading_progress"
    __table_args__ = (
        UniqueConstraint("user_id", "book_id"),
        Index("ix_reading_progress_user_id_updated_at", "user_id", "updated_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"))
    book_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("book.id", ondelete="CASCADE"), index=True
    )
    # The file the position is in (the EPUB being read, or the audio track playing). No foreign
    # key: a file can be replaced, and the position should survive as far as it can.
    file_id: Mapped[uuid.UUID | None]
    locator: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # opaque to the server
    percent: Mapped[float] = mapped_column(Double, default=0.0)  # 0..1 through the whole book
    # Listening, when known: seconds into `audio_file_id`, and into the whole audiobook.
    audio_file_id: Mapped[uuid.UUID | None]
    audio_seconds: Mapped[float | None] = mapped_column(Double)
    audio_total_seconds: Mapped[float | None] = mapped_column(Double)
    finished: Mapped[bool] = mapped_column(default=False)
    # The two Continue bars, each kept when a save only says where the other is: how far
    # through the text (0..1) and through the audio (0..1). Null until known.
    read_fraction: Mapped[float | None] = mapped_column(Double)
    listen_fraction: Mapped[float | None] = mapped_column(Double)
    # Hidden from Continue until the next save (which clears it). Stamped with updated_at, so
    # other devices learn of it through `?since=`.
    hidden_at: Mapped[datetime | None]
    device_name: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)  # set by the server only


class Bookmark(IdMixin, Base):
    """A bookmark (a place) or a highlight (a range, with the text it covers), optionally with a
    note and a colour."""

    __tablename__ = "bookmark"
    __table_args__ = (
        Index("ix_bookmark_user_id_updated_at", "user_id", "updated_at"),
        Index("ix_bookmark_book_id_user_id", "book_id", "user_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"))
    book_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("book.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16), default="bookmark")  # bookmark | highlight
    file_id: Mapped[uuid.UUID | None]
    locator: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    end_locator: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # highlights: the end
    text: Mapped[str | None] = mapped_column(Text)  # highlights: the text they cover
    note: Mapped[str | None] = mapped_column(Text)
    color: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)  # set by the server only
    deleted_at: Mapped[datetime | None]  # a tombstone, kept for sync


class SyncMap(IdMixin, Base):
    """A book's read-along map (the served `sync.json`), built by the `sync_map` job. Also
    written as `sync.json` beside `metadata.opf`."""

    __tablename__ = "sync_map"

    book_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("book.id", ondelete="CASCADE"), unique=True
    )
    source: Mapped[str] = mapped_column(String(32))  # media_overlay | generated
    # The ebook the text positions are in; the map goes with it.
    text_file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("book_file.id", ondelete="CASCADE"), index=True
    )
    anchor_count: Mapped[int] = mapped_column(default=0)
    document: Mapped[dict[str, Any]] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))  # of the document, for ETags
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)


__all__ = ["Bookmark", "ReadingProgress", "SyncMap"]
