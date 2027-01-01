"""What a job handler gets: its input, progress reporting, tasks, and checkpoints.

Every write the context makes is guarded by `owned_by`: this run's lease token, status running,
and a lease that hasn't run out by the database's clock, in the same transaction. Once the lease
has run out, the guard matches nothing and the handler is stopped with LeaseLost, so it can't
overwrite the work of the run that takes over (even on the same worker).
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, NoReturn

from sqlalchemy import ColumnElement, and_, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import db_now, utcnow
from ..models import Job, JobControl, JobStatus, JobTask, TaskStatus
from .registry import Result


class JobInterrupted(Exception):
    """Raised at a checkpoint to stop the handler. Handlers let it propagate."""


class Cancelled(JobInterrupted):
    pass


class Paused(JobInterrupted):
    pass


class LeaseLost(JobInterrupted):
    """Another worker owns the job now (this one stalled past its lease)."""


class WaitForUser(Exception):
    """Raise to park the job until the user acts and resumes it."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class JobFailed(Exception):
    """Raise to fail the job with a message the user will see. Other exceptions fail it with a
    generic message (their text may hold details not meant for users) and are logged."""


def owned_by(job_id: uuid.UUID, lease_id: str | None) -> ColumnElement[bool]:
    """The job is still this run's: same claim, still running, lease not yet run out."""
    return and_(
        Job.id == job_id,
        Job.lease_id == lease_id,
        Job.status == JobStatus.RUNNING,
        Job.lease_expires_at >= db_now(),
    )


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def _percent(value: float) -> int:
    return max(0, min(100, round(value)))


class TaskHandle:
    def __init__(self, ctx: "JobContext", task_id: uuid.UUID, key: str) -> None:
        self._ctx = ctx
        self.id = task_id
        self.key = key

    async def progress(self, percent: float, message: str | None = None) -> None:
        values: dict[str, Any] = {"progress": _percent(percent)}
        if message is not None:
            values["message"] = message
        async with self._ctx.owned() as session:
            await session.execute(
                update(JobTask)
                .where(JobTask.id == self.id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )


class JobContext:
    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        job: Job,
        worker_id: str,
        resources: Mapping[str, Any] | None = None,
    ) -> None:
        self.sessionmaker = maker
        # What the server gives handlers (settings, the secret box), by name.
        self.resources: Mapping[str, Any] = resources or {}
        self.job_id = job.id
        self.kind = job.kind
        self.params: dict[str, Any] = dict(job.params or {})
        self.owner_user_id = job.owner_user_id
        self.repo_id = job.repo_id
        self.attempt = job.attempts
        self.worker_id = worker_id
        self.lease_id = job.lease_id
        # Progress when this run started, to estimate the time left from this run's pace.
        self._start_progress = job.progress
        self._run_started = utcnow()
        # Once the handler has planned its tasks, job progress follows the share of them done.
        self.auto_progress = False
        self.lost = False

    def _guard(self) -> Any:
        return update(Job).where(owned_by(self.job_id, self.lease_id))

    @asynccontextmanager
    async def owned(self) -> AsyncIterator[AsyncSession]:
        """A transaction that only commits while this worker still owns the job. It also marks
        the job as changed, so event streams pick the change up."""
        async with self.sessionmaker() as session:
            await self._touch(session)
            yield session
            await session.commit()

    async def _touch(self, session: AsyncSession, **values: Any) -> None:
        result = await session.execute(
            self._guard()
            .values(updated_at=db_now(), **values)
            .execution_options(synchronize_session=False)
        )
        if _rowcount(result) != 1:
            self.lost = True
            raise LeaseLost()

    def _eta(self, percent: int, now: datetime) -> datetime | None:
        done = percent - self._start_progress
        if done <= 0 or percent >= 100:
            return None
        elapsed = (now - self._run_started).total_seconds()
        return now + timedelta(seconds=elapsed * (100 - percent) / done)

    async def progress(
        self,
        percent: float | None = None,
        message: str | None = None,
        eta_seconds: float | None = None,
    ) -> None:
        """Report progress (0 to 100), a status message and, optionally, the seconds left. Without
        `eta_seconds` the time left is estimated from this run's pace."""
        now = utcnow()
        values: dict[str, Any] = {}
        if percent is not None:
            values["progress"] = _percent(percent)
            values["eta_at"] = (
                now + timedelta(seconds=eta_seconds)
                if eta_seconds is not None
                else self._eta(values["progress"], now)
            )
        elif eta_seconds is not None:
            values["eta_at"] = now + timedelta(seconds=eta_seconds)
        if message is not None:
            values["message"] = message
        async with self.sessionmaker() as session:
            await self._touch(session, **values)
            await session.commit()

    async def checkpoint(self) -> None:
        """Stop here if the user cancelled or paused the job, or the lease was lost. Called
        before every task; call it in long loops too."""
        if self.lost:
            raise LeaseLost()
        async with self.sessionmaker() as session:
            row = (
                await session.execute(
                    select(Job.control).where(owned_by(self.job_id, self.lease_id))
                )
            ).one_or_none()
        if row is None:
            self.lost = True
            raise LeaseLost()
        if row.control == JobControl.CANCEL:
            raise Cancelled()
        if row.control == JobControl.PAUSE:
            raise Paused()

    def wait_for_user(self, message: str) -> NoReturn:
        """Park the job until the user resumes it (after a review, say)."""
        raise WaitForUser(message)

    async def plan(self, steps: Sequence[tuple[str, str]]) -> None:
        """Declare the job's tasks up front as (key, label), so users see what's ahead. Tasks
        that already exist (from an earlier run) are kept as they are. From then on, the job's
        progress follows the share of tasks done (unless `auto_progress` is set to False)."""
        self.auto_progress = True
        async with self.owned() as session:
            existing = set(
                await session.scalars(select(JobTask.key).where(JobTask.job_id == self.job_id))
            )
            position = await self._next_position(session)
            for key, label in steps:
                if key in existing:
                    continue
                existing.add(key)
                session.add(JobTask(job_id=self.job_id, key=key, label=label, position=position))
                position += 1

    async def _next_position(self, session: AsyncSession) -> int:
        last = await session.scalar(
            select(func.max(JobTask.position)).where(JobTask.job_id == self.job_id)
        )
        return 0 if last is None else last + 1

    async def run_task(
        self,
        key: str,
        step: Callable[[TaskHandle], Awaitable[Result]],
        label: str = "",
    ) -> Result:
        """Run one step of the job, or return its stored result if an earlier run finished it.
        Checks for cancel and pause first."""
        async with self.sessionmaker() as session:
            task = await session.scalar(
                select(JobTask).where(JobTask.job_id == self.job_id, JobTask.key == key)
            )
        if task is not None and task.status == TaskStatus.DONE:
            return task.result
        await self.checkpoint()
        now = utcnow()
        async with self.owned() as session:
            if task is None:
                task = JobTask(
                    job_id=self.job_id,
                    key=key,
                    label=label,
                    position=await self._next_position(session),
                )
                session.add(task)
                await session.flush()
            await session.execute(
                update(JobTask)
                .where(JobTask.id == task.id)
                .values(status=TaskStatus.RUNNING, progress=0, message="", started_at=now)
                .execution_options(synchronize_session=False)
            )
        handle = TaskHandle(self, task.id, key)
        try:
            result = await step(handle)
        except LeaseLost:
            raise
        except (JobInterrupted, WaitForUser, asyncio.CancelledError):
            # Stopped, not failed: the task runs again when the job does.
            with contextlib.suppress(LeaseLost):
                await self._set_task(task.id, status=TaskStatus.PENDING)
            raise
        except BaseException as exc:
            if not self.lost:
                message = str(exc) if isinstance(exc, JobFailed) else ""
                with contextlib.suppress(LeaseLost):
                    await self._set_task(
                        task.id, status=TaskStatus.FAILED, message=message, finished_at=utcnow()
                    )
            raise
        await self._set_task(
            task.id,
            status=TaskStatus.DONE,
            progress=100,
            result=result,
            finished_at=utcnow(),
            _job_progress=self.auto_progress,
        )
        return result

    async def _set_task(
        self, task_id: uuid.UUID, *, _job_progress: bool = False, **values: Any
    ) -> None:
        async with self.sessionmaker() as session:
            await session.execute(
                update(JobTask)
                .where(JobTask.id == task_id)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            job_values: dict[str, Any] = {}
            if _job_progress:
                counts: dict[str, int] = dict(
                    (row[0], row[1])
                    for row in (
                        await session.execute(
                            select(JobTask.status, func.count())
                            .where(JobTask.job_id == self.job_id)
                            .group_by(JobTask.status)
                        )
                    )
                )
                total = sum(counts.values())
                if total:
                    percent = _percent(100 * counts.get(TaskStatus.DONE, 0) / total)
                    job_values = {"progress": percent, "eta_at": self._eta(percent, utcnow())}
            await self._touch(session, **job_values)
            await session.commit()
