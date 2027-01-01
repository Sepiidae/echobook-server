"""repos and shares

Revision ID: f2c075c9c52e
Revises: dc9a64aacdf7
Create Date: 2027-01-01 13:12:31.526475
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "f2c075c9c52e"
down_revision: str | None = "dc9a64aacdf7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "repo",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("owner_org_id", sa.Uuid(), nullable=True),
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column("grant_id", sa.Uuid(), nullable=True),
        sa.Column("path", sa.String(length=255), nullable=False),
        sa.Column("path_template", sa.String(length=255), nullable=False),
        sa.Column("dlna_enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(owner_user_id IS NULL) <> (owner_org_id IS NULL)",
            name=op.f("ck_repo_exactly_one_owner"),
        ),
        sa.ForeignKeyConstraint(
            ["grant_id"],
            ["storage_grant.id"],
            name=op.f("fk_repo_grant_id_storage_grant"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["location_id"],
            ["storage_location.id"],
            name=op.f("fk_repo_location_id_storage_location"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["owner_org_id"],
            ["organization.id"],
            name=op.f("fk_repo_owner_org_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["user_account.id"],
            name=op.f("fk_repo_owner_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repo")),
        sa.UniqueConstraint("owner_org_id", "slug", name=op.f("uq_repo_owner_org_id_slug")),
        sa.UniqueConstraint("owner_user_id", "slug", name=op.f("uq_repo_owner_user_id_slug")),
        sa.UniqueConstraint("path", name=op.f("uq_repo_path")),
    )
    with op.batch_alter_table("repo", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_repo_grant_id"), ["grant_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_repo_location_id"), ["location_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_repo_owner_org_id"), ["owner_org_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_repo_owner_user_id"), ["owner_user_id"], unique=False)

    op.create_table(
        "repo_share",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("permission", sa.String(length=16), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(user_id IS NULL) <> (group_id IS NULL)", name=op.f("ck_repo_share_one_principal")
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["user_group.id"],
            name=op.f("fk_repo_share_group_id_user_group"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repo_id"], ["repo.id"], name=op.f("fk_repo_share_repo_id_repo"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_repo_share_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repo_share")),
        sa.UniqueConstraint("repo_id", "group_id", name=op.f("uq_repo_share_repo_id_group_id")),
        sa.UniqueConstraint("repo_id", "user_id", name=op.f("uq_repo_share_repo_id_user_id")),
    )
    with op.batch_alter_table("repo_share", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_repo_share_group_id"), ["group_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_repo_share_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    # Dropping a table drops its indexes. (MariaDB refuses to drop an index a foreign key uses.)
    op.drop_table("repo_share")
    op.drop_table("repo")
