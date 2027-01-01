"""Workers claim queued jobs and run their handlers.

Claiming is safe with any number of workers and replicas:

1. A claim transaction starts by updating one row, `server_setting['jobs.claim_lock']`. That
   takes its row lock on PostgreSQL and MariaDB (and the write lock on SQLite), so claims happen
   one at a time across the whole server. Claims are short and rare (only when a worker has a free
   slot and there is work), so this costs little, and it makes the per-kind concurrency limits
   exact: nobody else can start a job between counting the running jobs and claiming one.
2. Inside it, the claim is a conditional `UPDATE job ... WHERE id = :id AND (status = 'queued' OR
   (status = 'running' AND lease_expires_at < now))` with a rowcount check, so even without the
   lock a job can't be claimed twice.

A claimed job carries a lease (`worker_id`, `lease_expires_at`). The worker renews it with
heartbeats while the handler runs. If the worker dies, the lease expires and the job is claimable
again; the new run skips the tasks that were finished. A job whose lease expired `max_attempts`
times fails instead, so a job that crashes its worker can't loop forever.
"""

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import utcnow
from ..models import Job, JobControl, JobStatus, ServerSetting
from .context import Cancelled, JobContext, JobFailed, LeaseLost, Paused, WaitForUser
from .registry import Registry, Result

log = logging.getLogger(__name__)

CLAIM_LOCK = "jobs.claim_lock"


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def claimable(now: datetime) -> ColumnElement[bool]:
    return or_(
        Job.status == JobStatus.QUEUED,
        and_(Job.status == JobStatus.RUNNING, Job.lease_expires_at < now),
    )


def new_worker_id() -> str:
    return f"{socket.gethostname()[:80]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Worker:
    def __init__(
        self,
        maker: async_sessionmaker[AsyncSession],
        registry: Registry,
        *,
        slots: int = 2,
        lease_seconds: float = 60,
        poll_seconds: float = 2,
        limits: Mapping[str, int] | None = None,
        worker_id: str | None = None,
    ) -> None:
        if slots < 1:
            raise ValueError("a worker needs at least one slot")
        self.maker = maker
        self.registry = registry
        self.slots = slots
        self.lease = timedelta(seconds=lease_seconds)
        self.poll_seconds = poll_seconds
        self.limits = dict(limits or {})
        self.id = worker_id or new_worker_id()
        self._running: set[asyncio.Task[None]] = set()
        self._wake: asyncio.Event | None = None
        self._stopping = False
        self._loop_task: asyncio.Task[None] | None = None

    # -- claiming ------------------------------------------------------------------------------

    def limit(self, kind: str) -> int:
        if kind in self.limits:
            return self.limits[kind]
        registered = self.registry.get(kind)
        return registered.concurrency if registered else 0

    async def _lock(self, session: AsyncSession) -> None:
        """Take the claim lock (see the module docstring), creating its row the first time."""
        for _ in range(3):
            locked = await session.execute(
                update(ServerSetting)
                .where(ServerSetting.key == CLAIM_LOCK)
                .values(updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            if _rowcount(locked) == 1:
                return
            session.add(ServerSetting(key=CLAIM_LOCK, value={}))
            try:
                await session.commit()
            except IntegrityError:  # another worker created it at the same moment
                await session.rollback()
        raise RuntimeError("could not take the job claim lock")

    async def _sweep(self, session: AsyncSession, now: datetime) -> None:
        """Settle jobs whose worker died: obey a pending cancel or pause, and fail jobs that have
        used up their attempts."""
        expired = and_(Job.status == JobStatus.RUNNING, Job.lease_expires_at < now)
        released = {"worker_id": None, "lease_expires_at": None, "eta_at": None, "control": None}
        for where, values in (
            (
                Job.control == JobControl.CANCEL,
                {"status": JobStatus.CANCELLED, "finished_at": now},
            ),
            (Job.control == JobControl.PAUSE, {"status": JobStatus.PAUSED}),
            (
                Job.attempts >= Job.max_attempts,
                {
                    "status": JobStatus.FAILED,
                    "finished_at": now,
                    "message": "the job stopped its worker too many times",
                },
            ),
        ):
            await session.execute(
                update(Job)
                .where(expired, where)
                .values(**released, **values)
                .execution_options(synchronize_session=False)
            )

    async def claim(self) -> Job | None:
        """Claim the next job this worker can run, or None."""
        kinds = self.registry.names()
        if not kinds:
            return None
        async with self.maker() as session:  # cheap look first, without the lock
            waiting = await session.scalar(
                select(Job.id).where(claimable(utcnow()), Job.kind.in_(kinds)).limit(1)
            )
        if waiting is None:
            return None
        async with self.maker() as session:
            await self._lock(session)
            now = utcnow()
            await self._sweep(session, now)
            running: dict[str, int] = dict(
                (row[0], row[1])
                for row in (
                    await session.execute(
                        select(Job.kind, func.count())
                        .where(
                            Job.status == JobStatus.RUNNING,
                            Job.lease_expires_at >= now,
                            Job.kind.in_(kinds),
                        )
                        .group_by(Job.kind)
                    )
                )
            )
            open_kinds = [kind for kind in kinds if running.get(kind, 0) < self.limit(kind)]
            job_id = None
            if open_kinds:
                job_id = await session.scalar(
                    select(Job.id)
                    .where(claimable(now), Job.kind.in_(open_kinds))
                    .order_by(Job.priority.desc(), Job.created_at, Job.id)
                    .limit(1)
                )
            if job_id is None:
                await session.commit()
                return None
            claimed = await session.execute(
                update(Job)
                .where(Job.id == job_id, claimable(now))
                .values(
                    status=JobStatus.RUNNING,
                    worker_id=self.id,
                    lease_expires_at=now + self.lease,
                    attempts=Job.attempts + 1,
                    started_at=func.coalesce(Job.started_at, now),
                    finished_at=None,
                )
                .execution_options(synchronize_session=False)
            )
            if _rowcount(claimed) != 1:
                await session.rollback()
                return None
            job = await session.scalar(
                select(Job).where(Job.id == job_id).execution_options(populate_existing=True)
            )
            await session.commit()
            return job

    # -- running -------------------------------------------------------------------------------

    async def _finish(self, job_id: uuid.UUID, **values: object) -> None:
        """Record the outcome and release the lease, if this worker still owns the job."""
        values.setdefault("eta_at", None)
        async with self.maker() as session:
            await session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.worker_id == self.id,
                    Job.status == JobStatus.RUNNING,
                )
                .values(worker_id=None, lease_expires_at=None, control=None, **values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()

    async def _heartbeat(self, ctx: JobContext) -> None:
        interval = self.lease.total_seconds() / 3
        while True:
            await asyncio.sleep(interval)
            try:
                async with self.maker() as session:
                    renewed = await session.execute(
                        update(Job)
                        .where(
                            Job.id == ctx.job_id,
                            Job.worker_id == self.id,
                            Job.status == JobStatus.RUNNING,
                        )
                        # Keep updated_at as it is: a heartbeat isn't news for event streams.
                        .values(lease_expires_at=utcnow() + self.lease, updated_at=Job.updated_at)
                        .execution_options(synchronize_session=False)
                    )
                    await session.commit()
            except Exception:  # the database is away for a moment: try again next beat
                log.warning("job %s: heartbeat failed", ctx.job_id, exc_info=True)
                continue
            if _rowcount(renewed) != 1:
                ctx.lost = True
                return

    async def run_job(self, job: Job) -> None:
        """Run a claimed job's handler and record how it ended."""
        ctx = JobContext(self.maker, job, self.id)
        heartbeat = asyncio.create_task(self._heartbeat(ctx))
        try:
            kind = self.registry.get(job.kind)
            if kind is None:
                raise JobFailed(f"this server can't run {job.kind!r} jobs")
            result: Result = await kind.handler(ctx)
            await self._finish(
                job.id, status=JobStatus.DONE, progress=100, result=result, finished_at=utcnow()
            )
        except Cancelled:
            await self._finish(job.id, status=JobStatus.CANCELLED, finished_at=utcnow())
        except Paused:
            await self._finish(job.id, status=JobStatus.PAUSED)
        except WaitForUser as exc:
            await self._finish(job.id, status=JobStatus.WAITING_FOR_USER, message=exc.message)
        except LeaseLost:
            log.warning("job %s: lost its lease; another worker has it", job.id)
        except JobFailed as exc:
            await self._finish(
                job.id, status=JobStatus.FAILED, message=str(exc), finished_at=utcnow()
            )
        except asyncio.CancelledError:
            # The worker is shutting down: give the job back at once, without using up an attempt.
            await asyncio.shield(
                self._finish(job.id, status=JobStatus.QUEUED, attempts=Job.attempts - 1)
            )
            raise
        except Exception as exc:
            log.exception("job %s (%s) failed", job.id, job.kind)
            await self._finish(
                job.id,
                status=JobStatus.FAILED,
                message=f"unexpected error ({type(exc).__name__})",
                finished_at=utcnow(),
            )
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat

    async def run_once(self) -> bool:
        """Claim one job and run it to the end. For tests and tools."""
        job = await self.claim()
        if job is None:
            return False
        await self.run_job(job)
        return True

    # -- the loop ------------------------------------------------------------------------------

    def wake(self) -> None:
        """Look for work now instead of at the next poll (after a resume or retry, say)."""
        if self._wake is not None:
            self._wake.set()

    async def run(self) -> None:
        """Claim and run jobs until stopped."""
        self._wake = asyncio.Event()
        while not self._stopping:
            job = None
            if len(self._running) < self.slots:
                try:
                    job = await self.claim()
                except Exception:
                    log.warning("could not look for jobs", exc_info=True)
            if job is not None:
                task = asyncio.create_task(self.run_job(job))
                self._running.add(task)
                task.add_done_callback(self._done)
                continue
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.poll_seconds)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._running.discard(task)
        self.wake()

    def start(self) -> None:
        self._loop_task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        """Stop claiming, interrupt running handlers and give their jobs back to the queue."""
        self._stopping = True
        self.wake()
        if self._loop_task is not None:
            await self._loop_task
        for task in list(self._running):
            task.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)
