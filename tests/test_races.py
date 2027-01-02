"""Concurrent requests must not beat the one-time and counting rules. Each task below does what
one API request does (check, then commit, also after a failure), all at the same moment. Most
meaningful on PostgreSQL and MariaDB, where CI runs them too."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pyotp
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echobook_server import migrate
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.ingest import staging
from echobook_server.jobs import JobContext, Registry, Worker
from echobook_server.library.metadata import BookMetadata
from echobook_server.models import (
    Book,
    Bookmark,
    BookStatus,
    IngestItem,
    IngestStatus,
    Job,
    JobStatus,
    ReadingProgress,
    StorageKind,
    StorageLocation,
    User,
)
from echobook_server.security.crypto import SecretBox
from echobook_server.security.tokens import TokenIssuer
from echobook_server.services import auth, ingest, jobs, opds, reading, repos, tts
from echobook_server.services.auth import Conflict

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


def test_concurrent_app_password_guesses_all_count(database_url: str) -> None:
    """OPDS apps send Basic on every request: guesses share the sign-in lockout, and neither the
    account password nor a wrong app password gets in."""

    async def run() -> list[str]:
        async with world(database_url) as (maker, _):
            user_id = await _user(maker, "alice")
            async with maker() as session:
                user = await session.get(User, user_id)
                assert user is not None
                _, raw = await opds.create_app_password(session, user, "KOReader")
                await session.commit()

            async def attempt(secret: str) -> str:
                async with maker() as session:
                    try:
                        await opds.authenticate(session, "alice", secret, opds.SCOPE)
                        return "ok"
                    except auth.LockedOut:
                        return "locked"
                    except auth.LoginFailed:
                        return "failed"
                    finally:
                        await session.commit()

            outcomes = await asyncio.gather(
                *(attempt(PASSWORD) for _ in range(3 * auth.MAX_FAILURES))
            )
            return [*outcomes, await attempt(raw)]

    outcomes = asyncio.run(run())
    assert outcomes.count("failed") == auth.MAX_FAILURES
    assert "ok" not in outcomes[:-1]
    assert outcomes[-1] == "locked"  # even the right app password waits out the lock


def test_the_app_password_limit_holds_under_concurrency(database_url: str) -> None:
    async def run() -> tuple[list[str], int]:
        async with world(database_url) as (maker, _):
            user_id = await _user(maker, "alice")
            async with maker() as session:
                user = await session.get(User, user_id)
                assert user is not None
                for n in range(opds.MAX_APP_PASSWORDS - 2):
                    await opds.create_app_password(session, user, f"app {n}")
                await session.commit()

            async def create() -> str:
                async with maker() as session:
                    me = await session.get(User, user_id)
                    assert me is not None
                    try:
                        await opds.create_app_password(session, me, "racer")
                        await session.commit()
                        return "made"
                    except Conflict:
                        await session.rollback()
                        return "full"

            outcomes = await _all(8, create)
            async with maker() as session:
                user = await session.get(User, user_id)
                assert user is not None
                total = len(await opds.list_app_passwords(session, user))
            return outcomes, total

    outcomes, total = asyncio.run(run())
    assert outcomes.count("made") == 2
    assert total == opds.MAX_APP_PASSWORDS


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


def _queue(limit: int) -> Registry:
    async def never_runs(ctx: JobContext) -> None:
        raise AssertionError("these tests only claim")

    registry = Registry()
    registry.register("work", never_runs, concurrency=limit)
    return registry


def test_many_workers_claim_each_job_exactly_once(database_url: str) -> None:
    async def run() -> tuple[list[uuid.UUID], list[uuid.UUID], list[tuple[str, int]]]:
        async with world(database_url) as (maker, _):
            owner = await _user(maker, "alice")
            async with maker() as session:
                for _ in range(12):
                    await jobs.enqueue(session, "work", owner)
                await session.commit()
                queued = list(await session.scalars(select(Job.id)))
            registry = _queue(limit=100)
            workers = [Worker(maker, registry, worker_id=f"w{i}") for i in range(8)]

            async def drain(worker: Worker) -> list[uuid.UUID]:
                claimed = []
                while (job := await worker.claim()) is not None:
                    claimed.append(job.id)
                return claimed

            results = await asyncio.gather(*(drain(w) for w in workers))
            claimed = [job_id for batch in results for job_id in batch]
            async with maker() as session:
                rows = (await session.execute(select(Job.status, Job.attempts))).all()
            return queued, claimed, [(status, attempts) for status, attempts in rows]

    queued, claimed, rows = asyncio.run(run())
    assert sorted(claimed) == sorted(queued)  # every job, each exactly once
    assert rows == [(JobStatus.RUNNING.value, 0)] * 12


def test_concurrent_claims_respect_the_kind_limit(database_url: str) -> None:
    async def run() -> tuple[int, int]:
        async with world(database_url) as (maker, _):
            owner = await _user(maker, "alice")
            async with maker() as session:
                for _ in range(10):
                    await jobs.enqueue(session, "work", owner)
                await session.commit()
            registry = _queue(limit=3)
            workers = [Worker(maker, registry, worker_id=f"w{i}") for i in range(10)]
            claims = await asyncio.gather(*(w.claim() for w in workers for _ in range(2)))
            async with maker() as session:
                running = len(
                    (await session.scalars(select(Job.id).where(Job.status == "running"))).all()
                )
            return sum(job is not None for job in claims), running

    assert asyncio.run(run()) == (3, 3)


def test_cancel_racing_a_claim_is_never_lost(database_url: str) -> None:
    async def run() -> list[tuple[str, str | None]]:
        async with world(database_url) as (maker, _):
            owner_id = await _user(maker, "alice")
            registry = _queue(limit=100)
            outcomes = []
            for i in range(5):
                async with maker() as session:
                    job = await jobs.enqueue(session, "work", owner_id)
                    await session.commit()

                async def cancel(job_id: uuid.UUID = job.id) -> None:
                    async with maker() as session:
                        owner = await session.get(User, owner_id)
                        assert owner is not None
                        await jobs.cancel(session, owner, job_id)
                        await session.commit()

                await asyncio.gather(Worker(maker, registry, worker_id=f"w{i}").claim(), cancel())
                async with maker() as session:
                    row = await session.get(Job, job.id)
                    assert row is not None
                    outcomes.append((row.status, row.control))
            return outcomes

    for outcome in asyncio.run(run()):
        # Cancelled before the claim, or claimed and told to stop at its next checkpoint.
        assert outcome in (("cancelled", None), ("running", "cancel"))


async def _ingest_world(
    maker: async_sessionmaker[AsyncSession], root: Path
) -> tuple[uuid.UUID, uuid.UUID]:
    """A user with a repo on a filesystem location they own. Returns (user id, repo id)."""
    uid = await _user(maker, "alice")
    async with maker() as session:
        user = await session.get(User, uid)
        assert user is not None
        location = StorageLocation(
            name="Shelf", kind=StorageKind.FS, config={"root": str(root)}, owner_user_id=uid
        )
        location.healthy = True
        session.add(location)
        await session.flush()
        repo = await repos.create_repo(session, BOX, user, "Fiction", location.id)
        await session.commit()
        return uid, repo.id


def test_racing_approvers_make_one_book(database_url: str, tmp_path: Path) -> None:
    """Two reviewers approve the same item at once: one wins, the other gets Conflict, and only
    one organise job (so one book) comes of it."""

    async def run() -> tuple[list[str], int, str]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            async with maker() as session:
                item = IngestItem(
                    repo_id=repo_id,
                    uploader_id=uid,
                    status=IngestStatus.NEEDS_REVIEW,
                    name="book.epub",
                    staging_path="x",
                    total_size=10,
                    proposed=BookMetadata(title="A Book").model_dump(mode="json"),
                )
                session.add(item)
                await session.commit()

            async def approve() -> str:
                async with maker() as session:
                    user = await session.get(User, uid)
                    assert user is not None
                    try:
                        await ingest.approve(session, user, item.id)
                        return "approved"
                    except Conflict:
                        return "conflict"
                    finally:
                        await session.commit()

            outcomes = await _all(6, approve)
            async with maker() as session:
                organise_jobs = len(
                    (await session.scalars(select(Job.id).where(Job.kind == ingest.ORGANIZE))).all()
                )
                fresh = await session.get(IngestItem, item.id)
                assert fresh is not None
                return outcomes, organise_jobs, fresh.status

    outcomes, organise_jobs, status = asyncio.run(run())
    assert outcomes.count("approved") == 1 and outcomes.count("conflict") == 5
    assert organise_jobs == 1 and status == "approved"


def test_racing_chunks_at_one_offset_write_once(database_url: str, tmp_path: Path) -> None:
    """A client retrying a chunk while the first try is still in flight: exactly one write
    lands, the other is told where the upload continues, and the bytes are whole."""

    async def run() -> tuple[list[str], bytes, int]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            settings = Settings(data_dir=tmp_path, _env_file=None)  # type: ignore[call-arg]
            async with maker() as session:
                user = await session.get(User, uid)
                assert user is not None
                item = await ingest.create_upload(
                    session, settings, user, repo_id, "a.epub", [("a.epub", 8)]
                )
                await session.commit()

            async def send(data: bytes) -> str:
                async with maker() as session:
                    user = await session.get(User, uid)
                    assert user is not None
                    try:
                        await ingest.write_chunk(session, settings, user, item.id, 0, 0, data)
                        await session.commit()
                        return "written"
                    except ingest.OffsetMismatch:
                        await session.rollback()
                        return "moved on"

            outcomes = await asyncio.gather(*(send(bytes([65 + i]) * 4) for i in range(4)))
            path = staging.file_path(settings.resolved_staging_dir(), item.staging_path, 0)
            async with maker() as session:
                (row,) = await ingest.files_of(session, item.id)
            return list(outcomes), path.read_bytes(), row.received

    outcomes, data, received = asyncio.run(run())
    assert outcomes.count("written") == 1 and received == 4
    assert data in (b"AAAA", b"BBBB", b"CCCC", b"DDDD")


def test_bulk_approval_racing_a_single_review_has_one_winner(
    database_url: str, tmp_path: Path
) -> None:
    """A bulk approval, a single approval and a rejection of the same items at once: each item
    ends with exactly one winner, and an approved item has exactly one organise job."""

    async def run() -> list[tuple[list[str], str, int]]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            settings = Settings(data_dir=tmp_path, _env_file=None)  # type: ignore[call-arg]
            items: list[uuid.UUID] = []
            async with maker() as session:
                for n in range(4):
                    item = IngestItem(
                        repo_id=repo_id,
                        uploader_id=uid,
                        status=IngestStatus.NEEDS_REVIEW,
                        name=f"book{n}.epub",
                        staging_path=f"x{n}",
                        total_size=10,
                        proposed=BookMetadata(title=f"Book {n}").model_dump(mode="json"),
                    )
                    session.add(item)
                    await session.flush()
                    items.append(item.id)
                await session.commit()

            async def as_user(act: Callable[[AsyncSession, User], Awaitable[str]]) -> str:
                async with maker() as session:
                    user = await session.get(User, uid)
                    assert user is not None
                    try:
                        return await act(session, user)
                    except Conflict:
                        return "conflict"
                    finally:
                        await session.commit()

            async def bulk(session: AsyncSession, user: User) -> str:
                (result,) = await ingest.bulk_approve(session, user, [item_id])
                return "approved" if result.outcome == "ok" else result.outcome

            async def single(session: AsyncSession, user: User) -> str:
                await ingest.approve(session, user, item_id)
                return "approved"

            async def reject(session: AsyncSession, user: User) -> str:
                await ingest.reject(session, settings, BOX, user, item_id)
                return "rejected"

            ends = []
            for item_id in items:
                outcomes = await asyncio.gather(
                    as_user(bulk), as_user(single), as_user(reject), as_user(bulk)
                )
                async with maker() as session:
                    fresh = await session.get(IngestItem, item_id)
                    assert fresh is not None
                    organise = len(
                        (
                            await session.scalars(
                                select(Job.id).where(
                                    Job.kind == ingest.ORGANIZE,
                                    Job.params["item_id"].as_string() == str(item_id),
                                )
                            )
                        ).all()
                    )
                    ends.append((list(outcomes), fresh.status, organise))
            return ends

    for outcomes, status, organise in asyncio.run(run()):
        winners = [o for o in outcomes if o != "conflict"]
        assert len(winners) == 1, outcomes
        if winners[0] == "approved":
            assert status == "approved" and organise == 1
        else:
            assert status == "rejected" and organise == 0


async def _book(maker: async_sessionmaker[AsyncSession], repo_id: uuid.UUID) -> uuid.UUID:
    async with maker() as session:
        book = Book(
            repo_id=repo_id, folder="A/B", status="ready", title="A Book", sort_title="a book"
        )
        session.add(book)
        await session.commit()
        return book.id


async def _save(
    maker: async_sessionmaker[AsyncSession],
    uid: uuid.UUID,
    book_id: uuid.UUID,
    percent: float,
    base: Any,
) -> str:
    async with maker() as session:
        user = await session.get(User, uid)
        assert user is not None
        data = reading.ProgressIn(percent=percent, base_updated_at=base)
        try:
            await reading.put_progress(session, user, book_id, data)
            await session.commit()
            return "saved"
        except reading.Stale:
            await session.rollback()
            return "stale"


def test_two_devices_saving_progress_never_lose_the_newer_update(
    database_url: str, tmp_path: Path
) -> None:
    """Devices racing from the same base: exactly one write lands, every other one is told it
    is stale, and what's saved is the winner's. First writes race the same way."""

    async def run() -> tuple[list[str], list[str], set[float], float]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            book_id = await _book(maker, repo_id)
            firsts = await asyncio.gather(
                *(_save(maker, uid, book_id, n / 100, None) for n in range(6))
            )
            async with maker() as session:
                row = await session.scalar(
                    select(ReadingProgress).where(ReadingProgress.book_id == book_id)
                )
                assert row is not None
                base, first_percent = row.updated_at, row.percent
            outcomes = await asyncio.gather(
                *(_save(maker, uid, book_id, 0.5 + n / 100, base) for n in range(6))
            )
            async with maker() as session:
                rows = (
                    await session.scalars(
                        select(ReadingProgress).where(ReadingProgress.book_id == book_id)
                    )
                ).all()
            assert len(rows) == 1
            assert first_percent in {n / 100 for n in range(6)}
            return list(firsts), list(outcomes), {0.5 + n / 100 for n in range(6)}, rows[0].percent

    firsts, outcomes, candidates, saved = asyncio.run(run())
    assert firsts.count("saved") == 1 and firsts.count("stale") == 5
    assert outcomes.count("saved") == 1 and outcomes.count("stale") == 5
    assert saved in candidates


def test_a_bookmark_sent_twice_at_once_is_saved_once(database_url: str, tmp_path: Path) -> None:
    async def run() -> tuple[list[bool], int]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            book_id = await _book(maker, repo_id)
            mark_id = uuid.uuid4()

            async def create() -> bool:
                async with maker() as session:
                    user = await session.get(User, uid)
                    assert user is not None
                    _, created = await reading.create_bookmark(
                        session, user, book_id, reading.BookmarkIn(id=mark_id, note="hi")
                    )
                    await session.commit()
                    return created

            created = await asyncio.gather(*(create() for _ in range(5)))
            async with maker() as session:
                count = len((await session.scalars(select(Bookmark.id))).all())
            return list(created), count

    created, count = asyncio.run(run())
    assert created.count(True) == 1 and count == 1


def test_racing_audiobook_requests_queue_one_job(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several requests to make a book's audiobook at once: one job is queued, the rest get
    Conflict. Each request dawdles between its check and its insert, as a slow one would."""
    check = tts.active_job

    async def slow_check(*args: Any, **kwargs: Any) -> Any:
        found = await check(*args, **kwargs)
        await asyncio.sleep(0.1)
        return found

    monkeypatch.setattr(tts, "active_job", slow_check)

    async def run() -> tuple[list[str], int]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            async with maker() as session:
                book = Book(
                    repo_id=repo_id,
                    folder="A Book",
                    status=BookStatus.READY,
                    title="A Book",
                    sort_title="book",
                )
                session.add(book)
                await session.commit()

            async def start() -> str:
                async with maker() as session:
                    user = await session.get(User, uid)
                    fresh = await session.get(Book, book.id)
                    assert user is not None and fresh is not None
                    try:
                        await tts.enqueue_generation(
                            session, user, fresh, {"book_id": str(book.id)}
                        )
                        return "queued"
                    except Conflict:
                        return "conflict"
                    finally:
                        await session.commit()

            outcomes = await _all(6, start)
            async with maker() as session:
                queued = len(
                    (await session.scalars(select(Job.id).where(Job.kind == tts.JOB_KIND))).all()
                )
            return outcomes, queued

    outcomes, queued = asyncio.run(run())
    assert outcomes.count("queued") == 1 and outcomes.count("conflict") == 5
    assert queued == 1


def test_hiding_and_saving_at_once_leave_a_consistent_row(
    database_url: str, tmp_path: Path
) -> None:
    """A hide racing saves: whichever lands last wins, and the row never says hidden with a
    stamp other than its own (hidden_at is the updated_at of the hide)."""

    async def run() -> list[tuple[Any, Any]]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            book_id = await _book(maker, repo_id)
            assert await _save(maker, uid, book_id, 0.1, None) == "saved"
            states = []
            for n in range(4):
                async with maker() as session:
                    row = await session.scalar(
                        select(ReadingProgress).where(ReadingProgress.book_id == book_id)
                    )
                    assert row is not None
                    base = row.updated_at

                async def hide() -> None:
                    async with maker() as session:
                        user = await session.get(User, uid)
                        assert user is not None
                        await reading.hide_from_continue(session, user, book_id)
                        await session.commit()

                await asyncio.gather(hide(), _save(maker, uid, book_id, 0.2 + n / 10, base), hide())
                async with maker() as session:
                    row = await session.scalar(
                        select(ReadingProgress)
                        .where(ReadingProgress.book_id == book_id)
                        .execution_options(populate_existing=True)
                    )
                    assert row is not None
                    states.append((row.hidden_at, row.updated_at))
            return states

    for hidden_at, updated_at in asyncio.run(run()):
        assert hidden_at is None or hidden_at == updated_at


def test_racing_import_starts_queue_one_job(database_url: str, tmp_path: Path) -> None:
    """Two requests start an import from one connection at once: one job is queued, the other
    request is told one is running."""
    from echobook_server.models import ImportConnection
    from echobook_server.services import imports

    async def run() -> tuple[list[str], int]:
        async with world(database_url) as (maker, _):
            uid, repo_id = await _ingest_world(maker, tmp_path / "shelf")
            async with maker() as session:
                row = ImportConnection(
                    name="ABS",
                    kind="audiobookshelf",
                    owner_user_id=uid,
                    repo_id=repo_id,
                    config={"url": "https://abs.example"},
                    user_map={},
                )
                session.add(row)
                await session.commit()

            async def start() -> str:
                async with maker() as session:
                    user = await session.get(User, uid)
                    assert user is not None
                    try:
                        await imports.start(session, user, row.id)
                        return "started"
                    except Conflict:
                        return "conflict"
                    finally:
                        await session.commit()

            outcomes = await _all(6, start)
            async with maker() as session:
                queued = len(
                    (await session.scalars(select(Job.id).where(Job.kind == imports.SYNC))).all()
                )
            return outcomes, queued

    outcomes, queued = asyncio.run(run())
    assert outcomes.count("started") == 1 and outcomes.count("conflict") == 5
    assert queued == 1
