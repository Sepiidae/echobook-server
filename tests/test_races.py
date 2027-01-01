"""Concurrent requests must not beat the one-time and counting rules. Each task below does what
one API request does (check, then commit, also after a failure), all at the same moment. Most
meaningful on PostgreSQL and MariaDB, where CI runs them too."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pyotp
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echobook_server import migrate
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.models import User
from echobook_server.security.crypto import SecretBox
from echobook_server.security.tokens import TokenIssuer
from echobook_server.services import auth

PASSWORD = "correct horse battery"
BOX = SecretBox(b"k" * 32)


@asynccontextmanager
async def world(url: str) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], TokenIssuer]]:
    engine = make_engine(url)
    await migrate.upgrade(engine)
    maker = make_sessionmaker(engine)
    async with maker() as session:
        issuer = await auth.load_issuer(session, BOX)
    try:
        yield maker, issuer
    finally:
        await engine.dispose()


async def _user(
    maker: async_sessionmaker[AsyncSession], name: str, admin: bool = False
) -> uuid.UUID:
    async with maker() as session:
        user = await auth.create_user(session, name, PASSWORD, is_admin=admin)
        await session.commit()
        return user.id


async def _all(n: int, task: Callable[[], Awaitable[Any]]) -> list[Any]:
    return await asyncio.gather(*(task() for _ in range(n)))


def test_concurrent_wrong_passwords_all_count(database_url: str) -> None:
    async def run() -> list[str]:
        async with world(database_url) as (maker, _):
            await _user(maker, "alice")

            async def attempt() -> str:
                async with maker() as session:
                    try:
                        await auth.authenticate_password(session, "alice", "wrong password!")
                        return "ok"
                    except auth.LockedOut:
                        return "locked"
                    except auth.LoginFailed:
                        return "failed"
                    finally:
                        await session.commit()

            outcomes = await _all(3 * auth.MAX_FAILURES, attempt)
            async with maker() as session:
                right = "locked"
                try:
                    await auth.authenticate_password(session, "alice", PASSWORD)
                    right = "ok"
                except auth.LockedOut:
                    pass
            return [*outcomes, right]

    outcomes = asyncio.run(run())
    assert outcomes.count("failed") == auth.MAX_FAILURES
    assert outcomes[-1] == "locked"  # even the right password waits out the lock


def test_a_refresh_token_works_once_under_concurrency(database_url: str) -> None:
    async def run() -> tuple[int, int]:
        async with world(database_url) as (maker, issuer):
            uid = await _user(maker, "alice")
            async with maker() as session:
                user = await session.get(User, uid)
                assert user is not None
                pair = await auth.issue_session(session, issuer, user)
                await session.commit()

            async def use() -> bool:
                async with maker() as session:
                    try:
                        await auth.rotate_refresh(session, issuer, pair.refresh_token)
                        return True
                    except auth.InvalidRefreshToken:
                        return False
                    finally:
                        await session.commit()

            wins = sum(await _all(8, use))
            async with maker() as session:
                live = len(await auth.active_sessions(session, uid))
            return wins, live

    wins, live = asyncio.run(run())
    assert wins == 1
    assert live == 0  # the reuse revoked the family, including the winner's new token


def _enable_totp(
    maker: async_sessionmaker[AsyncSession], uid: uuid.UUID
) -> Awaitable[tuple[str, list[str]]]:
    async def run() -> tuple[str, list[str]]:
        async with maker() as session:
            user = await session.get(User, uid)
            assert user is not None
            seed, _ = await auth.start_totp(session, BOX, user)
            await session.commit()
        async with maker() as session:
            user = await session.get(User, uid)
            assert user is not None
            codes = await auth.confirm_totp(
                session, BOX, user, pyotp.TOTP(seed).at(time.time() - 30)
            )
            await session.commit()
        return seed, codes

    return run()


@pytest.mark.parametrize("which", ["totp", "recovery"])
def test_a_code_works_once_under_concurrency(database_url: str, which: str) -> None:
    async def run() -> int:
        async with world(database_url) as (maker, _):
            uid = await _user(maker, "alice")
            seed, codes = await _enable_totp(maker, uid)
            code = pyotp.TOTP(seed).now() if which == "totp" else codes[0]

            async def use() -> bool:
                async with maker() as session:
                    user = await auth.checked_user(session, uid)
                    ok = await auth.verify_second_factor(session, BOX, user, code)
                    if ok:
                        auth.record_success(user)
                    await session.commit()
                    return ok

            return sum(await _all(6, use))

    assert asyncio.run(run()) == 1


def test_two_admins_cannot_demote_each_other_at_once(database_url: str) -> None:
    async def run() -> int:
        async with world(database_url) as (maker, _):
            ids = [await _user(maker, "ann", True), await _user(maker, "bob", True)]

            async def demote(target: uuid.UUID) -> bool:
                async with maker() as session:
                    try:
                        await auth.lock_active_admins(session)
                        user = await session.get(User, target)
                        assert user is not None
                        user.is_admin = False
                        await auth.ensure_an_admin_remains(session)
                        await session.commit()
                        return True
                    except auth.Conflict:
                        await session.rollback()
                        return False

            await asyncio.gather(*(demote(i) for i in ids))
            async with maker() as session:
                admins = await session.scalars(select(User.id).where(User.is_admin))
                return len(admins.all())

    assert asyncio.run(run()) == 1


def test_two_owners_cannot_demote_each_other_at_once(database_url: str) -> None:
    from echobook_server.models import OrgMember, OrgRole
    from echobook_server.services import orgs

    async def run() -> int:
        async with world(database_url) as (maker, _):
            ann, bob = await _user(maker, "ann", True), await _user(maker, "bob", True)
            async with maker() as session:
                ann_user = await session.get(User, ann)
                assert ann_user is not None
                org = await orgs.create_org(session, "Family", "family", ann_user)
                session.add(OrgMember(org_id=org.id, user_id=bob, role=OrgRole.OWNER))
                await session.commit()
                org_id = org.id

            async def demote(actor: uuid.UUID, target: uuid.UUID) -> bool:
                async with maker() as session:
                    try:
                        user = await session.get(User, actor)
                        assert user is not None
                        acc = await orgs.access(session, user, org_id)
                        await orgs.set_role(session, acc, target, OrgRole.MEMBER)
                        await session.commit()
                        return True
                    except auth.Conflict:
                        await session.rollback()
                        return False

            await asyncio.gather(demote(ann, bob), demote(bob, ann))
            async with maker() as session:
                owners = await session.scalars(
                    select(OrgMember.id).where(
                        OrgMember.org_id == org_id, OrgMember.role == OrgRole.OWNER
                    )
                )
                return len(owners.all())

    assert asyncio.run(run()) == 1
