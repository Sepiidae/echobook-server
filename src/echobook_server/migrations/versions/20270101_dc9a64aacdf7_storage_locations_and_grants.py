"""storage locations and grants

Revision ID: dc9a64aacdf7
Revises: e3a7703f809e
Create Date: 2027-01-01 13:01:07.047511
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "dc9a64aacdf7"
down_revision: str | None = "e3a7703f809e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "storage_location",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("secrets_sealed", sa.Text(), nullable=True),
        sa.Column("owner_user_id", sa.Uuid(), nullable=True),
        sa.Column("owner_org_id", sa.Uuid(), nullable=True),
        sa.Column("quota_bytes", sa.BigInteger(), nullable=True),
        sa.Column("used_bytes", sa.BigInteger(), nullable=False),
        sa.Column("healthy", sa.Boolean(), nullable=False),
        sa.Column("last_checked_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "owner_user_id IS NULL OR owner_org_id IS NULL",
            name=op.f("ck_storage_location_one_owner_at_most"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_org_id"],
            ["organization.id"],
            name=op.f("fk_storage_location_owner_org_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["user_account.id"],
            name=op.f("fk_storage_location_owner_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_storage_location")),
    )
    with op.batch_alter_table("storage_location", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_storage_location_owner_org_id"), ["owner_org_id"], unique=False
        )
        batch_op.create_index(
            batch_op.f("ix_storage_location_owner_user_id"), ["owner_user_id"], unique=False
        )

    op.create_table(
        "storage_grant",
        sa.Column("location_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("quota_bytes", sa.BigInteger(), nullable=True),
        sa.Column("used_bytes", sa.BigInteger(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(CASE WHEN user_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN group_id IS NULL THEN 0 ELSE 1 END) + (CASE WHEN org_id IS NULL THEN 0 ELSE 1 END) = 1",
            name=op.f("ck_storage_grant_one_principal"),
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["user_account.id"],
            name=op.f("fk_storage_grant_granted_by_user_account"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["user_group.id"],
            name=op.f("fk_storage_grant_group_id_user_group"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["location_id"],
            ["storage_location.id"],
            name=op.f("fk_storage_grant_location_id_storage_location"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organization.id"],
            name=op.f("fk_storage_grant_org_id_organization"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_storage_grant_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_storage_grant")),
        sa.UniqueConstraint(
            "location_id", "group_id", name=op.f("uq_storage_grant_location_id_group_id")
        ),
        sa.UniqueConstraint(
            "location_id", "org_id", name=op.f("uq_storage_grant_location_id_org_id")
        ),
        sa.UniqueConstraint(
            "location_id", "user_id", name=op.f("uq_storage_grant_location_id_user_id")
        ),
    )
    with op.batch_alter_table("storage_grant", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_storage_grant_group_id"), ["group_id"], unique=False)
        batch_op.create_index(
            batch_op.f("ix_storage_grant_location_id"), ["location_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_storage_grant_org_id"), ["org_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_storage_grant_user_id"), ["user_id"], unique=False)


def downgrade() -> None:
    # Dropping a table drops its indexes. (MariaDB refuses to drop an index a foreign key uses.)
    op.drop_table("storage_grant")
    op.drop_table("storage_location")
