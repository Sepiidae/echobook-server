"""The job queue: long-running work that users can watch and control (ARCHITECTURE.md §2.8)."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base, IdMixin, TimestampMixin, db_now


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_FOR_USER = "waiting_for_user"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


FINISHED = frozenset({JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED})


class JobControl(StrEnum):
    """What a user asked a running job to do. The worker obeys at the next checkpoint."""

    CANCEL = "cancel"
    PAUSE = "pause"


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class Job(IdMixin, TimestampMixin, Base):
    """One piece of long-running work. A worker owns a running job while its lease lasts: it
    renews the lease with heartbeats, and once the lease expires (the worker crashed) any worker
    may claim the job again and resume it from its last finished task."""

    __tablename__ = "job"
    __table_args__ = (
        Index("ix_job_status_kind", "status", "kind"),
        Index("ix_job_updated_at", "updated_at"),  # the event streams look for changes
    )

    # The database's clock, not this replica's, so event streams can follow changes in order.
    updated_at: Mapped[datetime] = mapped_column(default=db_now(), onupdate=db_now())
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - read the new time back on flush

    kind: Mapped[str] = mapped_column(String(64))
    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_account.id", ondelete="CASCADE"), index=True
    )
    repo_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("repo.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(24), default=JobStatus.QUEUED)
    control: Mapped[str | None] = mapped_column(String(16))  # JobControl, while running
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)  # the handler's input
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    progress: Mapped[int] = mapped_column(default=0)  # 0 to 100
    eta_at: Mapped[datetime | None]
    message: Mapped[str] = mapped_column(Text, default="")
    priority: Mapped[int] = mapped_column(default=0)  # higher runs first, then oldest first
    # Runs lost to a worker that died or stalled past its lease. Pausing, resuming and shutting a
    # worker down don't count.
    attempts: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int] = mapped_column(default=3)
    worker_id: Mapped[str | None] = mapped_column(String(128))  # who runs it, for people
    # A new token for each claim. Every write a run makes checks it, so a run that lost its lease
    # can't write even when the same worker has claimed the job again.
    lease_id: Mapped[str | None] = mapped_column(String(32))
    lease_expires_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class JobTask(IdMixin, TimestampMixin, Base):
    """A step of a job (a chapter, a segment, an item), identified within the job by `key`."""

    __tablename__ = "job_task"
    __table_args__ = (UniqueConstraint("job_id", "key"),)

    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("job.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(255), default="")
    position: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(16), default=TaskStatus.PENDING)
    progress: Mapped[int] = mapped_column(default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
