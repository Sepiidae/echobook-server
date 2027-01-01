"""Backups on the job queue: where they go, the daily schedule, and the `backup` job kind.

The schedule lives in `server_setting['backup.schedule']` (so every replica sees it):

    {"enabled": true, "time": "03:00", "sections": [...], "retention": 7,
     "destination": {"kind": "directory", "path": null}}          # <data dir>/backups
     or {"kind": "storage", "location_id": "<server location>", "prefix": "backups"}

A scheduler in each server process (and `echobook worker`) looks once a minute. When the day's time
(UTC) has passed and today's backup hasn't been queued, it queues one. The claim is a conditional
UPDATE of `server_setting['backup.schedule_state']`, so only one replica queues it. Scheduled
backups are named `...-scheduled.zip`, and only those are pruned to the newest `retention`.
"""

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import opendal
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ..config import Settings
from ..db import utcnow
from ..jobs import JobContext, JobFailed, TaskHandle, default_registry
from ..models import Job, ServerSetting, StorageLocation, User
from ..security.crypto import SecretBox
from ..services import jobs as job_service
from ..storage.backends import operator
from .archive import NAME_PATTERN, BackupError, backup_name, created_at_of, write_backup
from .sections import DEFAULT_SECTIONS, parse_sections

log = logging.getLogger(__name__)

KIND = "backup"
SCHEDULE_SETTING = "backup.schedule"
STATE_SETTING = "backup.schedule_state"
NAME_RE = re.compile(NAME_PATTERN)
CHUNK = 1 << 20

DEFAULT_SCHEDULE: dict[str, Any] = {
    "enabled": True,
    "time": "03:00",
    "sections": sorted(s.value for s in DEFAULT_SECTIONS),
    "retention": 7,
    "destination": {"kind": "directory", "path": None},
}


class DestinationError(BackupError):
    pass


# -- runtime ---------------------------------------------------------------------------------------


@dataclass
class Runtime:
    """What the `backup` job needs from the server: the worker's resources, or what `install`
    set for a worker started without them."""

    settings: Settings
    box: SecretBox


_runtime: Runtime | None = None


def install(settings: Settings, box: SecretBox) -> None:
    global _runtime
    _runtime = Runtime(settings, box)


def runtime(ctx: JobContext | None = None) -> Runtime:
    """The worker's resources when it has them (the app and `echobook worker` pass settings and
    the key box to every job), else what `install` set."""
    if ctx is not None:
        settings, box = ctx.resources.get("settings"), ctx.resources.get("box")
        if isinstance(settings, Settings) and isinstance(box, SecretBox):
            return Runtime(settings, box)
    if _runtime is None:
        raise JobFailed("backups aren't set up in this process")
    return _runtime


# -- destinations ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class BackupFile:
    name: str
    size: int
    created_at: datetime | None
    scheduled: bool


class Destination:
    """A directory on the server or a storage location, through OpenDAL either way."""

    def __init__(self, op: opendal.AsyncOperator, prefix: str, label: str) -> None:
        self.op = op
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.label = label

    async def list(self) -> list[BackupFile]:
        found = []
        try:
            entries = await self.op.list(self.prefix or "/")
        except opendal.exceptions.NotFound:
            return []
        async for entry in entries:
            name = entry.path.rsplit("/", 1)[-1]
            if not NAME_RE.fullmatch(name):
                continue
            meta = await self.op.stat(entry.path)
            found.append(
                BackupFile(
                    name, meta.content_length, created_at_of(name), name.endswith("-scheduled.zip")
                )
            )
        return sorted(found, key=lambda f: f.name, reverse=True)

    def _path(self, name: str) -> str:
        if not NAME_RE.fullmatch(name):
            raise DestinationError("not a backup file name")
        return self.prefix + name

    async def exists(self, name: str) -> bool:
        try:
            await self.op.stat(self._path(name))
        except opendal.exceptions.NotFound:
            return False
        return True

    async def put(self, local: Path, name: str) -> None:
        target = self._path(name)
        writer = await self.op.open(target, "wb")
        try:
            with local.open("rb") as source:
                while chunk := await asyncio.to_thread(source.read, CHUNK):
                    await writer.write(chunk)
        finally:
            await writer.close()

    async def read(self, name: str) -> AsyncIterator[bytes]:
        reader = await self.op.open(self._path(name), "rb")
        try:
            while chunk := await reader.read(CHUNK):
                yield bytes(chunk)
        finally:
            await reader.close()

    async def delete(self, name: str) -> None:
        await self.op.delete(self._path(name))


def local_dir(settings: Settings) -> Path:
    return (settings.data_dir / "backups").resolve()


async def destination(
    session: AsyncSession, settings: Settings, box: SecretBox, config: dict[str, Any]
) -> Destination:
    if config.get("kind") == "storage":
        location = await session.get(StorageLocation, uuid.UUID(str(config["location_id"])))
        if location is None:
            raise DestinationError("the backup storage location no longer exists")
        prefix = str(config.get("prefix") or "backups")
        return Destination(operator(location, box), prefix, f"{location.name}:{prefix}")
    path = Path(config["path"]) if config.get("path") else local_dir(settings)
    path.mkdir(parents=True, exist_ok=True)
    return Destination(opendal.AsyncOperator("fs", root=str(path)), "", str(path))


# -- schedule --------------------------------------------------------------------------------------


async def get_schedule(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(ServerSetting, SCHEDULE_SETTING)
    return {**DEFAULT_SCHEDULE, **(row.value if row else {})}


async def set_schedule(session: AsyncSession, value: dict[str, Any]) -> None:
    """The caller validates and commits."""
    row = await session.get(ServerSetting, SCHEDULE_SETTING)
    if row is None:
        session.add(ServerSetting(key=SCHEDULE_SETTING, value=value))
    else:
        row.value = value


def _due_day(now: datetime, at: str) -> str:
    """The day whose backup should have been queued by `now`."""
    hour, minute = (int(part) for part in at.split(":"))
    today_at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    day = now if now >= today_at else now - timedelta(days=1)
    return day.date().isoformat()


async def first_admin(session: AsyncSession) -> User | None:
    return await session.scalar(
        select(User)
        .where(User.is_admin.is_(True), User.is_active.is_(True))
        .order_by(User.created_at, User.id)
        .limit(1)
    )


async def enqueue_backup(
    session: AsyncSession,
    owner: User | uuid.UUID,
    schedule: dict[str, Any],
    *,
    sections: Sequence[str] | None = None,
    scheduled: bool = False,
) -> Job:
    """Queue a backup with the schedule's destination. The caller commits."""
    chosen = sorted(s.value for s in parse_sections(sections or schedule["sections"]))
    params = {
        "name": backup_name(scheduled=scheduled),
        "sections": chosen,
        "destination": schedule["destination"],
        "retention": schedule["retention"] if scheduled else None,
    }
    return await job_service.enqueue(
        session, KIND, owner, params, message="scheduled backup" if scheduled else "backup"
    )


async def tick(maker: async_sessionmaker[AsyncSession], now: datetime | None = None) -> Job | None:
    """Queue today's backup if it is due and no replica has queued it yet."""
    now = now or utcnow()
    async with maker() as session:
        schedule = await get_schedule(session)
        if not schedule["enabled"]:
            return None
        day = _due_day(now, schedule["time"])
        state = await session.get(ServerSetting, STATE_SETTING)
        if state is None:
            # First look at this schedule: the first backup is at the next scheduled time, not
            # at once when a server starts.
            session.add(ServerSetting(key=STATE_SETTING, value={"last_day": day}))
            with contextlib.suppress(IntegrityError):
                await session.commit()
            return None
        if str(state.value.get("last_day", "")) >= day:
            return None
        owner = await first_admin(session)
        if owner is None:
            return None
        claimed = await session.execute(
            update(ServerSetting)
            .where(ServerSetting.key == STATE_SETTING, ServerSetting.updated_at == state.updated_at)
            .values(value={"last_day": day}, updated_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        assert isinstance(claimed, CursorResult)
        if claimed.rowcount != 1:  # another replica got there first
            await session.rollback()
            return None
        job = await enqueue_backup(session, owner, schedule, scheduled=True)
        await session.commit()
        return job


class Scheduler:
    def __init__(self, maker: async_sessionmaker[AsyncSession], poll_seconds: float) -> None:
        self.maker = maker
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.poll_seconds)
            try:
                await tick(self.maker)
            except Exception:
                log.exception("backup scheduler")


# -- the job ---------------------------------------------------------------------------------------


def _engine(ctx: JobContext) -> AsyncEngine:
    engine = ctx.sessionmaker.kw["bind"]
    assert isinstance(engine, AsyncEngine)
    return engine


@default_registry.handler(KIND, concurrency=1)
async def run_backup(ctx: JobContext) -> dict[str, Any]:
    rt = runtime(ctx)
    name = str(ctx.params["name"])
    if not NAME_RE.fullmatch(name):
        raise JobFailed("not a backup file name")
    sections = parse_sections(ctx.params["sections"])
    retention = ctx.params.get("retention")
    staging = rt.settings.data_dir / "backups" / ".staging"
    local = staging / name
    steps = [("write", "Write the backup"), ("store", "Store it")]
    if retention:
        steps.append(("prune", f"Keep the newest {retention} scheduled backups"))
    await ctx.plan(steps)

    async def dest() -> Destination:
        async with ctx.sessionmaker() as session:
            try:
                return await destination(session, rt.settings, rt.box, ctx.params["destination"])
            except BackupError as exc:
                raise JobFailed(str(exc)) from None

    async def write(task: TaskHandle) -> dict[str, Any]:
        try:
            manifest = await write_backup(_engine(ctx), local, sections, rt.box)
        except BackupError as exc:
            raise JobFailed(str(exc)) from None
        return {
            "rows": sum(t["rows"] for t in manifest["tables"]),
            "sections": manifest["sections"],
        }

    async def store(task: TaskHandle) -> dict[str, Any]:
        target = await dest()
        if local.exists():
            await target.put(local, name)
            size = local.stat().st_size
            local.unlink()
        elif not await target.exists(name):
            raise JobFailed("the backup file was lost before it was stored: retry the job")
        else:
            size = 0
        return {"destination": target.label, "size": size}

    async def prune(task: TaskHandle) -> dict[str, Any]:
        target = await dest()
        scheduled = [f for f in await target.list() if f.scheduled]
        removed = [f.name for f in scheduled[int(retention or 0) :]]
        for old in removed:
            await target.delete(old)
        return {"removed": removed}

    written = await ctx.run_task("write", write)
    stored = await ctx.run_task("store", store)
    result = {"name": name, **(written or {}), **(stored or {})}
    if retention:
        result.update(await ctx.run_task("prune", prune) or {})
    return result
