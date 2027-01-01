"""/api/v1/jobs: authorization, controls and the Server-Sent Event streams."""

import asyncio
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.jobs import JobContext, Registry, TaskHandle
from echobook_server.services import jobs

from .helpers import admin_tokens, bearer, login

PASSWORD = "a member's password"


def _registry() -> Registry:
    registry = Registry()

    async def ticker(ctx: JobContext) -> dict[str, Any]:
        """A few short tasks, so streams see progress on the way."""
        n = int(ctx.params.get("n", 3))
        await ctx.plan([(f"t{i}", f"Tick {i}") for i in range(n)])
        for i in range(n):

            async def step(task: TaskHandle) -> None:
                await asyncio.sleep(float(ctx.params.get("sleep", 0.15)))
                await task.progress(50)

            await ctx.run_task(f"t{i}", step, label=f"Tick {i}")
        return {"ticks": ctx.params.get("n", 3)}

    registry.register("ticker", ticker, concurrency=2)
    return registry


def _settings(tmp_path: Path, database_url: str, workers: int) -> Settings:
    return Settings(  # type: ignore[call-arg]
        data_dir=tmp_path,
        database_url=database_url,
        workers=workers,
        job_poll_seconds=0.05,
        job_events_poll_seconds=0.05,
        _env_file=None,
    )


class People:
    def __init__(self, client: TestClient | httpx.Client) -> None:
        self.admin = admin_tokens(client)  # type: ignore[arg-type]
        self.ids: dict[str, str] = {}
        self.tokens: dict[str, dict[str, Any]] = {"admin": self.admin}
        for name in ("ann", "bob"):
            created = client.post(
                "/api/v1/users",
                headers=bearer(self.admin),
                json={"username": name, "password": PASSWORD},
            )
            self.ids[name] = created.json()["id"]
            self.tokens[name] = login(client, name, PASSWORD)  # type: ignore[arg-type]

    def h(self, name: str) -> dict[str, str]:
        return bearer(self.tokens[name])


async def _enqueue(
    maker: async_sessionmaker[AsyncSession], owner: str, kind: str = "ticker", **params: Any
) -> str:
    async with maker() as session:
        job = await jobs.enqueue(session, kind, uuid.UUID(owner), params)
        await session.commit()
        return str(job.id)


@pytest.fixture
def quiet(tmp_path: Path, database_url: str) -> Iterator[tuple[TestClient, People]]:
    """A server without a worker: jobs stay where the test puts them."""
    with TestClient(create_app(_settings(tmp_path, database_url, 0), _registry())) as client:
        yield client, People(client)


def enqueue(client: TestClient, owner: str, **params: Any) -> str:
    assert client.portal is not None
    return client.portal.call(lambda: _enqueue(client.app.state.sessionmaker, owner, **params))  # type: ignore[attr-defined]


def test_owners_see_their_jobs_admins_see_all(quiet: tuple[TestClient, People]) -> None:
    client, p = quiet
    ann_job = enqueue(client, p.ids["ann"])
    bob_job = enqueue(client, p.ids["bob"])

    mine = client.get("/api/v1/jobs", headers=p.h("ann")).json()
    assert [job["id"] for job in mine] == [ann_job]
    job = mine[0]
    assert job["status"] == "queued" and job["progress"] == 0 and job["kind"] == "ticker"
    assert job["owner_user_id"] == p.ids["ann"] and job["requested"] is None
    assert client.get("/api/v1/jobs?all=true", headers=p.h("ann")).status_code == 403
    assert client.get("/api/v1/jobs", headers=p.h("admin")).json() == []
    everyone = client.get("/api/v1/jobs?all=true", headers=p.h("admin")).json()
    assert [job["id"] for job in everyone] == [bob_job, ann_job]  # newest first
    paged = client.get(f"/api/v1/jobs?all=true&before={bob_job}", headers=p.h("admin")).json()
    assert [job["id"] for job in paged] == [ann_job]
    assert client.get("/api/v1/jobs?status=done", headers=p.h("ann")).json() == []
    assert client.get("/api/v1/jobs?kind=other", headers=p.h("ann")).json() == []
    assert client.get("/api/v1/jobs?status=bogus", headers=p.h("ann")).status_code == 422
    assert client.get("/api/v1/jobs").status_code == 401

    detail = client.get(f"/api/v1/jobs/{ann_job}", headers=p.h("ann")).json()
    assert detail["tasks"] == [] and detail["result"] is None
    assert client.get(f"/api/v1/jobs/{ann_job}", headers=p.h("admin")).status_code == 200
    # Someone else's job doesn't exist, as far as bob can tell.
    for path in ("", "/events"):
        response = client.get(f"/api/v1/jobs/{ann_job}{path}", headers=p.h("bob"))
        assert response.status_code == 404
    for action in ("cancel", "pause", "resume", "retry"):
        response = client.post(f"/api/v1/jobs/{ann_job}/{action}", headers=p.h("bob"))
        assert response.status_code == 404
    response = client.post(
        f"/api/v1/jobs/{ann_job}/reorder", headers=p.h("bob"), json={"priority": -1}
    )
    assert response.status_code == 404
    assert client.get(f"/api/v1/jobs/{uuid.uuid4()}", headers=p.h("admin")).status_code == 404
    assert client.get(f"/api/v1/jobs/{ann_job}", headers=p.h("ann")).json()["status"] == "queued"


def test_controls(quiet: tuple[TestClient, People]) -> None:
    client, p = quiet
    job = enqueue(client, p.ids["ann"])

    def act(action: str, who: str = "ann", **body: Any) -> httpx.Response:
        return client.post(f"/api/v1/jobs/{job}/{action}", headers=p.h(who), json=body or None)

    assert act("pause").json()["status"] == "paused"
    assert act("resume").json()["status"] == "queued"
    assert act("retry").status_code == 409
    assert act("reorder", priority=-3).json()["priority"] == -3
    assert act("reorder", priority=5).status_code == 422  # owners may only move jobs back
    assert act("reorder", "admin", priority=500).json()["priority"] == 500
    assert act("reorder", "admin", priority=5000).status_code == 422
    cancelled = act("cancel").json()
    assert cancelled["status"] == "cancelled" and cancelled["finished_at"] is not None
    for action in ("cancel", "pause", "resume"):
        assert act(action).status_code == 409
    assert act("reorder", priority=-1).status_code == 409
    retried = act("retry", "admin").json()  # administrators control every job
    assert retried["status"] == "queued" and retried["finished_at"] is None


def test_the_server_runs_jobs_in_process(tmp_path: Path, database_url: str) -> None:
    settings = _settings(tmp_path, database_url, 2)
    with TestClient(create_app(settings, _registry())) as client:
        p = People(client)
        job = enqueue(client, p.ids["ann"], n=2, sleep=0.01)
        for _ in range(200):
            detail = client.get(f"/api/v1/jobs/{job}", headers=p.h("ann")).json()
            if detail["status"] == "done":
                break
            time.sleep(0.05)
        assert detail["status"] == "done" and detail["progress"] == 100
        assert detail["result"] == {"ticks": 2} and detail["attempts"] == 0
        assert [(t["key"], t["label"], t["status"]) for t in detail["tasks"]] == [
            ("t0", "Tick 0", "done"),
            ("t1", "Tick 1", "done"),
        ]


# -- Server-Sent Events, against a real server (the test client can't stream endlessly) ------


@contextmanager
def live_server(app: FastAPI) -> Iterator[str]:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert time.monotonic() < deadline and thread.is_alive(), "server didn't start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(20)


async def events(response: httpx.Response) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """(event, data) pairs from an SSE response."""
    name, data = "message", ""
    async for line in response.aiter_lines():
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
        elif line == "" and data:
            yield name, json.loads(data)
            name, data = "message", ""


def test_event_streams(tmp_path: Path, database_url: str) -> None:
    app = create_app(_settings(tmp_path, database_url, 2), _registry())
    with live_server(app) as base:
        with httpx.Client(base_url=base) as sync:
            p = People(sync)

        async def main() -> None:
            # The server has its own event loop: this one needs its own engine.
            engine = make_engine(database_url)
            maker = make_sessionmaker(engine)
            try:
                await follow(maker)
            finally:
                await engine.dispose()

        async def follow(maker: async_sessionmaker[AsyncSession]) -> None:
            async with httpx.AsyncClient(base_url=base, timeout=20) as client:
                assert (
                    await client.get("/api/v1/jobs/events?all=true", headers=p.h("ann"))
                ).status_code == 403
                assert (await client.get("/api/v1/jobs/events")).status_code == 401

                bob_saw: list[dict[str, Any]] = []
                admin_saw: list[dict[str, Any]] = []
                connected = asyncio.Event()

                async def watch(who: str, url: str, into: list[dict[str, Any]]) -> None:
                    async with client.stream("GET", url, headers=p.h(who)) as response:
                        assert response.status_code == 200
                        assert response.headers["content-type"].startswith("text/event-stream")
                        async for _, data in events(response):
                            into.append(data)

                async def ann_until_done() -> list[dict[str, Any]]:
                    seen: list[dict[str, Any]] = []
                    async with client.stream(
                        "GET", "/api/v1/jobs/events", headers=p.h("ann")
                    ) as response:
                        assert response.status_code == 200
                        connected.set()
                        async for name, data in events(response):
                            assert name == "job"
                            seen.append(data)
                            if data["status"] == "done":
                                return seen
                    raise AssertionError("the stream ended early")

                bob = asyncio.create_task(watch("bob", "/api/v1/jobs/events", bob_saw))
                admin = asyncio.create_task(
                    watch("admin", "/api/v1/jobs/events?all=true", admin_saw)
                )
                ann = asyncio.create_task(ann_until_done())
                await connected.wait()
                await asyncio.sleep(0.2)
                job_id = await _enqueue(maker, p.ids["ann"], n=3)
                seen = await asyncio.wait_for(ann, 20)
                assert {data["id"] for data in seen} == {job_id}
                statuses = [data["status"] for data in seen]
                assert statuses[0] in ("queued", "running") and statuses[-1] == "done"
                assert "running" in statuses
                progress = [data["progress"] for data in seen]
                assert progress == sorted(progress) and any(0 < n < 100 for n in progress)
                await asyncio.sleep(0.3)
                assert bob_saw == []  # not bob's job
                assert admin_saw and admin_saw[-1]["status"] == "done"

                # One job's stream starts with its current state, tasks included.
                url = f"/api/v1/jobs/{job_id}/events"
                async with client.stream("GET", url, headers=p.h("ann")) as response:
                    async for name, data in events(response):
                        assert name == "job" and data["status"] == "done"
                        assert [t["status"] for t in data["tasks"]] == ["done"] * 3
                        break
                # ... and follows the job live, to the end.
                second = await _enqueue(maker, p.ids["ann"], n=2)
                url = f"/api/v1/jobs/{second}/events"
                statuses = []
                async with client.stream("GET", url, headers=p.h("ann")) as response:
                    async for _, data in events(response):
                        statuses.append(data["status"])
                        if data["status"] == "done":
                            assert data["result"] == {"ticks": 2}
                            assert [t["status"] for t in data["tasks"]] == ["done", "done"]
                            break
                assert "running" in statuses

                bob.cancel()
                admin.cancel()
                await asyncio.gather(bob, admin, return_exceptions=True)

        asyncio.run(main())
        # Every stream ended when its client went away.
        deadline = time.monotonic() + 5
        while app.state.event_streams and time.monotonic() < deadline:
            time.sleep(0.05)
        assert app.state.event_streams == 0
