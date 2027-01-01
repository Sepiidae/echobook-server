"""Backups on the job queue (the daily schedule and the `backup` kind), the admin API and the
command line."""

import asyncio
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echobook_server import migrate
from echobook_server.app import create_app
from echobook_server.backup import service
from echobook_server.backup.archive import BackupReader
from echobook_server.cli import main
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.jobs import Registry, Worker
from echobook_server.models import Job, JobStatus
from echobook_server.security.crypto import SecretBox
from echobook_server.services import auth

from .backup_fixtures import key, populate
from .helpers import ADMIN, admin_tokens, bearer, login


def _settings(tmp_path: Path, url: str, **extra: object) -> Settings:
    return Settings(data_dir=tmp_path, database_url=url, _env_file=None, **extra)  # type: ignore[call-arg]


async def _wait_done(
    maker: async_sessionmaker[AsyncSession], job_id: uuid.UUID, timeout: float = 60
) -> Job:
    deadline = time.monotonic() + timeout
    while True:
        async with maker() as session:
            job = await session.get(Job, job_id)
            assert job is not None
            if job.status in (JobStatus.DONE, JobStatus.FAILED):
                return job
        assert time.monotonic() < deadline, "the backup job didn't finish"
        await asyncio.sleep(0.05)


def test_scheduled_backup_runs_once_a_day_and_keeps_the_newest(
    database_url: str, tmp_path: Path
) -> None:
    target = tmp_path / "scheduled"

    async def test() -> None:
        engine = make_engine(database_url)
        maker = make_sessionmaker(engine)
        registry = Registry()
        registry.register(service.KIND, service.run_backup)
        service.install(_settings(tmp_path, database_url), key(0))
        worker = Worker(maker, registry, slots=1, poll_seconds=0.05)
        try:
            await migrate.upgrade(engine)
            await populate(engine, key(0))
            async with maker() as session:
                await service.set_schedule(
                    session,
                    {
                        **service.DEFAULT_SCHEDULE,
                        "time": "03:00",
                        "retention": 2,
                        "destination": {"kind": "directory", "path": str(target)},
                    },
                )
                await session.commit()

            # The first look only records the day: no backup the moment a server starts.
            assert await service.tick(maker, datetime(2027, 1, 1, 12, tzinfo=UTC)) is None
            assert await service.tick(maker, datetime(2027, 1, 2, 2, 59, tzinfo=UTC)) is None
            worker.start()
            for day in (2, 3, 4):
                job = await service.tick(maker, datetime(2027, 1, day, 3, 1, tzinfo=UTC))
                assert job is not None
                # Another replica (or a later look the same day) queues nothing.
                assert await service.tick(maker, datetime(2027, 1, day, 9, tzinfo=UTC)) is None
                done = await _wait_done(maker, job.id)
                assert done.status == JobStatus.DONE, done.message
                assert done.result is not None and done.result["rows"] > 0
            files = sorted(target.glob("*-scheduled.zip"))
            assert len(files) == 2  # retention
            with BackupReader(files[-1]) as reader:
                reader.verify()
                assert "jobs" not in reader.manifest["sections"]
            async with maker() as session:
                jobs = (await session.scalars(select(Job).where(Job.kind == "backup"))).all()
            assert len(jobs) == 3

            async with maker() as session:
                schedule = await service.get_schedule(session)
                await service.set_schedule(session, {**schedule, "enabled": False})
                await session.commit()
            assert await service.tick(maker, datetime(2027, 1, 5, 4, tzinfo=UTC)) is None
        finally:
            await worker.stop()
            await engine.dispose()

    asyncio.run(asyncio.wait_for(test(), 120))


def test_admin_api(tmp_path: Path, database_url: str) -> None:
    settings = _settings(tmp_path, database_url, job_poll_seconds=0.05)
    with TestClient(create_app(settings)) as client:
        tokens = admin_tokens(client)
        headers = bearer(tokens)
        schedule = client.get("/api/v1/backups/schedule", headers=headers)
        assert schedule.status_code == 200, schedule.text
        assert schedule.json()["sections"] == ["library", "orgs", "settings", "storage", "users"]
        new = {
            **schedule.json(),
            "time": "04:30",
            "retention": 3,
            "destination": {"kind": "directory", "path": str(tmp_path / "bk")},
        }
        assert client.put("/api/v1/backups/schedule", json=new, headers=headers).status_code == 200
        assert client.get("/api/v1/backups/schedule", headers=headers).json()["time"] == "04:30"
        relative = {**new, "destination": {"kind": "directory", "path": "relative"}}
        response = client.put("/api/v1/backups/schedule", json=relative, headers=headers)
        assert response.status_code == 422
        bad_time = {**new, "time": "25:00"}
        response = client.put("/api/v1/backups/schedule", json=bad_time, headers=headers)
        assert response.status_code == 422

        started = client.post("/api/v1/backups", json={"sections": ["orgs"]}, headers=headers)
        assert started.status_code == 202, started.text
        job_id = started.json()["id"]
        deadline = time.monotonic() + 60
        while (job := client.get(f"/api/v1/jobs/{job_id}", headers=headers).json())[
            "status"
        ] not in ("done", "failed"):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert job["status"] == "done", job

        listed = client.get("/api/v1/backups", headers=headers).json()
        assert len(listed) == 1 and not listed[0]["scheduled"]
        name = listed[0]["name"]
        download = client.get(f"/api/v1/backups/{name}", headers=headers)
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/zip"
        path = tmp_path / "downloaded.zip"
        path.write_bytes(download.content)
        with BackupReader(path) as reader:
            reader.verify()
            assert reader.manifest["sections"] == ["orgs", "users"]
        assert client.get("/api/v1/backups/../secret.key", headers=headers).status_code == 404
        missing = "echobook-backup-20270101T000000Z-abcdef.zip"
        assert client.get(f"/api/v1/backups/{missing}", headers=headers).status_code == 404

        # Not for ordinary users: backups hold everyone's password hashes.
        client.post(
            "/api/v1/users",
            json={"username": "ana", "password": ADMIN["password"]},
            headers=headers,
        )
        ana = bearer(login(client, "ana", ADMIN["password"]))
        assert client.get("/api/v1/backups", headers=ana).status_code == 403
        assert client.post("/api/v1/backups", json={}, headers=ana).status_code == 403
        assert client.get(f"/api/v1/backups/{name}", headers=ana).status_code == 403
        assert client.get("/api/v1/backups/schedule", headers=ana).status_code == 403


def test_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """create, verify, list, restore and db migrate, on SQLite files."""
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ECHOBOOK_SECRET_KEY", "k" * 40)
    monkeypatch.delenv("ECHOBOOK_DATABASE_URL", raising=False)
    assert main(["migrate"]) == 0
    url = f"sqlite+aiosqlite:///{tmp_path / 'echobook.db'}"

    async def fill() -> None:
        engine = make_engine(url)
        async with make_sessionmaker(engine)() as session:
            await auth.create_user(session, "admin", ADMIN["password"], is_admin=True)
            await auth.load_issuer(session, SecretBox(b"k" * 40))
            await session.commit()
        await engine.dispose()

    asyncio.run(fill())
    out = tmp_path / "out"
    assert main(["backup", "create", "--sections", "users,settings", "--out", str(out)]) == 0
    (backup,) = out.glob("echobook-backup-*.zip")
    assert main(["backup", "verify", str(backup)]) == 0
    assert "OK" in capsys.readouterr().out
    assert main(["backup", "create"]) == 0
    assert main(["backup", "list"]) == 0
    assert "echobook-backup-" in capsys.readouterr().out
    assert main(["backup", "create", "--sections", "nope"]) == 1

    assert main(["backup", "restore", str(backup)]) == 1
    assert "isn't empty" in capsys.readouterr().err
    assert main(["backup", "restore", str(backup), "--force"]) == 0
    assert list((tmp_path / "backups").glob("pre-restore-*.sqlite3"))

    elsewhere = f"sqlite+aiosqlite:///{tmp_path / 'other' / 'restored.db'}"
    assert main(["backup", "restore", str(backup), "--database", elsewhere]) == 0

    # Another server's key: refused, then re-keyed with the old key file.
    monkeypatch.setenv("ECHOBOOK_SECRET_KEY", "z" * 40)
    third = f"sqlite+aiosqlite:///{tmp_path / 'third.db'}"
    assert main(["backup", "restore", str(backup), "--database", third]) == 1
    assert "different secret key" in capsys.readouterr().err
    old_key = tmp_path / "old.key"
    old_key.write_text("k" * 40 + "\n")
    command = ["backup", "restore", str(backup), "--database", third]
    assert main([*command, "--old-secret-key-file", str(old_key)]) == 0
    assert "re-sealed 1 secrets" in capsys.readouterr().out
    monkeypatch.setenv("ECHOBOOK_SECRET_KEY", "k" * 40)

    target = f"sqlite+aiosqlite:///{tmp_path / 'moved.db'}"
    assert main(["db", "migrate", "--to", target]) == 0
    printed = capsys.readouterr().out
    assert "ECHOBOOK_DATABASE_URL=" in printed and "nothing has been switched" in printed
    assert main(["db", "migrate", "--to", url]) == 1
