"""job queue

Revision ID: f9e609a0ecd5
Revises: f2c075c9c52e
Create Date: 2027-01-01 14:02:36.725017
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "f9e609a0ecd5"
down_revision: str | None = "f2c075c9c52e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job",
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("control", sa.String(length=16), nullable=True),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("eta_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_id", sa.String(length=32), nullable=True),
        sa.Column("lease_expires_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("started_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("finished_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["user_account.id"],
            name=op.f("fk_job_owner_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repo.id"], name=op.f("fk_job_repo_id_repo"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job")),
    )
    with op.batch_alter_table("job", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_job_owner_user_id"), ["owner_user_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_job_repo_id"), ["repo_id"], unique=False)
        batch_op.create_index("ix_job_status_kind", ["status", "kind"], unique=False)
        batch_op.create_index("ix_job_updated_at", ["updated_at"], unique=False)

    op.create_table(
        "job_task",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("label", sa.String(length=255), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("started_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("finished_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job.id"], name=op.f("fk_job_task_job_id_job"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_task")),
        sa.UniqueConstraint("job_id", "key", name=op.f("uq_job_task_job_id_key")),
    )


def downgrade() -> None:
    # Drop the tables without dropping their indexes first: MariaDB refuses to drop an index that
    # a foreign key uses.
    op.drop_table("job_task")
    op.drop_table("job")
