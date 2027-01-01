"""/api/v1/backups: portable backups, for administrators only.

A backup holds every user's password hash, sessions and sealed secrets, so only administrators can
list, make or download one. Restoring is deliberately not here: it replaces the whole database,
so it is done from the command line (`echobook backup restore`).
"""

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from ..backup import service
from ..backup.archive import BackupError
from ..models import StorageLocation
from .deps import AdminUser, Box, Session
from .jobs import job_out
from .schemas import BackupOut, BackupRequest, BackupSchedule, JobOut

router = APIRouter(prefix="/api/v1/backups", tags=["backups"])

DOWNLOAD_RESPONSE: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "The backup file (a zip). It holds password hashes and sealed secrets.",
        "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
    }
}


async def _destination(request: Request, session: Session, box: Box) -> service.Destination:
    schedule = await service.get_schedule(session)
    try:
        return await service.destination(
            session, request.app.state.settings, box, schedule["destination"]
        )
    except BackupError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


def _schedule_out(value: dict[str, Any]) -> BackupSchedule:
    return BackupSchedule.model_validate(value)


@router.get("")
async def list_backups(
    request: Request, _admin: AdminUser, session: Session, box: Box
) -> list[BackupOut]:
    """Backups in the schedule's destination, newest first."""
    target = await _destination(request, session, box)
    return [
        BackupOut(name=f.name, size=f.size, created_at=f.created_at, scheduled=f.scheduled)
        for f in await target.list()
    ]


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def start_backup(body: BackupRequest, admin: AdminUser, session: Session) -> JobOut:
    """Queue a backup to the schedule's destination. Follow it as a job."""
    schedule = await service.get_schedule(session)
    job = await service.enqueue_backup(session, admin, schedule, sections=body.sections)
    await session.commit()
    return job_out(job)


@router.get("/schedule")
async def get_schedule(_admin: AdminUser, session: Session) -> BackupSchedule:
    return _schedule_out(await service.get_schedule(session))


@router.put("/schedule")
async def set_schedule(body: BackupSchedule, _admin: AdminUser, session: Session) -> BackupSchedule:
    """The daily backup: time (UTC), sections, how many scheduled backups to keep, and where."""
    dest = body.destination
    stored: dict[str, Any]
    if dest.kind == "storage":
        if dest.location_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "a storage destination needs a location_id"
            )
        location = await session.get(StorageLocation, dest.location_id)
        if location is None or location.owner_user_id or location.owner_org_id:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "backups can only go to a server storage location",
            )
        prefix = dest.prefix.strip("/")
        if ".." in prefix.split("/"):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "the prefix can't contain '..'"
            )
        stored = {"kind": "storage", "location_id": str(dest.location_id), "prefix": prefix}
    else:
        if dest.path is not None and not Path(dest.path).is_absolute():
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "the backup directory must be an absolute path",
            )
        stored = {"kind": "directory", "path": dest.path}
    value = {**body.model_dump(exclude={"destination"}), "destination": stored}
    value["sections"] = sorted(set(value["sections"]))
    await service.set_schedule(session, value)
    await session.commit()
    return _schedule_out(value)


@router.get("/{name}", response_class=StreamingResponse, responses=DOWNLOAD_RESPONSE)
async def download_backup(
    name: str, request: Request, _admin: AdminUser, session: Session, box: Box
) -> StreamingResponse:
    if not service.NAME_RE.fullmatch(name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such backup")
    target = await _destination(request, session, box)
    if not await target.exists(name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such backup")
    return StreamingResponse(
        target.read(name),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
