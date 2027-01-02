"""positions as double precision

MariaDB's FLOAT is single precision (about 7 significant digits), so an audio position such as
9000.125 seconds came back as 9000.12. Reading and listening positions become DOUBLE (PostgreSQL
DOUBLE PRECISION; SQLite REAL, already 8 bytes). Batch mode rebuilds the table on SQLite and
alters the columns in place elsewhere. Values are widened, so no data is lost.

Revision ID: 2839732952c8
Revises: 842ef47930c2
Create Date: 2027-01-01 21:26:05.989055
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2839732952c8"
down_revision: str | None = "842ef47930c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (column, nullable)
COLUMNS = (
    ("percent", False),
    ("audio_seconds", True),
    ("audio_total_seconds", True),
    ("read_fraction", True),
    ("listen_fraction", True),
)


def upgrade() -> None:
    with op.batch_alter_table("reading_progress", schema=None) as batch_op:
        for name, nullable in COLUMNS:
            batch_op.alter_column(
                name, existing_type=sa.Float(), type_=sa.Double(), existing_nullable=nullable
            )


def downgrade() -> None:
    with op.batch_alter_table("reading_progress", schema=None) as batch_op:
        for name, nullable in COLUMNS:
            batch_op.alter_column(
                name, existing_type=sa.Double(), type_=sa.Float(), existing_nullable=nullable
            )
