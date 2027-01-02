"""continue shelf: hide and per-medium fractions

Revision ID: 6c35c075d51c
Revises: 32f274bc4c17
Create Date: 2027-01-01 20:09:03.171498
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "6c35c075d51c"
down_revision: str | None = "32f274bc4c17"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("reading_progress", schema=None) as batch_op:
        batch_op.add_column(sa.Column("read_fraction", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("listen_fraction", sa.Float(), nullable=True))
        batch_op.add_column(
            sa.Column("hidden_at", echobook_server.db.UtcDateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("reading_progress", schema=None) as batch_op:
        batch_op.drop_column("hidden_at")
        batch_op.drop_column("listen_fraction")
        batch_op.drop_column("read_fraction")
