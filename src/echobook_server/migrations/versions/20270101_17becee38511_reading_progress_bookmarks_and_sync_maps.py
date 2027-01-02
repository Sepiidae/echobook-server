"""reading progress, bookmarks and sync maps

Revision ID: 17becee38511
Revises: 5182ad8aa5e7
Create Date: 2027-01-01 18:58:16.478292
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "17becee38511"
down_revision: str | None = "5182ad8aa5e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bookmark",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("locator", sa.JSON(), nullable=True),
        sa.Column("end_locator", sa.JSON(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("color", sa.String(length=16), nullable=True),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["book_id"], ["book.id"], name=op.f("fk_bookmark_book_id_book"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_bookmark_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_bookmark")),
    )
    with op.batch_alter_table("bookmark", schema=None) as batch_op:
        batch_op.create_index("ix_bookmark_book_id_user_id", ["book_id", "user_id"], unique=False)
        batch_op.create_index(
            "ix_bookmark_user_id_updated_at", ["user_id", "updated_at"], unique=False
        )

    op.create_table(
        "reading_progress",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("locator", sa.JSON(), nullable=True),
        sa.Column("percent", sa.Float(), nullable=False),
        sa.Column("audio_file_id", sa.Uuid(), nullable=True),
        sa.Column("audio_seconds", sa.Float(), nullable=True),
        sa.Column("audio_total_seconds", sa.Float(), nullable=True),
        sa.Column("finished", sa.Boolean(), nullable=False),
        sa.Column("device_name", sa.String(length=128), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["book_id"],
            ["book.id"],
            name=op.f("fk_reading_progress_book_id_book"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_reading_progress_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reading_progress")),
        sa.UniqueConstraint("user_id", "book_id", name=op.f("uq_reading_progress_user_id_book_id")),
    )
    with op.batch_alter_table("reading_progress", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_reading_progress_book_id"), ["book_id"], unique=False)
        batch_op.create_index(
            "ix_reading_progress_user_id_updated_at", ["user_id", "updated_at"], unique=False
        )

    op.create_table(
        "sync_map",
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("text_file_id", sa.Uuid(), nullable=False),
        sa.Column("anchor_count", sa.Integer(), nullable=False),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["book_id"], ["book.id"], name=op.f("fk_sync_map_book_id_book"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["text_file_id"],
            ["book_file.id"],
            name=op.f("fk_sync_map_text_file_id_book_file"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sync_map")),
        sa.UniqueConstraint("book_id", name=op.f("uq_sync_map_book_id")),
    )
    with op.batch_alter_table("sync_map", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_sync_map_text_file_id"), ["text_file_id"], unique=False
        )


def downgrade() -> None:
    # Drop the tables without dropping their indexes first: MariaDB refuses to drop an index that
    # a foreign key uses.
    op.drop_table("sync_map")
    op.drop_table("reading_progress")
    op.drop_table("bookmark")
