"""/api/v1/jobs: the job queue. Owners see and control their own jobs, administrators every job.
A job you can't see is a 404, as if it didn't exist."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import db_now
from ..models import Job, JobTask, User
from ..services import jobs
from ..services.orgs import NotFound
from .deps import CurrentUser, Session
from .errors import service_errors
from .schemas import JobDetail, JobOut, JobReorder, JobStatusName, JobTaskOut

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

# job.updated_at comes from the database's clock, so replicas agree on it. But a transaction can
# commit a little after the time it wrote, so streams look again this far back each time.
COMMIT_SLACK_SECONDS = 10.0
KEEPALIVE_SECONDS = 15.0
EVENTS_PAGE = 500
SSE_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Server-Sent Events. `event: job` carries the job as JSON (with its tasks "
        "on a single job's stream); `event: gone` means the job no longer exists or is no "
        "longer yours, and ends the stream.",
        "content": {"text/event-stream": {"schema": {"type": "string"}}},
    }
}


def job_out(job: Job) -> JobOut:
    return JobOut(
        id=job.id,
        kind=job.kind,
        owner_user_id=job.owner_user_id,
        repo_id=job.repo_id,
        status=job.status,  # type: ignore[arg-type]
        requested=job.control,  # type: ignore[arg-type]
        progress=job.progress,
        eta_at=job.eta_at,
        message=job.message,
        priority=job.priority,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


def task_out(task: JobTask) -> JobTaskOut:
    return JobTaskOut(
        id=task.id,
        key=task.key,
        label=task.label,
        position=task.position,
        status=task.status,  # type: ignore[arg-type]
        progress=task.progress,
        message=task.message,
        started_at=task.started_at,
        finished_at=task.finished_at,
    )


async def job_detail(session: AsyncSession, job: Job) -> JobDetail:
    return JobDetail(
        **job_out(job).model_dump(),
        result=job.result,
        tasks=[task_out(task) for task in await jobs.tasks(session, job.id)],
    )


def _forbid_everyone(user: User, everyone: bool) -> None:
    if everyone and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only administrators can see every job")


def _wake_worker(request: Request) -> None:
    worker = request.app.state.worker
    if worker is not None:
        worker.wake()


@router.get("")
async def list_jobs(
    user: CurrentUser,
    session: Session,
    everyone: Annotated[bool, Query(alias="all")] = False,
    status_: Annotated[JobStatusName | None, Query(alias="status")] = None,
    kind: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: uuid.UUID | None = None,
) -> list[JobOut]:
    """Your jobs, newest first (administrators: every user's with `all=true`). For the next page,
    pass the last id you got as `before`."""
    _forbid_everyone(user, everyone)
    rows = await jobs.list_jobs(
        session, user, everyone=everyone, status=status_, kind=kind, limit=limit, before=before
    )
    return [job_out(job) for job in rows]


async def _events(
    request: Request, user_id: uuid.UUID, everyone: bool, job_id: uuid.UUID | None
) -> AsyncIterator[str]:
    """Poll the database and send what changed. Ends when the client goes away, or when the
    user may no longer see what they subscribed to."""
    app = request.app
    maker = app.state.sessionmaker
    poll: float = app.state.settings.job_events_poll_seconds
    app.state.event_streams += 1
    try:
        yield "retry: 3000\n\n"
        seen: dict[uuid.UUID, tuple[str, datetime]] = {}
        event_id = 0
        last_sent = time.monotonic()
        watermark: datetime | None = None
        while not await request.is_disconnected():
            changes: list[tuple[uuid.UUID, datetime, str]] = []
            async with maker() as session:
                user = await session.get(User, user_id)
                if user is None or not user.is_active:
                    yield "event: gone\ndata: {}\n\n"
                    return
                if job_id is not None:
                    try:
                        job = await jobs.get_job(session, user, job_id)
                    except NotFound:
                        yield "event: gone\ndata: {}\n\n"
                        return
                    detail = await job_detail(session, job)
                    changes.append((job.id, job.updated_at, detail.model_dump_json()))
                else:
                    if watermark is None:  # only changes from now on
                        watermark = await session.scalar(select(db_now(-COMMIT_SLACK_SECONDS)))
                    assert watermark is not None
                    changes = await _changed_since(session, user, everyone, watermark)
            for changed_id, updated_at, data in changes:
                if changed_id not in seen or seen[changed_id][0] != data:
                    event_id += 1
                    last_sent = time.monotonic()
                    yield f"event: job\nid: {event_id}\ndata: {data}\n\n"
                seen[changed_id] = (data, updated_at)
            if job_id is None and changes and watermark is not None:
                newest = max(updated_at for _, updated_at, _ in changes)
                watermark = max(watermark, newest - timedelta(seconds=COMMIT_SLACK_SECONDS))
                for old in [key for key, (_, at) in seen.items() if at < watermark]:
                    del seen[old]
            if time.monotonic() - last_sent >= KEEPALIVE_SECONDS:
                last_sent = time.monotonic()
                yield ": keepalive\n\n"
            await asyncio.sleep(poll)
    finally:
        app.state.event_streams -= 1


async def _changed_since(
    session: AsyncSession, user: User, everyone: bool, since: datetime
) -> list[tuple[uuid.UUID, datetime, str]]:
    """Every job the user can see that changed at or after `since`, oldest change first. Pages
    through them with an (updated_at, id) cursor, so a burst of changes is never cut short."""
    changes: list[tuple[uuid.UUID, datetime, str]] = []
    cursor: tuple[datetime, uuid.UUID] = (since, uuid.UUID(int=0))
    while True:
        at, last_id = cursor
        rows = (
            await session.scalars(
                jobs.listing(user, everyone=everyone)
                .where(or_(Job.updated_at > at, and_(Job.updated_at == at, Job.id > last_id)))
                .order_by(Job.updated_at, Job.id)
                .limit(EVENTS_PAGE)
            )
        ).all()
        changes += [(j.id, j.updated_at, job_out(j).model_dump_json()) for j in rows]
        if len(rows) < EVENTS_PAGE:
            return changes
        cursor = (rows[-1].updated_at, rows[-1].id)


def _stream(
    request: Request, user: User, everyone: bool, job_id: uuid.UUID | None
) -> StreamingResponse:
    return StreamingResponse(
        _events(request, user.id, everyone, job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/events", response_class=StreamingResponse, responses=SSE_RESPONSE)
async def all_events(
    request: Request,
    user: CurrentUser,
    session: Session,
    everyone: Annotated[bool, Query(alias="all")] = False,
) -> StreamingResponse:
    """A live stream of changes to your jobs (administrators: every job, with `all=true`). Only
    changes after you connect are sent: read the list first."""
    _forbid_everyone(user, everyone)
    await session.close()  # don't hold a database connection for the life of the stream
    return _stream(request, user, everyone, None)


@router.get("/{job_id}")
async def get_job(job_id: uuid.UUID, user: CurrentUser, session: Session) -> JobDetail:
    async with service_errors(session):
        job = await jobs.get_job(session, user, job_id)
    return await job_detail(session, job)


@router.get("/{job_id}/events", response_class=StreamingResponse, responses=SSE_RESPONSE)
async def job_events(
    job_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> StreamingResponse:
    """A live stream of one job: its current state at once, then every change."""
    async with service_errors(session):
        await jobs.get_job(session, user, job_id)
    await session.close()
    return _stream(request, user, False, job_id)


@router.post("/{job_id}/cancel")
async def cancel_job(job_id: uuid.UUID, user: CurrentUser, session: Session) -> JobDetail:
    """Cancel a job. A running job stops at its next checkpoint (`requested` shows it's coming)."""
    async with service_errors(session):
        job = await jobs.cancel(session, user, job_id)
    await session.commit()
    return await job_detail(session, job)


@router.post("/{job_id}/pause")
async def pause_job(job_id: uuid.UUID, user: CurrentUser, session: Session) -> JobDetail:
    """Hold a queued job, or pause a running one at its next checkpoint."""
    async with service_errors(session):
        job = await jobs.pause(session, user, job_id)
    await session.commit()
    return await job_detail(session, job)


@router.post("/{job_id}/resume")
async def resume_job(
    job_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> JobDetail:
    """Queue a paused or waiting job again (it resumes after its last finished task), or withdraw
    a pause that hasn't happened yet."""
    async with service_errors(session):
        job = await jobs.resume(session, user, job_id)
    await session.commit()
    _wake_worker(request)
    return await job_detail(session, job)


@router.post("/{job_id}/retry")
async def retry_job(
    job_id: uuid.UUID, request: Request, user: CurrentUser, session: Session
) -> JobDetail:
    """Queue a failed or cancelled job again. Tasks that finished aren't done again."""
    async with service_errors(session):
        job = await jobs.retry(session, user, job_id)
    await session.commit()
    _wake_worker(request)
    return await job_detail(session, job)


@router.post("/{job_id}/reorder")
async def reorder_job(
    job_id: uuid.UUID, body: JobReorder, user: CurrentUser, session: Session
) -> JobDetail:
    """Change where a job stands in the queue: higher priority runs first, then the oldest."""
    async with service_errors(session):
        job = await jobs.reorder(session, user, job_id, body.priority)
    await session.commit()
    return await job_detail(session, job)
