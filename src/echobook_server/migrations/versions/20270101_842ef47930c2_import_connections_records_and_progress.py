"""import connections, records and progress (imports from other library servers)

Revision ID: 842ef47930c2
Revises: 6c35c075d51c
Create Date: 2027-01-01 19:30:38.557243
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "842ef47930c2"
down_revision: str | None = "6c35c075d51c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_connection",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("secrets_sealed", sa.Text(), nullable=True),
        sa.Column("user_map", sa.JSON(), nullable=False),
        sa.Column("sync_cursor", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("last_job_id", sa.Uuid(), nullable=True),
        sa.Column("last_synced_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["user_account.id"],
            name=op.f("fk_import_connection_owner_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repo_id"],
            ["repo.id"],
            name=op.f("fk_import_connection_repo_id_repo"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_connection")),
    )
    with op.batch_alter_table("import_connection", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_import_connection_owner_user_id"), ["owner_user_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_import_connection_repo_id"), ["repo_id"], unique=False)

    op.create_table(
        "import_record",
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.String(length=255), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=True),
        sa.Column("item_id", sa.Uuid(), nullable=True),
        sa.Column("assets", sa.JSON(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("metadata_hint", sa.JSON(), nullable=True),
        sa.Column(
            "source_updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True
        ),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["book_id"],
            ["book.id"],
            name=op.f("fk_import_record_book_id_book"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["connection_id"],
            ["import_connection.id"],
            name=op.f("fk_import_record_connection_id_import_connection"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_record")),
        sa.UniqueConstraint(
            "connection_id", "source_id", name=op.f("uq_import_record_connection_id_source_id")
        ),
    )
    with op.batch_alter_table("import_record", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_import_record_book_id"), ["book_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_import_record_item_id"), ["item_id"], unique=False)

    op.create_table(
        "import_progress",
        sa.Column("record_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("fraction", sa.Double(), nullable=True),
        sa.Column("seconds", sa.Double(), nullable=True),
        sa.Column("page", sa.Integer(), nullable=True),
        sa.Column("locator", sa.Text(), nullable=True),
        sa.Column("finished", sa.Boolean(), nullable=False),
        sa.Column(
            "source_updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["record_id"],
            ["import_record.id"],
            name=op.f("fk_import_progress_record_id_import_record"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_import_progress_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_progress")),
        sa.UniqueConstraint(
            "record_id", "user_id", name=op.f("uq_import_progress_record_id_user_id")
        ),
    )
    with op.batch_alter_table("import_progress", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_import_progress_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    # Tables only: MariaDB refuses to drop an index a foreign key uses.
    op.drop_table("import_progress")
    op.drop_table("import_record")
    op.drop_table("import_connection")
