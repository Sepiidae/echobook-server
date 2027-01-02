"""App passwords get their own failed-attempt count and lock on user_account.

Revision ID: 8fcc9c921472
Revises: 17becee38511
Create Date: 2027-01-01 20:06:25.253500
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "8fcc9c921472"
down_revision: str | None = "17becee38511"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("user_account", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("app_failed_logins", sa.Integer(), server_default="0", nullable=False)
        )
        batch_op.add_column(
            sa.Column(
                "app_locked_until", echobook_server.db.UtcDateTime(timezone=True), nullable=True
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("user_account", schema=None) as batch_op:
        batch_op.drop_column("app_locked_until")
        batch_op.drop_column("app_failed_logins")
