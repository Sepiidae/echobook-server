"""The job queue as users see it: enqueue, list, and control jobs.

Every change of state is one conditional `UPDATE ... WHERE status IN (...)` with a rowcount check,
never read-then-write, so a user's request can't race a worker claiming or finishing the job.
A running job isn't stopped from here: cancel and pause set `control`, and the worker obeys at the
job's next checkpoint (between tasks). The worker is in `echobook_server.jobs`.
"""

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, or_, select, true, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import utcnow
from ..models import FINISHED, Job, JobControl, JobStatus, JobTask, TaskStatus, User
from .auth import Conflict, InvalidInput
from .orgs import NotFound

# Owners may only move their own jobs back (to let their other jobs go first): never ahead of
# other people's, and never above where they are now. Administrators may order the whole queue.
OWNER_PRIORITY = range(-100, 1)
ADMIN_PRIORITY = range(-1000, 1001)
PAUSABLE = (JobStatus.QUEUED,)
RESUMABLE = (JobStatus.PAUSED, JobStatus.WAITING_FOR_USER)
CANCELLABLE_AT_ONCE = (JobStatus.QUEUED, JobStatus.PAUSED, JobStatus.WAITING_FOR_USER)
RETRYABLE = (JobStatus.FAILED, JobStatus.CANCELLED)


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


async def enqueue(
    session: AsyncSession,
    kind: str,
    owner: User | uuid.UUID,
    params: dict[str, Any] | None = None,
    *,
    repo_id: uuid.UUID | None = None,
    priority: int = 0,
    max_attempts: int = 3,
    message: str = "",
) -> Job:
    """Add a job to the queue. The caller commits."""
    owner_id = owner.id if isinstance(owner, User) else owner
    job = Job(
        kind=kind,
        owner_user_id=owner_id,
        repo_id=repo_id,
        params=params or {},
        priority=priority,
        max_attempts=max_attempts,
        message=message,
        status=JobStatus.QUEUED,
    )
    session.add(job)
    await session.flush()
    return job


def visible_to(user: User) -> ColumnElement[bool]:
    """Owners see their own jobs; administrators see every job."""
    return true() if user.is_admin else Job.owner_user_id == user.id


def listing(
    user: User,
    *,
    everyone: bool = False,
    status: str | None = None,
    kind: str | None = None,
) -> Select[Job]:
    query = select(Job)
    if not everyone or not user.is_admin:
        query = query.where(Job.owner_user_id == user.id)
    if status is not None:
        query = query.where(Job.status == status)
    if kind is not None:
        query = query.where(Job.kind == kind)
    return query


async def list_jobs(
    session: AsyncSession,
    user: User,
    *,
    everyone: bool = False,
    status: str | None = None,
    kind: str | None = None,
    limit: int = 100,
    before: uuid.UUID | None = None,
) -> Sequence[Job]:
    """Newest first. Page with `before` (the last id of the previous page)."""
    query = listing(user, everyone=everyone, status=status, kind=kind)
    if before is not None:
        cursor = await session.scalar(select(Job.created_at).where(Job.id == before))
        if cursor is None:
            return []
        query = query.where(
            or_(Job.created_at < cursor, and_(Job.created_at == cursor, Job.id < before))
        )
    query = query.order_by(Job.created_at.desc(), Job.id.desc()).limit(limit)
    return (await session.scalars(query)).all()


async def get_job(session: AsyncSession, user: User, job_id: uuid.UUID) -> Job:
    """The job, freshly read, or NotFound if it doesn't exist or the user can't see it."""
    job = await session.scalar(
        select(Job)
        .where(Job.id == job_id, visible_to(user))
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise NotFound()
    return job


async def tasks(session: AsyncSession, job_id: uuid.UUID) -> Sequence[JobTask]:
    return (
        await session.scalars(
            select(JobTask)
            .where(JobTask.job_id == job_id)
            .order_by(JobTask.position, JobTask.id)
            .execution_options(populate_existing=True)
        )
    ).all()


async def _change(session: AsyncSession, job_id: uuid.UUID, *where: Any, **values: Any) -> bool:
    result = await session.execute(
        update(Job)
        .where(Job.id == job_id, *where)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(result) == 1


def _finished(job: Job) -> Conflict:
    return Conflict(f"the job is {job.status}")


async def cancel(session: AsyncSession, user: User, job_id: uuid.UUID) -> Job:
    """Cancel a job that isn't running at once; ask a running job to stop at its next
    checkpoint."""
    await get_job(session, user, job_id)
    now = utcnow()
    done = await _change(
        session,
        job_id,
        Job.status.in_(CANCELLABLE_AT_ONCE),
        status=JobStatus.CANCELLED,
        control=None,
        eta_at=None,
        finished_at=now,
    )
    if not done:
        done = await _change(
            session, job_id, Job.status == JobStatus.RUNNING, control=JobControl.CANCEL
        )
    job = await get_job(session, user, job_id)
    if not done:
        raise _finished(job)
    return job


async def pause(session: AsyncSession, user: User, job_id: uuid.UUID) -> Job:
    """Hold a queued job; ask a running job to pause at its next checkpoint. Pausing a paused
    job changes nothing."""
    await get_job(session, user, job_id)
    done = await _change(
        session, job_id, Job.status.in_(PAUSABLE), status=JobStatus.PAUSED, eta_at=None
    )
    if not done:
        done = await _change(
            session,
            job_id,
            Job.status == JobStatus.RUNNING,
            Job.control.is_(None),
            control=JobControl.PAUSE,
        )
    job = await get_job(session, user, job_id)
    if not done and not (
        job.status == JobStatus.PAUSED
        or (job.status == JobStatus.RUNNING and job.control == JobControl.PAUSE)
    ):
        raise _finished(job) if job.status in FINISHED else Conflict("a cancel is pending")
    return job


async def resume(session: AsyncSession, user: User, job_id: uuid.UUID) -> Job:
    """Queue a paused (or waiting) job again, or withdraw a pause that hasn't happened yet.
    Resuming a queued or running job changes nothing."""
    await get_job(session, user, job_id)
    done = await _change(
        session, job_id, Job.status.in_(RESUMABLE), status=JobStatus.QUEUED, control=None
    )
    if not done:
        done = await _change(
            session,
            job_id,
            Job.status == JobStatus.RUNNING,
            Job.control == JobControl.PAUSE,
            control=None,
        )
    job = await get_job(session, user, job_id)
    if not done and not (
        job.status == JobStatus.QUEUED or (job.status == JobStatus.RUNNING and job.control is None)
    ):
        raise _finished(job) if job.status in FINISHED else Conflict("a cancel is pending")
    return job


async def retry(session: AsyncSession, user: User, job_id: uuid.UUID) -> Job:
    """Queue a failed or cancelled job again. It resumes after its last finished task."""
    await get_job(session, user, job_id)
    done = await _change(
        session,
        job_id,
        Job.status.in_(RETRYABLE),
        status=JobStatus.QUEUED,
        control=None,
        attempts=0,
        result=None,
        message="",
        finished_at=None,
    )
    job = await get_job(session, user, job_id)
    if not done:
        raise Conflict(f"only failed or cancelled jobs can be retried; this one is {job.status}")
    await session.execute(
        update(JobTask)
        .where(
            JobTask.job_id == job_id,
            JobTask.status.in_((TaskStatus.RUNNING, TaskStatus.FAILED)),
        )
        .values(status=TaskStatus.PENDING, progress=0, message="")
        .execution_options(synchronize_session=False)
    )
    return job


async def reorder(session: AsyncSession, user: User, job_id: uuid.UUID, priority: int) -> Job:
    """Set a job's priority: higher runs first, then the oldest."""
    allowed = ADMIN_PRIORITY if user.is_admin else OWNER_PRIORITY
    if priority not in allowed:
        raise InvalidInput(f"priority must be from {allowed.start} to {allowed.stop - 1}")
    await get_job(session, user, job_id)
    where: list[ColumnElement[bool]] = [Job.status.not_in(FINISHED)]
    if not user.is_admin:  # owners may only move a job back, never undo an admin's demotion
        where.append(Job.priority >= priority)
    done = await _change(session, job_id, *where, priority=priority)
    job = await get_job(session, user, job_id)
    if not done:
        if job.status in FINISHED:
            raise _finished(job)
        raise InvalidInput(f"you can only move this job back: its priority is {job.priority}")
    return job
