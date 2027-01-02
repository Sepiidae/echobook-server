"""tts_provider (sealed API keys) and tts_preference

Revision ID: 32f274bc4c17
Revises: 5182ad8aa5e7
Create Date: 2027-01-01 19:24:25.400283
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import echobook_server.db

revision: str = "32f274bc4c17"
down_revision: str | None = "5182ad8aa5e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tts_provider",
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("base_url", sa.String(length=1024), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("voices", sa.JSON(), nullable=False),
        sa.Column("default_voice", sa.String(length=128), nullable=False),
        sa.Column("api_key_sealed", sa.Text(), nullable=True),
        sa.Column("price_per_million_chars", sa.String(length=32), nullable=True),
        sa.Column("max_chunk_chars", sa.Integer(), nullable=False),
        sa.Column("max_concurrency", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tts_provider")),
        sa.UniqueConstraint("name", name=op.f("uq_tts_provider_name")),
    )
    op.create_table(
        "tts_preference",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider_id", sa.Uuid(), nullable=True),
        sa.Column("voice", sa.String(length=128), nullable=False),
        sa.Column("speed", sa.Double(), nullable=False),
        sa.Column("read_titles", sa.Boolean(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.Column("updated_at", echobook_server.db.UtcDateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user_account.id"],
            name=op.f("fk_tts_preference_user_id_user_account"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tts_preference")),
        sa.UniqueConstraint("user_id", name=op.f("uq_tts_preference_user_id")),
    )


def downgrade() -> None:
    op.drop_table("tts_preference")
    op.drop_table("tts_provider")
