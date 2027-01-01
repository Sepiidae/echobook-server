"""The library: books, their people and series, their files and covers (ARCHITECTURE.md §2.1).

Authors and series belong to one repo, like the books: two repos never share rows, so deleting or
sharing a repo never touches another. Paths are relative to the repo's folder on its storage
location. The database indexes what's on disk; `metadata.opf` beside each book is the source of
truth (AGENTS.md)."""

import uuid
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, Float, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class Role(StrEnum):
    AUTHOR = "author"
    NARRATOR = "narrator"
    EDITOR = "editor"
    ILLUSTRATOR = "illustrator"
    TRANSLATOR = "translator"


class BookStatus(StrEnum):
    ORGANIZING = "organizing"  # its files are being copied in; not listed yet
    READY = "ready"
    DELETING = "deleting"  # its files are being removed; not listed any more


class CoverKind(StrEnum):
    ORIGINAL = "original"
    THUMBNAIL = "thumbnail"


def name_key(value: str) -> str:
    """How names compare: case and spacing ignored, the same on every database (MariaDB's
    collations ignore case, PostgreSQL's don't)."""
    return " ".join(value.casefold().split())[:255]


class Series(IdMixin, TimestampMixin, Base):
    __tablename__ = "series"
    __table_args__ = (UniqueConstraint("repo_id", "key"),)

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repo.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    key: Mapped[str] = mapped_column(String(255))  # name_key(name)


class Author(IdMixin, TimestampMixin, Base):
    """A person credited on books of one repo, in any role."""

    __tablename__ = "author"
    __table_args__ = (UniqueConstraint("repo_id", "key"),)

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repo.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    sort_name: Mapped[str] = mapped_column(String(255))
    key: Mapped[str] = mapped_column(String(255))  # name_key(name)


class Book(IdMixin, TimestampMixin, Base):
    """A work: one title, with any number of files (an EPUB, a PDF, an M4B, a folder of MP3s)."""

    __tablename__ = "book"
    __table_args__ = (
        UniqueConstraint("repo_id", "folder"),
        Index("ix_book_repo_id_status_sort_title", "repo_id", "status", "sort_title"),
    )

    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repo.id", ondelete="CASCADE"))
    # Its folder within the repo, from the path template. Unique, so two books never share one.
    folder: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(16), default=BookStatus.ORGANIZING)
    title: Mapped[str] = mapped_column(String(512))
    sort_title: Mapped[str] = mapped_column(String(512))
    subtitle: Mapped[str | None] = mapped_column(String(512))
    language: Mapped[str | None] = mapped_column(String(35))
    description: Mapped[str | None] = mapped_column(Text)
    publisher: Mapped[str | None] = mapped_column(String(255))
    published: Mapped[str | None] = mapped_column(String(10))  # YYYY, YYYY-MM or YYYY-MM-DD
    identifiers: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # isbn, asin, ...
    isbn: Mapped[str | None] = mapped_column(String(32), index=True)  # for duplicate checks
    subjects: Mapped[list[str]] = mapped_column(JSON, default=list)
    series_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("series.id", ondelete="SET NULL"), index=True
    )
    series_index: Mapped[float | None] = mapped_column(Float)
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL")
    )


class BookAuthor(IdMixin, Base):
    __tablename__ = "book_author"
    __table_args__ = (UniqueConstraint("book_id", "author_id", "role"),)

    book_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("book.id", ondelete="CASCADE"))
    author_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("author.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), default=Role.AUTHOR)
    position: Mapped[int] = mapped_column(default=0)  # order within the role


class BookFile(IdMixin, TimestampMixin, Base):
    """One file of a book on the repo's storage. A multi-file audiobook has one per track, in
    `position` order."""

    __tablename__ = "book_file"
    __table_args__ = (UniqueConstraint("book_id", "path"),)

    book_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("book.id", ondelete="CASCADE"))
    # Where it is, relative to the repo's folder, and its name within the book's folder. They
    # differ only while a move to a new folder is under way (see services.library.move).
    path: Mapped[str] = mapped_column(String(700))
    name: Mapped[str] = mapped_column(String(512))
    position: Mapped[int] = mapped_column(default=0)
    format: Mapped[str] = mapped_column(String(16))  # metadata.Format
    media_type: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    page_count: Mapped[int | None]
    chapters: Mapped[list[Any]] = mapped_column(JSON, default=list)  # audio: title, start, end
    toc: Mapped[list[Any]] = mapped_column(JSON, default=list)  # ebooks: title, level, href/page
    media_overlays: Mapped[bool] = mapped_column(default=False)
    # The ingest item that added it, so a rejected item can take back exactly what it added.
    # No foreign key: ingest_item already points at book, and the id is only a label.
    ingest_item_id: Mapped[uuid.UUID | None] = mapped_column(index=True)


class Cover(IdMixin, TimestampMixin, Base):
    __tablename__ = "cover"
    __table_args__ = (UniqueConstraint("book_id", "kind"),)

    book_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("book.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))  # CoverKind
    source: Mapped[str] = mapped_column(String(32))  # embedded, folder image, ...
    path: Mapped[str] = mapped_column(String(700))  # relative to the repo's folder
    name: Mapped[str] = mapped_column(String(64))  # within the book's folder
    media_type: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    width: Mapped[int | None]
    height: Mapped[int | None]
    sha256: Mapped[str] = mapped_column(String(64))  # for ETags
    ingest_item_id: Mapped[uuid.UUID | None] = mapped_column(index=True)  # as on book_file


__all__ = [
    "Author",
    "Book",
    "BookAuthor",
    "BookFile",
    "BookStatus",
    "Cover",
    "CoverKind",
    "Role",
    "Series",
    "name_key",
]
