"""Request and response bodies for /api/v1. Additive changes only (see AGENTS.md)."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class UserOut(BaseModel):
    id: uuid.UUID
    username: str
    email: str | None
    display_name: str
    is_admin: bool
    is_active: bool
    mfa_enabled: bool
    created_at: datetime


class SetupStatus(BaseModel):
    needs_setup: bool


class NewUser(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)
    email: str | None = Field(default=None, max_length=320)
    display_name: str = Field(default="", max_length=128)


class NewUserByAdmin(NewUser):
    is_admin: bool = False


class UserPatch(BaseModel):
    """Fields an admin may change. Omitted fields stay as they are."""

    display_name: str | None = Field(default=None, max_length=128)
    email: str | None = Field(default=None, max_length=320)
    is_admin: bool | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, max_length=1024)


class ProfilePatch(BaseModel):
    display_name: str | None = Field(default=None, max_length=128)
    email: str | None = Field(default=None, max_length=320)


class LoginRequest(BaseModel):
    username: str = Field(max_length=320)
    password: str = Field(max_length=1024)
    device_name: str = Field(default="", max_length=128)


class MfaRequest(BaseModel):
    mfa_token: str = Field(max_length=4096)
    code: str = Field(max_length=64)
    device_name: str = Field(default="", max_length=128)


class Tokens(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class LoginResult(BaseModel):
    """Either tokens, or `mfa_required` with a ticket for POST /auth/login/mfa."""

    mfa_required: bool = False
    mfa_token: str | None = None
    tokens: Tokens | None = None


class RefreshRequest(BaseModel):
    refresh_token: str = Field(max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)
    device_name: str = Field(default="", max_length=128)


class TotpSetup(BaseModel):
    secret: str
    otpauth_uri: str


class CodeRequest(BaseModel):
    code: str = Field(max_length=64)


class TotpDisable(BaseModel):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=64)


class RecoveryCodes(BaseModel):
    codes: list[str]


class SessionOut(BaseModel):
    id: uuid.UUID  # the session (token family); DELETE it to sign that device out
    device_name: str
    last_refreshed_at: datetime
    expires_at: datetime


class OrgOut(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    require_mfa: bool
    my_role: str | None  # None when a server admin looks at an organization they aren't in
    created_at: datetime


class NewOrg(BaseModel):
    name: str = Field(max_length=128)
    slug: str = Field(max_length=64)


class OrgPatch(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    require_mfa: bool | None = None


class MemberOut(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str
    role: str


class NewMember(BaseModel):
    username: str = Field(max_length=64)
    role: Literal["owner", "admin", "member"] = "member"


class RoleChange(BaseModel):
    role: Literal["owner", "admin", "member"]


class GroupOut(BaseModel):
    id: uuid.UUID
    name: str
    member_count: int


class GroupIn(BaseModel):
    name: str = Field(max_length=128)


class GroupMemberOut(BaseModel):
    user_id: uuid.UUID
    username: str
    display_name: str
