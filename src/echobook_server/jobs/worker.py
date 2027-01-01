"""Workers claim queued jobs and run their handlers.

Claiming is safe with any number of workers and replicas:

1. A claim transaction starts by updating one row, `server_setting['jobs.claim_lock']`. That
   takes its row lock on PostgreSQL and MariaDB (and the write lock on SQLite), so claims happen
   one at a time across the whole server. Claims are short and rare (only when a worker has a free
   slot and there is work), so this costs little, and it makes the per-kind concurrency limits
   exact: nobody else can start a job between counting the running jobs and claiming one.
2. Inside it, the claim is a conditional `UPDATE job ... WHERE id = :id AND status = 'queued'`
   with a rowcount check, so even without the lock a job can't be claimed twice.

A claimed job carries a lease: a token new to this claim (`lease_id`) and an expiry, both judged
by the database's clock so replicas' clocks don't matter. The worker renews the lease with
heartbeats, but only while it hasn't run out. Every write the run makes checks the token and the
expiry, so once the lease has run out the run can't write anything, and it stops at its next
checkpoint. Expired jobs go back to the queue at the next claim (the "sweep"), counting one
attempt; the new run skips the tasks that were finished. A job that has lost `max_attempts` runs
this way fails instead, so a job that crashes its worker can't loop forever.
"""

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import ColumnElement, and_, case, func, literal, null, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..db import UtcDateTime, db_now, utcnow
from ..models import Job, JobControl, JobStatus, ServerSetting
from .context import (
    Cancelled,
    JobContext,
    JobFailed,
    LeaseLost,
    Paused,
    WaitForUser,
    owned_by,
)
from .registry import Registry, Result

log = logging.getLogger(__name__)

CLAIM_LOCK = "jobs.claim_lock"
LOST_TOO_OFTEN = "the job stopped its worker too many times"


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def _expired() -> ColumnElement[bool]:
    return and_(Job.status == JobStatus.RUNNING, Job.lease_expires_at < db_now())


def new_worker_id() -> str:
    return f"{socket.gethostname()[:80]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _now() -> Any:
    return literal(utcnow(), UtcDateTime())


# Giving up the lease. `control` goes last: MariaDB evaluates SET from left to right, and the
# CASE expressions before it must see the control the user asked for.
_RELEASED: list[tuple[Any, Any]] = [
    (Job.eta_at, None),
    (Job.worker_id, None),
    (Job.lease_id, None),
    (Job.lease_expires_at, None),
    (Job.control, None),
]


def _settled(otherwise: JobStatus) -> list[tuple[Any, Any]]:
    """A run that stops without finishing obeys a pending cancel or pause; with none pending, the
    job becomes `otherwise`. One atomic UPDATE, so a cancel, pause or resume that arrives while
    the run is stopping is never lost."""
    cancel = Job.control == JobControl.CANCEL
    pause = Job.control == JobControl.PAUSE
    return [
        (
            Job.status,
            case(
                (cancel, JobStatus.CANCELLED.value),
                (pause, JobStatus.PAUSED.value),
                else_=otherwise.value,
            ),
        ),
        (Job.finished_at, case((cancel, _now()), else_=null())),
        *_RELEASED,
    ]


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
        resources: Mapping[str, Any] | None = None,
    ) -> None:
        if slots < 1:
            raise ValueError("a worker needs at least one slot")
        self.maker = maker
        self.registry = registry
        self.slots = slots
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.limits = dict(limits or {})
        self.id = worker_id or new_worker_id()
        self.resources = dict(resources or {})  # handed to every handler as ctx.resources
        self._running: set[asyncio.Task[None]] = set()
        # Claimed jobs whose run hasn't started yet: handed back if the worker stops first.
        self._unstarted: dict[uuid.UUID, str | None] = {}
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

    async def _sweep(self, session: AsyncSession) -> None:
        """Settle runs whose lease ran out (their worker died or stalled): obey a pending cancel
        or pause; otherwise count a lost attempt and queue the job again, or fail it once it has
        lost `max_attempts` runs."""
        cancel = Job.control == JobControl.CANCEL
        pause = Job.control == JobControl.PAUSE
        free = Job.control.is_(None)
        spent = Job.attempts + 1 >= Job.max_attempts
        await session.execute(
            update(Job)
            .where(_expired())
            .ordered_values(
                (
                    Job.status,
                    case(
                        (cancel, JobStatus.CANCELLED.value),
                        (pause, JobStatus.PAUSED.value),
                        (spent, JobStatus.FAILED.value),
                        else_=JobStatus.QUEUED.value,
                    ),
                ),
                (
                    Job.finished_at,
                    case((cancel, _now()), (and_(free, spent), _now()), else_=null()),
                ),
                (Job.message, case((and_(free, spent), LOST_TOO_OFTEN), else_=Job.message)),
                (Job.attempts, case((free, Job.attempts + 1), else_=Job.attempts)),
                *_RELEASED,
            )
            .execution_options(synchronize_session=False)
        )

    async def claim(self) -> Job | None:
        """Claim the next job this worker can run, or None."""
        kinds = self.registry.names()
        if not kinds:
            return None
        async with self.maker() as session:  # cheap look first, without the lock
            waiting = await session.scalar(
                select(Job.id)
                .where(or_(Job.status == JobStatus.QUEUED, _expired()), Job.kind.in_(kinds))
                .limit(1)
            )
        if waiting is None:
            return None
        async with self.maker() as session:
            await self._lock(session)
            await self._sweep(session)
            # Every running job counts, whatever its lease says: a run isn't over until the
            # sweep has settled it.
            running: dict[str, int] = dict(
                (row[0], row[1])
                for row in (
                    await session.execute(
                        select(Job.kind, func.count())
                        .where(Job.status == JobStatus.RUNNING, Job.kind.in_(kinds))
                        .group_by(Job.kind)
                    )
                )
            )
            open_kinds = [kind for kind in kinds if running.get(kind, 0) < self.limit(kind)]
            job_id = None
            if open_kinds:
                job_id = await session.scalar(
                    select(Job.id)
                    .where(Job.status == JobStatus.QUEUED, Job.kind.in_(open_kinds))
                    .order_by(Job.priority.desc(), Job.created_at, Job.id)
                    .limit(1)
                )
            if job_id is None:
                await session.commit()
                return None
            claimed = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.QUEUED)
                .values(
                    status=JobStatus.RUNNING,
                    worker_id=self.id,
                    lease_id=uuid.uuid4().hex,
                    lease_expires_at=db_now(self.lease_seconds),
                    started_at=func.coalesce(Job.started_at, utcnow()),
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

    async def _write(self, job_id: uuid.UUID, lease_id: str | None, values: list[Any]) -> bool:
        """Record how a run ended, if the run still owns the job."""
        async with self.maker() as session:
            result = await session.execute(
                update(Job)
                .where(owned_by(job_id, lease_id))
                .ordered_values(*values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
        return _rowcount(result) == 1

    async def _finish(self, ctx: JobContext, status: JobStatus, **values: Any) -> None:
        ordered = [
            (Job.status, status.value),
            (Job.finished_at, utcnow()),
            *((getattr(Job, name), value) for name, value in values.items()),
            *_RELEASED,
        ]
        await self._write(ctx.job_id, ctx.lease_id, ordered)

    async def _settle(
        self,
        job_id: uuid.UUID,
        lease_id: str | None,
        otherwise: JobStatus = JobStatus.QUEUED,
        message: str | None = None,
    ) -> None:
        values = _settled(otherwise)
        if message is not None:
            values.insert(0, (Job.message, message))
        if await self._write(job_id, lease_id, values):
            self.wake()  # a job that went back to the queue can run again at once

    async def _heartbeat(self, ctx: JobContext) -> None:
        interval = self.lease_seconds / 3
        while True:
            await asyncio.sleep(interval)
            try:
                async with self.maker() as session:
                    # owned_by() includes "the lease hasn't run out": an expired lease is never
                    # renewed. The run is lost then, and the sweep gives the job to another run.
                    renewed = await session.execute(
                        update(Job)
                        .where(owned_by(ctx.job_id, ctx.lease_id))
                        # Keep updated_at as it is: a heartbeat isn't news for event streams.
                        .values(
                            lease_expires_at=db_now(self.lease_seconds),
                            updated_at=Job.updated_at,
                        )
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
        self._unstarted.pop(job.id, None)
        ctx = JobContext(self.maker, job, self.id, self.resources)
        heartbeat = asyncio.create_task(self._heartbeat(ctx))
        try:
            kind = self.registry.get(job.kind)
            if kind is None:
                raise JobFailed(f"this server can't run {job.kind!r} jobs")
            result: Result = await kind.handler(ctx)
            await self._finish(ctx, JobStatus.DONE, progress=100, result=result)
        except (Cancelled, Paused):
            # Whatever the user asks for by the time this lands wins (see _settled).
            await self._settle(ctx.job_id, ctx.lease_id)
        except WaitForUser as exc:
            await self._settle(ctx.job_id, ctx.lease_id, JobStatus.WAITING_FOR_USER, exc.message)
        except LeaseLost:
            log.warning("job %s: lost its lease; another run will have it", job.id)
        except JobFailed as exc:
            await self._finish(ctx, JobStatus.FAILED, message=str(exc))
        except asyncio.CancelledError:
            # The worker is shutting down: give the job back at once (or obey a pending cancel
            # or pause), without counting an attempt.
            await asyncio.shield(self._settle(ctx.job_id, ctx.lease_id))
            raise
        except Exception as exc:
            log.exception("job %s (%s) failed", job.id, job.kind)
            await self._finish(
                ctx, JobStatus.FAILED, message=f"unexpected error ({type(exc).__name__})"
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
                self._unstarted[job.id] = job.lease_id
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
            await self._loop_task  # no more claims after this
        for task in list(self._running):
            task.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)
        # A run cancelled before it started never got to give its job back.
        for job_id, lease_id in list(self._unstarted.items()):
            await self._settle(job_id, lease_id)
        self._unstarted.clear()
