"""Audiobook generation settings: text-to-speech providers (admins) and each user's choices
(ARCHITECTURE.md §2.10)."""

import uuid
from typing import Any

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin


class TtsProvider(IdMixin, TimestampMixin, Base):
    """An OpenAI-compatible speech endpoint (`POST {base_url}/audio/speech`). The API key is sealed
    in `api_key_sealed` and never leaves the server: it isn't logged or returned."""

    __tablename__ = "tts_provider"

    name: Mapped[str] = mapped_column(String(128), unique=True)
    base_url: Mapped[str] = mapped_column(String(1024))  # includes the API version: .../v1
    model: Mapped[str] = mapped_column(String(128))
    voices: Mapped[list[Any]] = mapped_column(JSON, default=list)  # names users may pick
    default_voice: Mapped[str] = mapped_column(String(128), default="")
    api_key_sealed: Mapped[str | None] = mapped_column(Text)
    # What the provider charges per million input characters, as decimal text, in whatever
    # currency the admin uses. None: no cost shown (self-hosted, say).
    price_per_million_chars: Mapped[str | None] = mapped_column(String(32))
    max_chunk_chars: Mapped[int] = mapped_column(default=4096)  # the provider's input limit
    max_concurrency: Mapped[int] = mapped_column(default=2)  # requests at once per job
    enabled: Mapped[bool] = mapped_column(default=True)


class TtsPreference(IdMixin, TimestampMixin, Base):
    """A user's defaults for new generations. `provider_id` is only a label (no foreign key, so
    user backups don't depend on settings): a provider that is gone counts as none."""

    __tablename__ = "tts_preference"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), unique=True
    )
    provider_id: Mapped[uuid.UUID | None]
    voice: Mapped[str] = mapped_column(String(128), default="")
    speed: Mapped[float] = mapped_column(default=1.0)
    read_titles: Mapped[bool] = mapped_column(default=True)


__all__ = ["TtsPreference", "TtsProvider"]
