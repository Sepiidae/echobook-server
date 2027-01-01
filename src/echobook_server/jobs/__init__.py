"""The job queue's runtime: handler registry, handler context and workers (ARCHITECTURE.md §2.8).

A feature adds a kind of job by registering a handler:

    @default_registry.handler("ingest", concurrency=2)
    async def ingest(ctx: JobContext) -> dict[str, Any] | None:
        await ctx.plan([(item, item) for item in ctx.params["items"]])
        for item in ctx.params["items"]:
            await ctx.run_task(item, lambda task: process(item, task))
        return {"items": len(ctx.params["items"])}

and queues jobs with `services.jobs.enqueue`. Each `run_task` is skipped when an earlier run of the
job finished it, which is how a job resumes after a restart; cancel and pause take effect between
tasks (or wherever the handler calls `ctx.checkpoint()`).
"""

from .context import (
    Cancelled,
    JobContext,
    JobFailed,
    JobInterrupted,
    LeaseLost,
    Paused,
    TaskHandle,
    WaitForUser,
)
from .registry import Handler, JobKind, Registry, default_registry
from .worker import Worker

__all__ = [
    "Cancelled",
    "Handler",
    "JobContext",
    "JobFailed",
    "JobInterrupted",
    "JobKind",
    "LeaseLost",
    "Paused",
    "Registry",
    "TaskHandle",
    "WaitForUser",
    "Worker",
    "default_registry",
]
