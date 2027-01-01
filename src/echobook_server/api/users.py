"""/api/v1/users: account management for administrators."""

import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from ..models import User
from ..services import auth
from .deps import AdminUser, Session, http_error, user_out
from .me import apply_profile
from .schemas import NewUserByAdmin, UserOut, UserPatch

router = APIRouter(prefix="/api/v1/users", tags=["users"])


async def _get(session: Session, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such user")
    return user


@router.get("")
async def list_users(_admin: AdminUser, session: Session) -> list[UserOut]:
    users = await session.scalars(select(User).order_by(User.username))
    return [await user_out(session, u) for u in users.all()]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(body: NewUserByAdmin, _admin: AdminUser, session: Session) -> UserOut:
    try:
        user = await auth.create_user(
            session,
            body.username,
            body.password,
            email=body.email,
            display_name=body.display_name,
            is_admin=body.is_admin,
        )
    except auth.AuthError as exc:
        await session.rollback()
        raise http_error(exc) from None
    await session.commit()
    return await user_out(session, user)


@router.get("/{user_id}")
async def get_user(user_id: uuid.UUID, _admin: AdminUser, session: Session) -> UserOut:
    return await user_out(session, await _get(session, user_id))


@router.patch("/{user_id}")
async def update_user(
    user_id: uuid.UUID, body: UserPatch, _admin: AdminUser, session: Session
) -> UserOut:
    """Change a user. Deactivating a user or setting their password signs them out everywhere.
    The last active administrator can't be demoted or deactivated."""
    user = await _get(session, user_id)
    try:
        await apply_profile(session, user, body.display_name, body.email)
        losing_admin = (body.is_admin is False or body.is_active is False) and user.is_admin
        if losing_admin and user.is_active and await auth.active_admin_count(session) <= 1:
            raise auth.Conflict("that would leave the server without an administrator")
        if body.is_admin is not None:
            user.is_admin = body.is_admin
        if body.is_active is not None:
            user.is_active = body.is_active
            if not body.is_active:
                await auth.revoke_all_sessions(session, user.id)
            else:
                auth.record_success(user)  # reactivating also clears a lockout
        if body.password is not None:
            await auth.set_password(session, user, body.password)
    except auth.AuthError as exc:
        await session.rollback()
        raise http_error(exc) from None
    await session.commit()
    return await user_out(session, user)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(user_id: uuid.UUID, admin: AdminUser, session: Session) -> None:
    user = await _get(session, user_id)
    if user.id == admin.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "you can't delete your own account")
    if user.is_admin and user.is_active and await auth.active_admin_count(session) <= 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "that would leave the server without an administrator"
        )
    await session.delete(user)
    await session.commit()
