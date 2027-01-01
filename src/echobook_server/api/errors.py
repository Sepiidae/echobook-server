"""Turn service errors into HTTP errors."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..services import auth, ingest, orgs
from .deps import http_error


@asynccontextmanager
async def service_errors(session: AsyncSession) -> AsyncIterator[None]:
    """Map NotFound to 404, Forbidden to 403 and AuthError to its status, undoing the request's
    changes first."""
    try:
        yield
    except ingest.NoRoom as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from None
    except ingest.EmptyChunk as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    except ingest.OffsetMismatch as exc:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, str(exc), headers={"Upload-Offset": str(exc.received)}
        ) from None
    except orgs.NotFound:
        await session.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found") from None
    except orgs.Forbidden as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    except auth.AuthError as exc:
        await session.rollback()
        raise http_error(exc) from None
