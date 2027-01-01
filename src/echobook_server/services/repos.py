"""Repos and sharing. `permission` is the one place that decides who may do what to a repo."""

import contextlib
import re
import string
import uuid
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import uuid7
from ..models import (
    DEFAULT_PATH_TEMPLATE,
    Group,
    GroupMember,
    Organization,
    OrgMember,
    OrgRole,
    Permission,
    Repo,
    RepoShare,
    StorageLocation,
    User,
)
from ..security.crypto import SecretBox
from ..storage import backends
from . import orgs, storage
from .auth import Conflict, InvalidInput, mfa_enabled
from .orgs import Forbidden, NotFound

TEMPLATE_FIELDS = {"author", "author_sort", "series", "series_index", "title", "year", "language"}
NUMBER_FIELDS = {"series_index", "year"}  # the only fields that take a format, such as 02
_NUMBER_SPEC = re.compile(r"0?[1-9]")
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


@dataclass(frozen=True)
class RepoAccess:
    repo: Repo
    permission: Permission

    def at_least(self, needed: Permission) -> bool:
        return self.permission.rank >= needed.rank


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-")
    return slug or "library"


def check_name(name: str) -> str:
    value = name.strip()
    if not value or len(value) > 128:
        raise InvalidInput("the name must be 1 to 128 characters")
    return value


def check_path_template(template: str) -> str:
    """A relative folder pattern such as the default
    `{author_sort}/{series}/{series_index:02} - {title}`. Only the known field names, no
    attribute or index access, no conversions, and a format (a width such as 02) only on the
    number fields."""
    value = template.strip().strip("/")
    if not value or len(value) > 255 or "\\" in value:
        raise InvalidInput("the path template must be 1 to 255 characters, with / between folders")
    names = ", ".join(sorted(TEMPLATE_FIELDS))
    try:
        parsed = list(string.Formatter().parse(value))
    except ValueError as exc:
        raise InvalidInput(f"the path template isn't valid: {exc}") from None
    for literal, field, spec, conversion in parsed:
        if ".." in literal.split("/"):
            raise InvalidInput("the path template can't contain '..'")
        if field is None:
            continue
        if field not in TEMPLATE_FIELDS:
            raise InvalidInput(f"the path template may only use {{{names}}}")
        if conversion is not None:
            raise InvalidInput("the path template can't use conversions such as !r")
        if spec and not (field in NUMBER_FIELDS and _NUMBER_SPEC.fullmatch(spec)):
            raise InvalidInput("only series_index and year take a format, a width such as 02")
    if any(part == "" for part in value.split("/")):
        raise InvalidInput("the path template can't have empty folders (//)")
    return value


def _safe_part(part: str) -> str:
    """One folder name that is safe on every operating system."""
    part = _UNSAFE.sub("_", part).strip().strip(".").strip()
    if _WINDOWS_RESERVED.match(part):
        part = f"_{part}"
    return part[:120].strip()


def render_path(template: str, values: dict[str, str | int | None]) -> str:
    """Fill in a checked template for one book. Values are cleaned first (no separators), each
    folder name is made safe, and folders that come out empty (no series) are left out."""
    clean: dict[str, str | int] = {}
    for field in TEMPLATE_FIELDS:
        raw = values.get(field)
        if field in NUMBER_FIELDS:
            clean[field] = raw if isinstance(raw, int) and raw >= 0 else 0
        else:
            clean[field] = _UNSAFE.sub("_", str(raw or "")).strip()
    parts = [_safe_part(p) for p in check_path_template(template).format(**clean).split("/")]
    parts = [p for p in parts if p]
    return "/".join(parts) or "Unknown"


# -- who may do what ---------------------------------------------------------------------------


async def permission(session: AsyncSession, user: User, repo: Repo) -> Permission | None:
    """The user's permission on a repo, or None.

    - The owner of a personal repo manages it.
    - In an organization's repo, owners and admins manage and members read. If the organization
      requires two-factor sign-in, members without it get nothing.
    - Shares to the user, or to a group they're in, can raise that. The highest wins.
    An organization that requires two-factor sign-in keeps its repos from everyone without it,
    shares included, and its groups' shares count only for members who have it.
    Server administrators get no access to other people's libraries by being administrators."""
    found: list[Permission] = []
    if repo.owner_user_id == user.id:
        return Permission.MANAGE
    has_mfa = await mfa_enabled(session, user)
    if repo.owner_org_id is not None:
        org = await session.get(Organization, repo.owner_org_id)
        if org is not None and org.require_mfa and not has_mfa:
            return None
        role = await session.scalar(
            select(OrgMember.role).where(
                OrgMember.org_id == repo.owner_org_id, OrgMember.user_id == user.id
            )
        )
        if role is not None:
            found.append(Permission.READ if role == OrgRole.MEMBER else Permission.MANAGE)
    my_groups = (
        select(GroupMember.group_id)
        .join(Group, Group.id == GroupMember.group_id)
        .where(GroupMember.user_id == user.id)
    )
    if not has_mfa:
        strict = select(Organization.id).where(Organization.require_mfa)
        my_groups = my_groups.where(Group.org_id.not_in(strict))
    shares = await session.scalars(
        select(RepoShare.permission).where(
            RepoShare.repo_id == repo.id,
            or_(RepoShare.user_id == user.id, RepoShare.group_id.in_(my_groups)),
        )
    )
    found.extend(Permission(p) for p in shares.all())
    return max(found, key=lambda p: p.rank) if found else None


async def access(
    session: AsyncSession, user: User, repo_id: uuid.UUID, needed: Permission = Permission.READ
) -> RepoAccess:
    """The repo if the user may do `needed` to it. Those who can't see it at all get NotFound."""
    repo = await session.get(Repo, repo_id)
    if repo is None:
        raise NotFound()
    perm = await permission(session, user, repo)
    if perm is None:
        raise NotFound()
    result = RepoAccess(repo, perm)
    if not result.at_least(needed):
        raise Forbidden(f"you need {needed} permission on this repo")
    return result


async def visible_repos(session: AsyncSession, user: User) -> list[RepoAccess]:
    my_groups = select(GroupMember.group_id).where(GroupMember.user_id == user.id)
    my_orgs = select(OrgMember.org_id).where(OrgMember.user_id == user.id)
    shared = select(RepoShare.repo_id).where(
        or_(RepoShare.user_id == user.id, RepoShare.group_id.in_(my_groups))
    )
    candidates = await session.scalars(
        select(Repo)
        .where(
            or_(
                Repo.owner_user_id == user.id,
                Repo.owner_org_id.in_(my_orgs),
                Repo.id.in_(shared),
            )
        )
        .order_by(Repo.name)
    )
    result = []
    for repo in candidates.all():
        perm = await permission(session, user, repo)
        if perm is not None:
            result.append(RepoAccess(repo, perm))
    return result


# -- repos -------------------------------------------------------------------------------------


async def create_repo(
    session: AsyncSession,
    box: SecretBox,
    user: User,
    name: str,
    location_id: uuid.UUID,
    org_id: uuid.UUID | None = None,
    description: str = "",
    path_template: str | None = None,
) -> Repo:
    """A new repo on a location the owner has been granted (or owns), with room left on it.
    Organization repos need an organization admin. Call `make_folder` after committing."""
    value = check_name(name)
    template = check_path_template(path_template or DEFAULT_PATH_TEMPLATE)
    if org_id is not None:
        acc = await orgs.access(session, user, org_id)
        if acc.role is None or acc.role.rank < OrgRole.ADMIN.rank:
            raise Forbidden("you need to be an organization admin to add its repos")
        owner_path = f"orgs/{acc.org.id}"
    else:
        owner_path = f"users/{user.id}"
    location = await session.get(StorageLocation, location_id)
    if location is None:
        raise NotFound()
    paying = await storage.grant_for_repo(session, user, location, org_id)  # Forbidden if none
    if not storage.has_room(location, paying, 1):
        raise Forbidden("there's no space left for you on that storage location")
    if not location.healthy:
        raise Conflict("that storage location isn't working: an administrator must check it")
    slug = slugify(value)
    owner_filter = Repo.owner_org_id == org_id if org_id else Repo.owner_user_id == user.id
    if await session.scalar(select(Repo.id).where(owner_filter, Repo.slug == slug)):
        raise Conflict("there is already a repo with that name")
    repo_id = uuid7()
    repo = Repo(
        id=repo_id,
        name=value,
        slug=slug,
        description=description.strip(),
        owner_user_id=None if org_id else user.id,
        owner_org_id=org_id,
        location_id=location.id,
        grant_id=paying.id if paying else None,
        path=f"{owner_path}/{slug}-{repo_id.hex[-8:]}",
        path_template=template,
    )
    session.add(repo)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        if await session.scalar(select(Repo.id).where(owner_filter, Repo.slug == slug)):
            raise Conflict("there is already a repo with that name") from None
        raise Conflict("something changed while the repo was being added: try again") from None
    return repo


async def make_folder(box: SecretBox, location: StorageLocation, repo: Repo) -> None:
    """Create the repo's folder once the repo is committed. If the location is down, the folder
    is made later, when the first file is written."""
    with contextlib.suppress(Exception):
        await backends.operator(location, box).create_dir(repo.path + "/")


async def shares(session: AsyncSession, repo_id: uuid.UUID) -> list[tuple[RepoShare, str]]:
    """Each share with a label: the username or the group name."""
    rows = await session.execute(
        select(RepoShare, User.username, Group.name)
        .outerjoin(User, User.id == RepoShare.user_id)
        .outerjoin(Group, Group.id == RepoShare.group_id)
        .where(RepoShare.repo_id == repo_id)
        .order_by(RepoShare.created_at)
    )
    return [(share, username or group or "") for share, username, group in rows.all()]


async def share(
    session: AsyncSession,
    acting: User,
    repo: Repo,
    permission_: Permission,
    username: str | None = None,
    group_id: uuid.UUID | None = None,
) -> RepoShare:
    """Share with one user (by username) or one group. A group must belong to an organization
    the person sharing is in."""
    if (username is None) == (group_id is None):
        raise InvalidInput("share with exactly one of a username or a group")
    row = RepoShare(repo_id=repo.id, permission=permission_)
    if username is not None:
        target = await session.scalar(select(User).where(User.username == username.strip().lower()))
        if target is None or not target.is_active:
            raise NotFound()
        if target.id == repo.owner_user_id:
            raise Conflict("that's the repo's owner")
        row.user_id = target.id
    else:
        group = await session.get(Group, group_id)
        if group is None:
            raise NotFound()
        acc = await orgs.access(session, acting, group.org_id)  # member, with MFA if required
        if acc.role is None:
            raise NotFound()  # a server admin looking in isn't a member
        row.group_id = group.id
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        raise Conflict("it's already shared with them: change that share instead") from None
    return row


async def get_share(session: AsyncSession, repo_id: uuid.UUID, share_id: uuid.UUID) -> RepoShare:
    row = await session.get(RepoShare, share_id)
    if row is None or row.repo_id != repo_id:
        raise NotFound()
    return row
