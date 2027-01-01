"""The job queue's workers: lifecycle, progress, tasks, resume after a crash, cancel, pause,
retry and per-kind limits. Runs on every database (see conftest.py)."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echobook_server import migrate
from echobook_server.db import db_now, make_engine, make_sessionmaker, utcnow
from echobook_server.jobs import (
    JobContext,
    JobFailed,
    LeaseLost,
    Paused,
    Registry,
    TaskHandle,
    Worker,
)
from echobook_server.models import Job, JobStatus, JobTask, User
from echobook_server.services import auth, jobs

PASSWORD = "correct horse battery"


class Kit:
    """A migrated database, two users, and a registry whose `steps` handler runs
    `params["n"]` tasks and records which ran. `gates[key]` (if set) holds a task until set."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self.maker = maker
        self.registry = Registry()
        self.ran: list[str] = []
        self.started: dict[str, asyncio.Event] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.seen_progress: list[int] = []
        self.registry.register("steps", self.steps, concurrency=5)
        self.owner: User
        self.other: User
        self.admin: User

    async def steps(self, ctx: JobContext) -> dict[str, Any]:
        n = int(ctx.params["n"])
        fail_at = ctx.params.get("fail_at")
        keys = [f"t{i}" for i in range(n)]
        await ctx.plan([(key, f"Step {key}") for key in keys])
        for key in keys:

            async def step(task: TaskHandle, key: str = key) -> dict[str, Any]:
                self.started.setdefault(key, asyncio.Event()).set()
                async with self.maker() as session:
                    job = await session.get(Job, ctx.job_id)
                    assert job is not None
                    self.seen_progress.append(job.progress)
                if key in self.gates:
                    await self.gates[key].wait()
                if key == fail_at and f"{key}:failed" not in self.ran:
                    self.ran.append(f"{key}:failed")
                    raise JobFailed(f"step {key} broke")
                if key == ctx.params.get("crash_at"):
                    raise RuntimeError("secret details")
                if key == ctx.params.get("wait_at") and not self.ran.count(f"{key}:waited"):
                    self.ran.append(f"{key}:waited")
                    ctx.wait_for_user("please review")
                await task.progress(50, "halfway")
                self.ran.append(key)
                return {"done": key}

            await ctx.run_task(key, step)
        await ctx.progress(message="all done")
        return {"steps": n}

    def worker(self, **kwargs: Any) -> Worker:
        kwargs.setdefault("lease_seconds", 30)
        kwargs.setdefault("poll_seconds", 0.05)
        return Worker(self.maker, self.registry, **kwargs)

    async def enqueue(self, n: int = 3, kind: str = "steps", **params: Any) -> uuid.UUID:
        async with self.maker() as session:
            job = await jobs.enqueue(session, kind, self.owner, {"n": n, **params})
            await session.commit()
            return job.id

    async def job(self, job_id: uuid.UUID) -> Job:
        async with self.maker() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            return job

    async def tasks(self, job_id: uuid.UUID) -> list[JobTask]:
        async with self.maker() as session:
            return list(await jobs.tasks(session, job_id))

    async def control(
        self, action: Callable[..., Awaitable[Job]], job_id: uuid.UUID, *args: Any
    ) -> Job:
        async with self.maker() as session:
            owner = await session.get(User, self.owner.id)
            assert owner is not None
            try:
                return await action(session, owner, job_id, *args)
            finally:
                await session.commit()

    async def db_time(self) -> datetime:
        async with self.maker() as session:
            now = await session.scalar(select(db_now()))
            assert now is not None
            return now

    async def wait_started(self, key: str, run: "asyncio.Task[Any]") -> None:
        """Wait for a task to start, failing at once (not at the timeout) if the run ends first."""
        started = asyncio.create_task(self.started.setdefault(key, asyncio.Event()).wait())
        done, _ = await asyncio.wait({started, run}, return_when=asyncio.FIRST_COMPLETED)
        if started not in done:
            started.cancel()
            raise AssertionError(f"the run ended before {key} started: {run.result()!r}")

    async def expire_lease(self, job_id: uuid.UUID) -> None:
        async with self.maker() as session:
            await session.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(lease_expires_at=utcnow() - timedelta(minutes=1))
            )
            await session.commit()


@asynccontextmanager
async def kit(url: str) -> AsyncIterator[Kit]:
    engine = make_engine(url)
    await migrate.upgrade(engine)
    k = Kit(make_sessionmaker(engine))
    async with k.maker() as session:
        k.owner = await auth.create_user(session, "owner", PASSWORD)
        k.other = await auth.create_user(session, "other", PASSWORD)
        k.admin = await auth.create_user(session, "boss", PASSWORD, is_admin=True)
        await session.commit()
    try:
        yield k
    finally:
        await engine.dispose()


def run(url: str, test: Callable[[Kit], Awaitable[None]]) -> None:
    async def main() -> None:
        async with kit(url) as k:
            await asyncio.wait_for(test(k), 60)

    asyncio.run(main())


def test_lifecycle_progress_and_tasks(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(4)
        job = await k.job(job_id)
        assert job.status == JobStatus.QUEUED and job.progress == 0 and job.started_at is None
        assert await k.worker().run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.DONE
        assert job.progress == 100 and job.result == {"steps": 4} and job.message == "all done"
        assert job.attempts == 0 and job.worker_id is None and job.lease_expires_at is None
        assert job.lease_id is None
        assert job.started_at is not None and job.finished_at is not None
        assert job.eta_at is None
        assert k.ran == ["t0", "t1", "t2", "t3"]
        # Progress follows the share of tasks done.
        assert k.seen_progress == [0, 25, 50, 75]
        tasks = await k.tasks(job_id)
        assert [(t.key, t.label, t.position, t.status) for t in tasks] == [
            (f"t{i}", f"Step t{i}", i, "done") for i in range(4)
        ]
        assert all(t.progress == 100 and t.result == {"done": t.key} for t in tasks)
        assert not await k.worker().run_once()  # nothing left

    run(database_url, test)


def test_progress_estimates_time_left(database_url: str) -> None:
    async def test(k: Kit) -> None:
        async def slow(ctx: JobContext) -> None:
            await asyncio.sleep(0.2)
            await ctx.progress(20, "a fifth")
            async with k.maker() as session:
                job = await session.get(Job, ctx.job_id)
                assert job is not None
                assert job.progress == 20 and job.message == "a fifth"
                assert job.eta_at is not None
                left = (job.eta_at - utcnow()).total_seconds()
                assert 0.3 < left < 5  # about four times the 0.2 s so far
            await ctx.progress(150, eta_seconds=100)
            async with k.maker() as session:
                job = await session.get(Job, ctx.job_id)
                assert job is not None and job.progress == 100 and job.eta_at is not None

        k.registry.register("slow", slow)
        job_id = await k.enqueue(kind="slow")
        assert await k.worker().run_once()
        assert (await k.job(job_id)).status == JobStatus.DONE

    run(database_url, test)


def test_resume_after_crash_through_lease_expiry(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(4)
        k.gates["t2"] = asyncio.Event()
        crashed = k.worker(worker_id="crashed", lease_seconds=60)
        claimed = await crashed.claim()
        assert claimed is not None
        # Run the handler without the worker around it: no heartbeats, and when it "dies" in the
        # middle of t2 nothing gives the job back.
        run = asyncio.create_task(k.steps(JobContext(k.maker, claimed, "crashed")))
        await k.started.setdefault("t2", asyncio.Event()).wait()
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        job = await k.job(job_id)
        assert job.status == JobStatus.RUNNING and job.worker_id == "crashed"

        rescuer = k.worker(worker_id="rescuer")
        assert await rescuer.claim() is None  # the lease still holds
        await k.expire_lease(job_id)
        k.gates.clear()
        k.ran.clear()
        assert await rescuer.run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.DONE and job.attempts == 1  # one run lost
        assert k.ran == ["t2", "t3"]  # t0 and t1 were finished before the crash
        assert [t.status for t in await k.tasks(job_id)] == ["done"] * 4

    run(database_url, test)


def test_a_worker_that_lost_its_lease_cannot_write(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2)
        slow = k.worker(worker_id="slow", lease_seconds=60)
        claimed = await slow.claim()
        assert claimed is not None
        stale = JobContext(k.maker, claimed, "slow")
        await k.expire_lease(job_id)
        fast = k.worker(worker_id="fast")
        taken = await fast.claim()
        assert taken is not None and taken.id == job_id and taken.attempts == 1
        with pytest.raises(LeaseLost):
            await stale.progress(99, "stale")
        with pytest.raises(LeaseLost):
            await stale.checkpoint()
        job = await k.job(job_id)
        assert job.progress == 0 and job.message == "" and job.worker_id == "fast"
        # Finishing from the stale worker changes nothing either.
        await slow._finish(stale, JobStatus.FAILED)
        assert (await k.job(job_id)).status == JobStatus.RUNNING

    run(database_url, test)


def test_a_job_that_keeps_killing_workers_fails(database_url: str) -> None:
    async def test(k: Kit) -> None:
        async with k.maker() as session:
            job = await jobs.enqueue(session, "steps", k.owner, {"n": 1}, max_attempts=2)
            await session.commit()
        worker = k.worker()
        for _ in range(2):
            assert await worker.claim() is not None
            await k.expire_lease(job.id)
        assert await worker.claim() is None
        failed = await k.job(job.id)
        assert failed.status == JobStatus.FAILED and failed.worker_id is None
        assert "too many times" in failed.message

    run(database_url, test)


def test_heartbeats_keep_the_lease(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        k.gates["t0"] = asyncio.Event()
        # Renewed every second: a run only loses this lease if it stalls for two. (A lease of a
        # fraction of a second was lost for real on a slow CI runner, before the first task.)
        first = k.worker(lease_seconds=3)
        run = asyncio.create_task(first.run_once())
        await k.wait_started("t0", run)
        leased_until = (await k.job(job_id)).lease_expires_at
        assert leased_until is not None
        # Wait, by the database's clock, until that lease would have run out.
        while await k.db_time() <= leased_until:
            await asyncio.sleep(0.1)
        job = await k.job(job_id)
        assert job.lease_expires_at is not None and job.lease_expires_at > leased_until
        assert await k.worker().claim() is None
        k.gates["t0"].set()
        assert await run
        assert (await k.job(job_id)).status == JobStatus.DONE

    run(database_url, test)


def test_cancel_running_job_stops_between_tasks(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(3)
        k.gates["t0"] = asyncio.Event()
        run = asyncio.create_task(k.worker().run_once())
        await k.started.setdefault("t0", asyncio.Event()).wait()
        job = await k.control(jobs.cancel, job_id)
        assert job.status == JobStatus.RUNNING and job.control == "cancel"
        k.gates["t0"].set()
        await run
        job = await k.job(job_id)
        assert job.status == JobStatus.CANCELLED and job.finished_at is not None
        assert job.control is None and job.worker_id is None
        assert k.ran == ["t0"]
        assert [t.status for t in await k.tasks(job_id)] == ["done", "pending", "pending"]

    run(database_url, test)


def test_cancel_pause_resume_when_not_running(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        assert (await k.control(jobs.pause, job_id)).status == JobStatus.PAUSED
        assert (await k.control(jobs.pause, job_id)).status == JobStatus.PAUSED  # no change
        assert not await k.worker().run_once()  # paused jobs aren't claimed
        assert (await k.control(jobs.resume, job_id)).status == JobStatus.QUEUED
        assert (await k.control(jobs.resume, job_id)).status == JobStatus.QUEUED  # no change
        cancelled = await k.control(jobs.cancel, job_id)
        assert cancelled.status == JobStatus.CANCELLED and cancelled.finished_at is not None
        assert not await k.worker().run_once()
        for action in (jobs.cancel, jobs.pause, jobs.resume):
            with pytest.raises(auth.Conflict):
                await k.control(action, job_id)
        with pytest.raises(auth.Conflict):
            await k.control(jobs.reorder, job_id, -1)

    run(database_url, test)


def test_pause_running_job_then_resume_it(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(3)
        k.gates["t1"] = asyncio.Event()
        run = asyncio.create_task(k.worker().run_once())
        await k.started.setdefault("t1", asyncio.Event()).wait()
        job = await k.control(jobs.pause, job_id)
        assert job.status == JobStatus.RUNNING and job.control == "pause"
        with pytest.raises(auth.Conflict):
            await k.control(jobs.retry, job_id)
        k.gates["t1"].set()
        await run
        job = await k.job(job_id)
        assert job.status == JobStatus.PAUSED and job.worker_id is None
        assert job.finished_at is None and job.progress == 67
        assert not await k.worker().run_once()
        await k.control(jobs.resume, job_id)
        assert await k.worker().run_once()
        assert (await k.job(job_id)).status == JobStatus.DONE
        assert k.ran == ["t0", "t1", "t2"]

    run(database_url, test)


def test_withdrawn_pause_and_cancel_beats_pause(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2)
        k.gates["t0"] = asyncio.Event()
        run = asyncio.create_task(k.worker().run_once())
        await k.started.setdefault("t0", asyncio.Event()).wait()
        await k.control(jobs.pause, job_id)
        job = await k.control(jobs.resume, job_id)
        assert job.status == JobStatus.RUNNING and job.control is None
        await k.control(jobs.cancel, job_id)
        with pytest.raises(auth.Conflict):
            await k.control(jobs.pause, job_id)
        k.gates["t0"].set()
        await run
        assert (await k.job(job_id)).status == JobStatus.CANCELLED

    run(database_url, test)


def test_retry_resumes_after_the_last_finished_task(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(3, fail_at="t1")
        assert await k.worker().run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.FAILED and job.message == "step t1 broke"
        assert [t.status for t in await k.tasks(job_id)] == ["done", "failed", "pending"]
        with pytest.raises(auth.Conflict):
            await k.control(jobs.resume, job_id)
        job = await k.control(jobs.retry, job_id)
        assert job.status == JobStatus.QUEUED and job.attempts == 0 and job.message == ""
        assert [t.status for t in await k.tasks(job_id)] == ["done", "pending", "pending"]
        with pytest.raises(auth.Conflict):
            await k.control(jobs.retry, job_id)  # only failed or cancelled jobs
        assert await k.worker().run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.DONE and job.attempts == 0
        assert k.ran == ["t0", "t1:failed", "t1", "t2"]

    run(database_url, test)


def test_unexpected_errors_fail_without_leaking_details(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2, crash_at="t1")
        assert await k.worker().run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.FAILED
        assert job.message == "unexpected error (RuntimeError)"
        assert "secret" not in job.message

        unknown = await k.enqueue(kind="steps")
        async with k.maker() as session:
            await session.execute(update(Job).where(Job.id == unknown).values(kind="gone"))
            await session.commit()
        assert not await k.worker().run_once()  # no worker takes a kind it can't run

    run(database_url, test)


def test_wait_for_user_then_resume(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2, wait_at="t1")
        assert await k.worker().run_once()
        job = await k.job(job_id)
        assert job.status == JobStatus.WAITING_FOR_USER and job.message == "please review"
        assert job.worker_id is None
        assert not await k.worker().run_once()
        await k.control(jobs.resume, job_id)
        assert await k.worker().run_once()
        assert (await k.job(job_id)).status == JobStatus.DONE
        assert k.ran == ["t0", "t1:waited", "t1"]

    run(database_url, test)


def test_per_kind_limits_hold_across_workers(database_url: str) -> None:
    async def test(k: Kit) -> None:
        gate = asyncio.Event()

        async def hold(ctx: JobContext) -> None:
            await gate.wait()

        k.registry.register("tts", hold, concurrency=1)
        tts = [await k.enqueue(kind="tts") for _ in range(3)]
        steps = await k.enqueue(1)
        a, b = k.worker(worker_id="a"), k.worker(worker_id="b")
        first = await a.claim()
        assert first is not None and first.id == tts[0]
        # tts is full, on every worker; other kinds still run.
        second = await b.claim()
        assert second is not None and second.id == steps
        assert await a.claim() is None and await b.claim() is None
        # A lease that expired doesn't count against the limit.
        await k.expire_lease(tts[0])
        again = await b.claim()
        assert again is not None and again.id == tts[0] and again.worker_id == "b"
        # The server's settings can raise a kind's limit.
        roomy = k.worker(worker_id="c", limits={"tts": 2})
        third = await roomy.claim()
        assert third is not None and third.id == tts[1]
        assert await roomy.claim() is None

    run(database_url, test)


def test_priority_then_age(database_url: str) -> None:
    async def test(k: Kit) -> None:
        old, mid, new = [await k.enqueue(1) for _ in range(3)]
        async with k.maker() as session:
            admin = await session.get(User, k.admin.id)
            assert admin is not None
            await jobs.reorder(session, admin, new, 10)
            await session.commit()
        await k.control(jobs.reorder, old, -5)
        with pytest.raises(auth.InvalidInput):
            await k.control(jobs.reorder, mid, 1)  # owners may only move jobs back
        worker = k.worker()
        order = [(await worker.claim() or Job()).id for _ in range(3)]
        assert order == [new, mid, old]

    run(database_url, test)


def test_stopping_a_worker_gives_its_jobs_back(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2)
        k.gates["t0"] = asyncio.Event()
        worker = k.worker(slots=2)
        worker.start()
        await k.started.setdefault("t0", asyncio.Event()).wait()
        await worker.stop()
        job = await k.job(job_id)
        assert job.status == JobStatus.QUEUED and job.worker_id is None and job.attempts == 0
        assert [t.status for t in await k.tasks(job_id)] == ["pending", "pending"]
        k.gates.clear()
        assert await k.worker().run_once()
        assert (await k.job(job_id)).status == JobStatus.DONE

    run(database_url, test)


def test_worker_loop_runs_jobs_up_to_its_slots(database_url: str) -> None:
    async def test(k: Kit) -> None:
        ids = [await k.enqueue(1) for _ in range(5)]
        worker = k.worker(slots=2)
        worker.start()
        try:
            for _ in range(200):
                async with k.maker() as session:
                    statuses = set(await session.scalars(select(Job.status).where(Job.id.in_(ids))))
                if statuses == {"done"}:
                    break
                await asyncio.sleep(0.05)
        finally:
            await worker.stop()
        assert statuses == {"done"}

    run(database_url, test)


def test_registry_rejects_duplicates() -> None:
    registry = Registry()

    @registry.handler("x")
    async def handler(ctx: JobContext) -> None:
        pass

    assert registry.names() == ["x"]
    with pytest.raises(ValueError, match="already"):
        registry.register("x", handler)
    with pytest.raises(ValueError, match="at least"):
        registry.register("y", handler, concurrency=0)
    with pytest.raises(ValueError, match="slot"):
        Worker(None, registry, slots=0)  # type: ignore[arg-type]


# -- regressions from review ------------------------------------------------------------------


def test_a_stale_run_cannot_write_after_its_own_worker_reclaims_the_job(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        worker = k.worker()
        first = await worker.claim()
        assert first is not None
        stale = JobContext(k.maker, first, worker.id)
        await k.expire_lease(job_id)  # the database stalled past the lease
        second = await worker.claim()  # same worker, second slot
        assert second is not None and second.id == job_id
        assert second.lease_id != first.lease_id
        fresh = JobContext(k.maker, second, worker.id)
        with pytest.raises(LeaseLost):
            await stale.progress(42, "stale run writing")
        with pytest.raises(LeaseLost):
            await stale.checkpoint()
        await worker._finish(stale, JobStatus.DONE, progress=100)
        job = await k.job(job_id)
        assert job.status == JobStatus.RUNNING and job.progress == 0
        await fresh.progress(10, "the live run")
        assert (await k.job(job_id)).progress == 10

    run(database_url, test)


def test_kind_limit_holds_while_an_expired_run_is_still_running(database_url: str) -> None:
    async def test(k: Kit) -> None:
        async def nothing(ctx: JobContext) -> None:
            pass

        k.registry.register("one", nothing, concurrency=1)
        a = k.worker(worker_id="a", lease_seconds=0.15)
        first = await k.enqueue(kind="one")
        second = await k.enqueue(kind="one")
        claimed = await a.claim()
        assert claimed is not None and claimed.id == first
        ctx = JobContext(k.maker, claimed, a.id)
        await k.expire_lease(first)
        # The heartbeat never renews a lease that has run out: the run is lost.
        await asyncio.wait_for(a._heartbeat(ctx), 5)
        assert ctx.lost
        assert (await k.job(first)).lease_expires_at < utcnow()  # type: ignore[operator]
        async with k.maker() as session:
            await session.execute(update(Job).where(Job.id == second).values(priority=5))
            await session.commit()
        b = k.worker(worker_id="b")
        taken = await b.claim()
        assert taken is not None and taken.id == second
        assert await b.claim() is None
        async with k.maker() as session:
            running = (
                await session.scalars(
                    select(Job.id).where(Job.kind == "one", Job.status == JobStatus.RUNNING)
                )
            ).all()
        assert running == [second]  # the expired run went back to the queue, not on running
        assert (await k.job(first)).status == JobStatus.QUEUED

    run(database_url, test)


@pytest.mark.parametrize("action", ["cancel", "pause"])
def test_shutdown_keeps_a_pending_cancel_or_pause(database_url: str, action: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(2)
        k.gates["t0"] = asyncio.Event()
        worker = k.worker()
        worker.start()
        await k.started.setdefault("t0", asyncio.Event()).wait()
        await k.control(getattr(jobs, action), job_id)
        await worker.stop()
        job = await k.job(job_id)
        expected = JobStatus.CANCELLED if action == "cancel" else JobStatus.PAUSED
        assert job.status == expected and job.control is None and job.lease_id is None
        assert (job.finished_at is not None) == (action == "cancel")
        assert not await k.worker().run_once()

    run(database_url, test)


def test_pausing_and_resuming_does_not_use_up_attempts(database_url: str) -> None:
    async def test(k: Kit) -> None:
        async with k.maker() as session:
            job = await jobs.enqueue(session, "steps", k.owner, {"n": 1}, max_attempts=2)
            await session.commit()
        worker = k.worker()
        for _ in range(4):
            claimed = await worker.claim()
            assert claimed is not None
            ctx = JobContext(k.maker, claimed, worker.id)
            await k.control(jobs.pause, job.id)
            with pytest.raises(Paused):
                await ctx.checkpoint()
            await worker._settle(ctx.job_id, ctx.lease_id)
            assert (await k.job(job.id)).status == JobStatus.PAUSED
            await k.control(jobs.resume, job.id)
        assert (await k.job(job.id)).attempts == 0
        # One lost run counts; it isn't the last straw.
        assert await worker.claim() is not None
        await k.expire_lease(job.id)
        assert await k.worker().run_once()
        done = await k.job(job.id)
        assert done.status == JobStatus.DONE and done.attempts == 1

    run(database_url, test)


@pytest.mark.parametrize(("then", "expected"), [("resume", "queued"), ("cancel", "cancelled")])
def test_a_request_right_after_a_pause_checkpoint_wins(
    database_url: str, then: str, expected: str
) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        worker = k.worker()
        claimed = await worker.claim()
        assert claimed is not None
        ctx = JobContext(k.maker, claimed, worker.id)
        await k.control(jobs.pause, job_id)
        with pytest.raises(Paused):
            await ctx.checkpoint()
        # The user changes their mind before the worker records the pause.
        job = await k.control(getattr(jobs, then), job_id)
        assert job.status == JobStatus.RUNNING
        await worker._settle(ctx.job_id, ctx.lease_id)
        job = await k.job(job_id)
        assert job.status == expected and job.control is None and job.lease_id is None
        if then == "resume":
            assert await k.worker().run_once()
            assert (await k.job(job_id)).status == JobStatus.DONE

    run(database_url, test)


def test_leases_follow_the_database_clock(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import echobook_server.jobs.context as context_module
    import echobook_server.jobs.worker as worker_module

    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        real_now = utcnow()
        # This replica's clock is two hours behind; the next one's is two hours ahead.
        monkeypatch.setattr(worker_module, "utcnow", lambda: real_now - timedelta(hours=2))
        monkeypatch.setattr(context_module, "utcnow", lambda: real_now - timedelta(hours=2))
        claimed = await k.worker(lease_seconds=30).claim()
        assert claimed is not None and claimed.lease_expires_at is not None
        assert abs((claimed.lease_expires_at - real_now).total_seconds() - 30) < 10
        ctx = JobContext(k.maker, claimed, claimed.worker_id or "")
        await ctx.progress(5)  # the lease is good by the database's clock
        monkeypatch.setattr(worker_module, "utcnow", lambda: real_now + timedelta(hours=2))
        assert await k.worker().claim() is None  # not expired, whatever this clock says
        assert (await k.job(job_id)).lease_id == claimed.lease_id

    run(database_url, test)


def test_stopping_before_a_claimed_run_starts_gives_the_job_back(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        worker = k.worker()
        worker._wake = asyncio.Event()
        job = await worker.claim()
        assert job is not None
        # What the loop does after a claim; stop() comes before the task ever runs.
        worker._unstarted[job.id] = job.lease_id
        task = asyncio.create_task(worker.run_job(job))
        worker._running.add(task)
        await worker.stop()
        assert task.cancelled()
        job = await k.job(job_id)
        assert job.status == JobStatus.QUEUED and job.lease_id is None and job.attempts == 0
        assert await k.worker().run_once()

    run(database_url, test)


def test_owners_cannot_raise_a_priority(database_url: str) -> None:
    async def test(k: Kit) -> None:
        job_id = await k.enqueue(1)
        async with k.maker() as session:
            admin = await session.get(User, k.admin.id)
            assert admin is not None
            await jobs.reorder(session, admin, job_id, -50)
            await session.commit()
        with pytest.raises(auth.InvalidInput):
            await k.control(jobs.reorder, job_id, -10)  # undoing the admin's demotion
        assert (await k.job(job_id)).priority == -50
        assert (await k.control(jobs.reorder, job_id, -60)).priority == -60

    run(database_url, test)


def test_event_streams_page_through_every_change(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from echobook_server.api import jobs as jobs_api

    monkeypatch.setattr(jobs_api, "EVENTS_PAGE", 2)

    async def test(k: Kit) -> None:
        ids = {await k.enqueue(1) for _ in range(5)}
        at = utcnow().replace(microsecond=0)
        async with k.maker() as session:
            await session.execute(update(Job).values(updated_at=at))  # all in the same instant
            await session.commit()
        async with k.maker() as session:
            owner = await session.get(User, k.owner.id)
            assert owner is not None
            changes = await jobs_api._changed_since(session, owner, False, at)
        assert [job_id for job_id, _, _ in changes] == sorted(ids)

    run(database_url, test)
