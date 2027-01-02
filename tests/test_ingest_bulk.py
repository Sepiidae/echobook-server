"""Reviewing many uploads at once: the review list's summary fields, sorting and paging, and bulk
approval and rejection. Runs on every database (see conftest.py)."""

import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from echobook_server.app import create_app
from echobook_server.config import Settings

from . import metadata_builders as b
from .test_ingest import World


@pytest.fixture
def desk(tmp_path: Path, database_url: str) -> Iterator[World]:
    """ann's review desk: test_ingest's World, with a fast worker."""
    settings = Settings(  # type: ignore[call-arg]
        data_dir=tmp_path, database_url=database_url, job_poll_seconds=0.05, _env_file=None
    )
    with TestClient(create_app(settings)) as client:
        yield World(client, settings)


ISBN_LINE = '<dc:identifier id="id" opf:scheme="ISBN">0-306-40615-2</dc:identifier>'


def volume(n: int, title: str = "") -> bytes:
    """A distinct EPUB (its own title, identifier and bytes), so it isn't a duplicate."""
    opf = (
        b.OPF2.replace("Leviathan Wakes", title or f"Volume {n:03d}")
        .replace(ISBN_LINE, f'<dc:identifier id="id">urn:uuid:{uuid.uuid4()}</dc:identifier>')
        .replace('<dc:identifier opf:scheme="AMAZON">B00ABCDEFG</dc:identifier>', "")
        .replace('content="1.0"', f'content="{n}.0"')
    )
    return b.epub2(opf)


def queue(desk: World, count: int, start: int = 0) -> list[str]:
    """Upload `count` distinct books and wait until each is waiting for review."""
    ids = [desk.upload([(f"v{n}.epub", volume(n))]) for n in range(start, start + count)]
    for item in ids:
        desk.wait(item, "needs_review")
    return ids


def listing(desk: World, who: str = "ann", **params: Any) -> dict[str, Any]:
    response = desk.client.get(
        "/api/v1/ingest",
        headers=desk.h(who),
        params={"status": "needs_review", "repo_id": desk.repo, **params},
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


def bulk(desk: World, action: str, ids: list[str], who: str = "ann", **extra: Any) -> Any:
    return desk.client.post(
        f"/api/v1/ingest/{action}", headers=desk.h(who), json={"ids": ids, **extra}
    )


def outcomes(body: dict[str, Any]) -> dict[str, str]:
    return {r["id"]: r["outcome"] for r in body["results"]}


def finish(desk: World, body: dict[str, Any]) -> None:
    """Wait for every organise job a bulk approval queued (items change status first)."""
    for r in body["results"]:
        if r["job_id"]:
            assert desk.wait_job(r["job_id"])["status"] == "done"


def test_the_review_list_summarises_sorts_and_pages(desk: World) -> None:
    ids = queue(desk, 3)
    original = desk.add_book([("lw.epub", b.epub2())])
    assert original
    dupe = desk.upload([("again.epub", b.epub2())])
    desk.wait(dupe, "needs_review")

    page = listing(desk)
    assert page["total"] == 4
    first = page["items"][0]
    assert first["id"] == ids[0]
    assert first["formats"] == ["epub"]
    assert first["has_cover"] is True
    assert first["has_duplicates"] is False
    assert first["confidence"] >= 0.9
    assert first["total_size"] > 0
    proposed = first["proposed"]
    assert proposed["title"] == "Volume 000"
    assert proposed["contributors"][0]["name"] == "James S. A. Corey"
    assert proposed["series"] == "The Expanse" and proposed["series_index"] == 0
    by_id = {i["id"]: i for i in page["items"]}
    assert by_id[dupe]["has_duplicates"] is True and by_id[dupe]["duplicates"]

    names = [i["name"] for i in listing(desk, sort="name")["items"]]
    assert names == sorted(names)
    assert [i["name"] for i in listing(desk, sort="-name")["items"]] == names[::-1]
    newest = listing(desk, sort="-created")["items"]
    assert newest[0]["id"] == dupe
    assert listing(desk, sort="confidence")["total"] == 4
    paged = listing(desk, limit=2, offset=2)
    assert paged["total"] == 4
    assert [i["id"] for i in paged["items"]] == [i["id"] for i in page["items"][2:]]
    bad = desk.client.get("/api/v1/ingest", headers=desk.h("ann"), params={"sort": "size"})
    assert bad.status_code == 422

    # The item's own page has the formats too.
    assert desk.item(ids[1])["formats"] == ["epub"]


def test_bulk_approve_and_reject(desk: World) -> None:
    ids = queue(desk, 5)
    desk.add_book([("lw.epub", b.epub2())])
    dupe = desk.upload([("again.epub", b.epub2())])
    desk.wait(dupe, "needs_review")

    # One is approved on its own first; a stranger's id and a repeat are in the list too.
    assert desk.approve(ids[0]).status_code == 200
    missing = str(uuid.uuid4())
    sent = [*ids, dupe, missing, ids[1]]
    done = bulk(desk, "approve", sent)
    assert done.status_code == 200, done.text
    body = done.json()
    assert [r["id"] for r in body["results"]] == [*ids, dupe, missing]
    got = outcomes(body)
    assert got[ids[0]] == "conflict"
    assert all(got[i] == "ok" for i in ids[1:])
    assert got[dupe] == "skipped" and got[missing] == "not_found"
    assert (body["ok"], body["conflict"], body["skipped"], body["not_found"], body["error"]) == (
        4,
        1,
        1,
        1,
        0,
    )
    for r in body["results"]:
        if r["outcome"] == "ok":
            assert r["status"] == "approved" and r["job_id"]
    finish(desk, body)
    desk.wait_job(desk.item(ids[0])["job_id"])
    assert all(desk.item(i)["status"] == "done" for i in ids)

    # People who can't review the repo learn nothing: every item is not_found.
    stranger = bulk(desk, "approve", [dupe], who="bob").json()
    assert outcomes(stranger) == {dupe: "not_found"}
    assert bulk(desk, "reject", [dupe], who="bob").json()["not_found"] == 1

    # Duplicates are approved only when asked.
    forced = bulk(desk, "approve", [dupe], include_duplicates=True).json()
    assert outcomes(forced) == {dupe: "ok"}
    finish(desk, forced)

    # Bulk reject: waiting items go, finished ones conflict.
    more = queue(desk, 3, start=10)
    rejected = bulk(desk, "reject", [*more, ids[0], missing]).json()
    got = outcomes(rejected)
    assert all(got[i] == "ok" for i in more)
    assert got[ids[0]] == "conflict" and got[missing] == "not_found"
    assert all(desk.item(i)["status"] == "rejected" for i in more)
    assert listing(desk)["total"] == 0

    # Limits.
    assert bulk(desk, "approve", []).status_code == 422
    too_many = [str(uuid.uuid4()) for _ in range(501)]
    assert bulk(desk, "approve", too_many).status_code == 422
    assert bulk(desk, "reject", too_many).status_code == 422


def test_a_hundred_approvals_run_a_few_at_a_time(desk: World) -> None:
    """100 approvals queue 100 organise jobs; the worker's per-kind limit (2) decides how many
    run at once, and every one finishes."""
    ids = queue(desk, 100)
    body = bulk(desk, "approve", ids).json()
    assert body["ok"] == 100
    jobs = {r["job_id"] for r in body["results"]}
    assert len(jobs) == 100
    most = 0
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        running = desk.client.get(
            "/api/v1/jobs",
            headers=desk.h("ann"),
            params={"kind": "ingest.organize", "status": "running"},
        ).json()
        most = max(most, len(running["items"] if isinstance(running, dict) else running))
        items = [desk.item(i) for i in ids[::10]]
        if all(i["status"] == "done" for i in items):
            break
        time.sleep(0.1)
    assert most <= 2
    finish(desk, body)
    assert all(desk.item(i)["status"] == "done" for i in ids)
    books = desk.client.get(f"/api/v1/repos/{desk.repo}/books", headers=desk.h("ann")).json()
    assert books["total"] == 100
