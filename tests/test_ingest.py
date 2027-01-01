"""The ingest pipeline through the API: resumable upload, identify, review, organise, and the
library it fills. Runs on every database (see conftest.py); the app's own worker runs the jobs."""

import io
import time
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as SafeET
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.ingest.jobs import schedule_cleanup
from echobook_server.services import library

from . import metadata_builders as b
from .helpers import admin_tokens, bearer, login

PASSWORD = "a member's password"
OPF = "{http://www.idpf.org/2007/opf}"
DC = "{http://purl.org/dc/elements/1.1/}"


def jpeg(size: tuple[int, int] = (900, 1200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture
def fast(tmp_path: Path, database_url: str) -> Settings:
    return Settings(  # type: ignore[call-arg]
        data_dir=tmp_path,
        database_url=database_url,
        job_poll_seconds=0.05,
        _env_file=None,
    )


class World:
    """An admin; ann (granted the Server library) with a repo `Fiction`; bob and cat without
    access; an org with a group `Kids` holding bob."""

    def __init__(self, client: TestClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self.admin = admin_tokens(client)
        self.ids: dict[str, str] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        for name in ("ann", "bob", "cat"):
            created = client.post(
                "/api/v1/users",
                headers=bearer(self.admin),
                json={"username": name, "password": PASSWORD},
            )
            self.ids[name] = created.json()["id"]
            self.tokens[name] = login(client, name, PASSWORD)
        (location,) = client.get("/api/v1/storage", headers=bearer(self.admin)).json()
        self.location = location["id"]
        self.grant = client.post(
            f"/api/v1/storage/{self.location}/grants",
            headers=bearer(self.admin),
            json={"user_id": self.ids["ann"]},
        ).json()["id"]
        repo = client.post(
            "/api/v1/repos",
            headers=self.h("ann"),
            json={"name": "Fiction", "location_id": self.location},
        ).json()
        self.repo = repo["id"]
        self.repo_path = Path(location["config"]["root"]) / repo["path"]
        self.org = client.post(
            "/api/v1/orgs", headers=bearer(self.admin), json={"name": "Family", "slug": "family"}
        ).json()["id"]
        for name, role in (("ann", "admin"), ("bob", "member")):
            client.post(
                f"/api/v1/orgs/{self.org}/members",
                headers=bearer(self.admin),
                json={"username": name, "role": role},
            )
        self.kids = client.post(
            f"/api/v1/orgs/{self.org}/groups", headers=bearer(self.admin), json={"name": "Kids"}
        ).json()["id"]
        client.put(
            f"/api/v1/orgs/{self.org}/groups/{self.kids}/members/{self.ids['bob']}",
            headers=bearer(self.admin),
        )

    def h(self, who: str) -> dict[str, str]:
        return bearer(self.admin if who == "admin" else self.tokens[who])

    # -- uploading -----------------------------------------------------------------------------

    def start(
        self, files: list[tuple[str, bytes]], name: str = "", who: str = "ann", **extra: Any
    ) -> Any:
        return self.client.post(
            "/api/v1/ingest",
            headers=self.h(who),
            json={
                "repo_id": extra.get("repo_id", self.repo),
                "name": name,
                "files": [{"path": p, "size": len(d)} for p, d in files],
            },
        )

    def chunk(self, item: str, position: int, offset: int, data: bytes, who: str = "ann") -> Any:
        return self.client.put(
            f"/api/v1/ingest/{item}/files/{position}",
            params={"offset": offset},
            content=data,
            headers={**self.h(who), "Content-Type": "application/octet-stream"},
        )

    def upload(
        self, files: list[tuple[str, bytes]], name: str = "", who: str = "ann", chunk: int = 7000
    ) -> str:
        started = self.start(files, name, who)
        assert started.status_code == 201, started.text
        item = started.json()["id"]
        for position, (_, data) in enumerate(files):
            for offset in range(0, len(data), chunk):
                sent = self.chunk(item, position, offset, data[offset : offset + chunk], who)
                assert sent.status_code == 200, sent.text
        done = self.client.post(f"/api/v1/ingest/{item}/complete", headers=self.h(who))
        assert done.status_code == 200, done.text
        return str(item)

    def item(self, item: str, who: str = "ann") -> dict[str, Any]:
        response = self.client.get(f"/api/v1/ingest/{item}", headers=self.h(who))
        assert response.status_code == 200, response.text
        return dict(response.json())

    def wait(self, item: str, *statuses: str, who: str = "ann") -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            body = self.item(item, who)
            if body["status"] in statuses:
                return body
            time.sleep(0.05)
        raise AssertionError(f"item stuck at {body['status']}: {body['error']}")

    def wait_job(self, job: str, who: str = "ann") -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            body = self.client.get(f"/api/v1/jobs/{job}", headers=self.h(who)).json()
            if body["status"] in ("done", "failed", "cancelled"):
                return dict(body)
            time.sleep(0.05)
        raise AssertionError(f"job stuck at {body['status']}")

    def approve(self, item: str, who: str = "ann", **body: Any) -> Any:
        return self.client.post(f"/api/v1/ingest/{item}/approve", headers=self.h(who), json=body)

    def add_book(self, files: list[tuple[str, bytes]], name: str = "", **proposal: Any) -> str:
        """Upload, approve (with changes to the proposal) and organise. Returns the book id."""
        item = self.upload(files, name)
        body = self.wait(item, "needs_review")
        proposed = {**body["proposed"], **proposal}
        assert self.approve(item, proposed=proposed).status_code == 200
        return str(self.wait(item, "done")["book_id"])

    def book(self, book: str, who: str = "ann") -> dict[str, Any]:
        response = self.client.get(f"/api/v1/books/{book}", headers=self.h(who))
        assert response.status_code == 200, response.text
        return dict(response.json())

    def share(self, who: str, permission: str) -> None:
        self.client.post(
            f"/api/v1/repos/{self.repo}/shares",
            headers=self.h("ann"),
            json={"username": who, "permission": permission},
        )

    def used(self) -> tuple[int, int]:
        location = self.client.get(
            f"/api/v1/storage/{self.location}", headers=self.h("admin")
        ).json()
        grants = self.client.get(
            f"/api/v1/storage/{self.location}/grants", headers=self.h("admin")
        ).json()
        grant = next(g for g in grants if g["id"] == self.grant)
        return location["used_bytes"], grant["used_bytes"]

    def files_on_disk(self) -> set[str]:
        root = self.repo_path
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def world(fast: Settings) -> Iterator[World]:
    with TestClient(create_app(fast)) as client:
        yield World(client, fast)


# -- upload --------------------------------------------------------------------------------------


def test_upload_resumes_and_identifies_an_epub(world: World) -> None:
    data = b.epub3()
    started = world.start([("Le Guin - Left Hand.epub", data)])
    assert started.status_code == 201, started.text
    body = started.json()
    item = body["id"]
    assert (
        body["status"] == "uploading" and body["chunk_bytes"] == world.settings.upload_chunk_bytes
    )
    assert body["files"] == [
        {
            "position": 0,
            "path": "Le Guin - Left Hand.epub",
            "size": len(data),
            "received": 0,
            "format": None,
            "role": None,
        }
    ]
    assert world.chunk(item, 0, 0, data[:1000]).json()["received"] == 1000
    # The connection dropped: the client asks where to carry on.
    assert world.item(item)["files"][0]["received"] == 1000
    wrong = world.chunk(item, 0, 500, data[500:1500])
    assert wrong.status_code == 409 and wrong.headers["Upload-Offset"] == "1000"
    early = world.client.post(f"/api/v1/ingest/{item}/complete", headers=world.h("ann"))
    assert early.status_code == 409  # not every byte is there
    assert world.chunk(item, 0, 1000, data[1000:]).json()["received"] == len(data)
    assert world.chunk(item, 0, len(data), b"x").status_code == 422  # past the declared size
    done = world.client.post(f"/api/v1/ingest/{item}/complete", headers=world.h("ann"))
    assert done.status_code == 200 and done.json()["job_id"]
    again = world.client.post(f"/api/v1/ingest/{item}/complete", headers=world.h("ann"))
    assert again.status_code == 200  # harmless
    assert world.chunk(item, 0, len(data), b"x").status_code == 409  # no longer uploading

    found = world.wait(item, "needs_review")
    proposed = found["proposed"]
    assert proposed["title"] == "The Left Hand of Darkness"
    assert proposed["subtitle"] == "A Novel"
    assert [(c["name"], c["role"]) for c in proposed["contributors"]] == [
        ("Ursula K. Le Guin", "author"),
        ("George Guidall", "narrator"),
    ]
    assert (proposed["series"], proposed["series_index"]) == ("Hainish Cycle", 4.0)
    assert proposed["identifiers"]["isbn"] == "9780306406157"
    assert found["confidence"] == pytest.approx(0.9)
    assert found["detected"]["format"] == "epub"
    assert found["detected"]["sources"]["title"]["source"]
    assert found["files"][0]["format"] == "epub" and found["files"][0]["role"] == "book"
    assert found["duplicates"] == [] and found["has_cover"] is True
    cover = world.client.get(f"/api/v1/ingest/{item}/cover", headers=world.h("ann"))
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["x-content-type-options"] == "nosniff"
    job = world.wait_job(found["job_id"])
    assert job["status"] == "done" and [t["key"] for t in job["tasks"]] == [
        "unpack",
        "scan",
        "identify",
    ]
    queue = world.client.get(
        "/api/v1/ingest", params={"status": "needs_review"}, headers=world.h("ann")
    ).json()
    assert [i["id"] for i in queue["items"]] == [item] and queue["total"] == 1


def test_size_quota_and_chunk_limits(world: World, fast: Settings) -> None:
    fast.max_upload_bytes = 10_000
    fast.upload_chunk_bytes = 4096
    too_big = world.start([("a.epub", b"x" * 6000), ("b.epub", b"x" * 6000)])
    assert too_big.status_code == 413
    assert world.start([]).status_code == 422
    assert world.start([("a.epub", b"")]).status_code == 422
    dupes = world.start([("a/x.epub", b"1"), ("a/X.epub", b"2")])
    assert dupes.status_code == 422

    item = world.start([("a.epub", b"x" * 5000)]).json()["id"]
    big_chunk = world.chunk(item, 0, 0, b"x" * 5000)
    assert big_chunk.status_code == 413

    # A grant quota counts what others have staged but not yet organised.
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"quota_bytes": 8000},
    )
    assert world.start([("b.epub", b"x" * 3000)]).status_code == 201  # 5000 + 3000 fit
    full = world.start([("c.epub", b"x" * 100)])
    assert full.status_code == 413 and "quota" in full.json()["detail"]
    # Giving up an upload frees its space.
    assert (
        world.client.post(f"/api/v1/ingest/{item}/reject", headers=world.h("ann")).status_code
        == 200
    )
    assert world.start([("c.epub", b"x" * 100)]).status_code == 201

    # The quota is checked again at completion.
    data = b.epub3()
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"clear_quota": True},
    )
    late = world.start([("d.epub", data)]).json()["id"]
    for offset in range(0, len(data), 4096):
        world.chunk(late, 0, offset, data[offset : offset + 4096])
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"quota_bytes": 10},
    )
    refused = world.client.post(f"/api/v1/ingest/{late}/complete", headers=world.h("ann"))
    assert refused.status_code == 413
    assert world.item(late)["status"] == "uploading"


def test_the_format_is_checked_by_content(world: World) -> None:
    item = world.upload([("book.epub", b"<html><script>alert(1)</script></html>")])
    failed = world.wait(item, "failed")
    assert "format" in failed["error"]
    job = world.wait_job(failed["job_id"])
    assert job["status"] == "failed" and job["message"] == failed["error"]
    assert world.approve(item).status_code == 409
    assert (
        world.client.post(f"/api/v1/ingest/{item}/reject", headers=world.h("ann")).status_code
        == 200
    )
    # An allow-list that leaves PDFs out refuses one.
    world.settings.ingest_formats = ["epub"]
    pdf = world.upload([("book.pdf", b.pdf())])
    assert "format" in world.wait(pdf, "failed")["error"]


def test_who_may_upload_and_review(world: World) -> None:
    assert world.start([("a.epub", b"x")], who="cat").status_code == 404
    world.share("cat", "read")
    assert world.start([("a.epub", b"x")], who="cat").status_code == 403
    item = world.start([("a.epub", b"x")]).json()["id"]
    # Only the uploader sends bytes; a reader doesn't see the item at all.
    assert world.chunk(item, 0, 0, b"x", who="cat").status_code == 404
    assert world.client.get(f"/api/v1/ingest/{item}", headers=world.h("cat")).status_code == 404
    assert world.client.get("/api/v1/ingest", headers=world.h("cat")).json()["total"] == 0
    world.client.patch(
        f"/api/v1/repos/{world.repo}/shares/"
        + world.client.get(f"/api/v1/repos/{world.repo}/shares", headers=world.h("ann")).json()[0][
            "id"
        ],
        headers=world.h("ann"),
        json={"permission": "write"},
    )
    assert world.client.get(f"/api/v1/ingest/{item}", headers=world.h("cat")).status_code == 200
    assert world.chunk(item, 0, 0, b"x", who="cat").status_code == 404
    mine = world.start([("b.epub", b"y")], who="cat")
    assert mine.status_code == 201


# -- review and organise -------------------------------------------------------------------------


def test_approve_organises_the_book(world: World) -> None:
    data = b.epub3()
    item = world.upload([("upload.epub", data)])
    world.wait(item, "needs_review")
    approved = world.approve(item)
    assert approved.status_code == 200 and approved.json()["status"] in (
        "approved",
        "organizing",
        "done",
    )
    assert world.approve(item).status_code == 409
    done = world.wait(item, "done")
    book_id = done["book_id"]
    folder = "Le Guin, Ursula K/Hainish Cycle/04 - The Left Hand of Darkness"
    assert world.files_on_disk() == {
        f"{folder}/The Left Hand of Darkness.epub",
        f"{folder}/cover.jpg",  # the test JPEG is too broken for a thumbnail
        f"{folder}/metadata.opf",
    }
    assert (world.repo_path / folder / "The Left Hand of Darkness.epub").read_bytes() == data
    book = world.book(book_id)
    assert book["title"] == "The Left Hand of Darkness" and book["status"] == "ready"
    assert book["folder"] == folder and book["formats"] == ["epub"]
    assert book["series"]["name"] == "Hainish Cycle" and book["series"]["index"] == 4
    assert [c["kind"] for c in book["covers"]] == ["original"]
    (file,) = book["files"]
    assert file["size"] == len(data) and file["format"] == "epub" and file["toc"]

    opf = SafeET.fromstring((world.repo_path / folder / "metadata.opf").read_bytes())
    meta = opf.find(f"{OPF}metadata")
    assert meta is not None
    assert meta.findtext(f"{DC}title") == "The Left Hand of Darkness"
    assert [c.text for c in meta.findall(f"{DC}creator")] == ["Ursula K. Le Guin"]
    assert [c.text for c in meta.findall(f"{DC}contributor")] == ["George Guidall"]
    series = [
        m.get("content") for m in meta.findall(f"{OPF}meta") if m.get("name") == "calibre:series"
    ]
    assert series == ["Hainish Cycle"]
    assert f"urn:uuid:{book_id}" in [i.text for i in meta.findall(f"{DC}identifier")]

    used = world.used()
    assert used[0] == used[1] == len(data) + len(b.JPEG)
    assert not (world.settings.resolved_staging_dir() / uuid.UUID(item).hex).exists()
    job = world.wait_job(done["job_id"])
    assert [t["key"] for t in job["tasks"]] == ["book", "file:0", "cover", "finish"]


def test_downloads_support_ranges_and_are_safe(world: World) -> None:
    data = b.mp3()
    book = world.add_book([("hobbit.mp3", data)])
    (file,) = world.book(book)["files"]
    url = f"/api/v1/books/{book}/files/{file['id']}"
    whole = world.client.get(url, headers=world.h("ann"))
    assert whole.status_code == 200 and whole.content == data
    assert whole.headers["content-type"] == "audio/mpeg"
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["x-content-type-options"] == "nosniff"
    assert whole.headers["content-disposition"].startswith('inline; filename="The Hobbit.mp3"')
    assert whole.headers["etag"] == f'"{file["sha256"]}"'
    part = world.client.get(url, headers={**world.h("ann"), "Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"
    tail = world.client.get(url, headers={**world.h("ann"), "Range": "bytes=-10"})
    assert tail.status_code == 206 and tail.content == data[-10:]
    rest = world.client.get(url, headers={**world.h("ann"), "Range": f"bytes={len(data) - 5}-"})
    assert rest.content == data[-5:]
    beyond = world.client.get(url, headers={**world.h("ann"), "Range": f"bytes={len(data)}-"})
    assert beyond.status_code == 416 and beyond.headers["content-range"] == f"bytes */{len(data)}"
    cached = world.client.get(
        url, headers={**world.h("ann"), "If-None-Match": whole.headers["etag"]}
    )
    assert cached.status_code == 304
    epub = world.add_book([("x.epub", b.epub3())])
    (efile,) = world.book(epub)["files"]
    got = world.client.get(f"/api/v1/books/{epub}/files/{efile['id']}", headers=world.h("ann"))
    assert got.headers["content-disposition"].startswith("attachment;")
    other = world.client.get(f"/api/v1/books/{epub}/files/{file['id']}", headers=world.h("ann"))
    assert other.status_code == 404  # a file of another book


def test_duplicates_and_adding_files_to_a_book(world: World) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    again = world.upload([("b.epub", b.epub3())])
    found = world.wait(again, "needs_review")
    (dupe,) = found["duplicates"]
    assert dupe["book_id"] == book
    assert set(dupe["reasons"]) == {"same_file", "same_isbn", "same_title_and_author"}
    assert (
        world.client.post(f"/api/v1/ingest/{again}/reject", headers=world.h("ann")).status_code
        == 200
    )
    assert (
        world.client.post(f"/api/v1/ingest/{again}/reject", headers=world.h("ann")).status_code
        == 409
    )

    # The audiobook of the same work joins the ebook's book.
    audio = world.upload([("left hand.m4b", b.m4b())])
    world.wait(audio, "needs_review")
    bad = world.approve(audio, book_id=str(uuid.uuid4()))
    assert bad.status_code == 422
    assert world.approve(audio, book_id=book).status_code == 200
    assert world.wait(audio, "done")["book_id"] == book
    detail = world.book(book)
    assert detail["formats"] == ["epub", "m4b"]
    assert [f["position"] for f in detail["files"]] == [0, 1]
    assert detail["files"][1]["name"] == "The Left Hand of Darkness.m4b"
    assert detail["duration_ms"]
    listed = world.client.get(f"/api/v1/repos/{world.repo}/books", headers=world.h("ann")).json()
    assert listed["total"] == 1


def test_edit_then_approve_and_folder_collisions(world: World) -> None:
    item = world.upload([("a.pdf", b.pdf())])
    body = world.wait(item, "needs_review")
    proposal = {
        **body["proposed"],
        "title": "Same Name",
        "contributors": [{"name": "Jane Doe", "role": "author"}],
        "series": None,
    }
    edited = world.client.put(
        f"/api/v1/ingest/{item}/proposal", headers=world.h("ann"), json=proposal
    )
    assert edited.status_code == 200 and edited.json()["proposed"]["title"] == "Same Name"
    bad = world.client.put(
        f"/api/v1/ingest/{item}/proposal",
        headers=world.h("ann"),
        json={**proposal, "published": "yesterday"},
    )
    assert bad.status_code == 422
    assert world.approve(item).status_code == 200
    first = world.wait(item, "done")["book_id"]
    assert (
        world.client.put(
            f"/api/v1/ingest/{item}/proposal", headers=world.h("ann"), json=proposal
        ).status_code
        == 409
    )
    second = world.add_book(
        [("b.epub", b.epub2())],
        title="Same Name",
        contributors=[{"name": "Jane Doe", "role": "author"}],
        series=None,
    )
    assert world.book(first)["folder"] == "Doe, Jane/Same Name"
    assert world.book(second)["folder"] == "Doe, Jane/Same Name (2)"


def test_a_folder_of_mp3s_is_one_audiobook(world: World) -> None:
    files = [
        ("The Hobbit/02 Roast Mutton.mp3", b.mp3(120)),
        ("The Hobbit/01 An Unexpected Party.mp3", b.mp3(100)),
        ("The Hobbit/cover.jpg", jpeg()),
        ("The Hobbit/notes.txt", b"nothing to see"),
    ]
    item = world.upload(files, name="The Hobbit")
    body = world.wait(item, "needs_review")
    roles = {f["path"]: f["role"] for f in body["files"]}
    assert roles == {
        "The Hobbit/02 Roast Mutton.mp3": "book",
        "The Hobbit/01 An Unexpected Party.mp3": "book",
        "The Hobbit/cover.jpg": "cover",
        "The Hobbit/notes.txt": "skipped",
    }
    assert body["detected"]["duration"] == pytest.approx(2.612 * 2 + 20 * 0.026, abs=0.2)
    assert world.approve(item).status_code == 200
    book = world.book(world.wait(item, "done")["book_id"])
    assert [f["name"] for f in book["files"]] == [
        "The Hobbit/01 An Unexpected Party.mp3",
        "The Hobbit/02 Roast Mutton.mp3",
    ]
    assert book["files"][0]["chapters"][0]["title"] == "An Unexpected Party"
    # The embedded test cover is too broken to read, so the folder's cover.jpg wins.
    assert [c["kind"] for c in book["covers"]] == ["original", "thumbnail"]


def test_a_zip_is_unpacked_safely(world: World) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../../../escape/01.mp3", b.mp3())
        archive.writestr("/abs/02.mp3", b.mp3(50))
        archive.writestr("C:\\windows\\03.mp3", b.mp3(60))
        archive.writestr("__MACOSX/._01.mp3", b"junk")
        archive.writestr(".hidden", b"junk")
        archive.writestr("folder.jpg", jpeg((300, 300)))
    item = world.upload([("hobbit.zip", buffer.getvalue())])
    body = world.wait(item, "needs_review")
    paths = sorted(f["path"] for f in body["files"] if f["role"] != "archive")
    assert paths == ["C_/windows/03.mp3", "abs/02.mp3", "escape/01.mp3", "folder.jpg"]
    assert world.approve(item).status_code == 200
    book = world.book(world.wait(item, "done")["book_id"])
    assert len(book["files"]) == 3
    data_dir = world.settings.data_dir
    assert not any(
        p.name == "escape" for p in data_dir.rglob("*") if world.repo_path not in p.parents
    )
    for name in world.files_on_disk():
        assert name.startswith(book["folder"] + "/")


def test_zip_bombs_stop_early(world: World, fast: Settings) -> None:
    fast.max_upload_bytes = 200_000
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.mp3", b"\0" * 5_000_000)
    item = world.upload([("bomb.zip", buffer.getvalue())])
    assert "more than the upload limit" in world.wait(item, "failed")["error"]


def test_names_and_metadata_cannot_escape_the_repo(world: World) -> None:
    item = world.upload([("..\\..\\..\\evil.epub", b.epub3())], name="../../etc")
    body = world.wait(item, "needs_review")
    assert body["name"] == "_.._etc"
    assert body["files"][0]["path"] == "evil.epub"
    proposal = {
        **body["proposed"],
        "title": "../../../../escape",
        "contributors": [{"name": "..", "sort_name": "../..", "role": "author"}],
        "series": "/etc/passwd",
        "language": "..",
    }
    assert world.approve(item, proposed=proposal).status_code == 200
    book = world.book(world.wait(item, "done")["book_id"])
    assert ".." not in book["folder"].split("/") and not book["folder"].startswith("/")
    for name in world.files_on_disk():
        assert ".." not in name.split("/")
    root = Path(world.settings.data_dir)
    outside = [p for p in root.rglob("*escape*")]
    assert all(world.repo_path in p.parents for p in outside)


# -- the library ---------------------------------------------------------------------------------


def test_browse_filter_sort_and_page(world: World) -> None:
    epub = world.add_book([("a.epub", b.epub3())])
    hobbit = world.add_book([("h.mp3", b.mp3())])
    pdf = world.add_book(
        [("p.pdf", b.pdf())],
        title="A Zebra Story",
        contributors=[{"name": "Zed Alpha", "role": "author"}],
        series=None,
    )
    url = f"/api/v1/repos/{world.repo}/books"

    def ids(**params: Any) -> list[str]:
        response = world.client.get(url, headers=world.h("ann"), params=params)
        assert response.status_code == 200, response.text
        return [b["id"] for b in response.json()["items"]]

    assert ids() == [hobbit, epub, pdf]  # Hobbit, Left Hand, Zebra Story (articles ignored)
    assert ids(sort="-title") == [pdf, epub, hobbit]
    assert ids(sort="author") == [pdf, epub, hobbit]  # Alpha, Le Guin, Tolkien
    assert ids(q="guin") == [epub]
    assert ids(q="ZEBRA") == [pdf]
    assert ids(q="100%") == []
    assert ids(format="mp3") == [hobbit]
    assert ids(limit=1, offset=1) == [epub]
    page = world.client.get(url, headers=world.h("ann"), params={"limit": 1}).json()
    assert page["total"] == 3
    authors = world.client.get(f"/api/v1/repos/{world.repo}/authors", headers=world.h("ann")).json()
    names = {a["name"]: a for a in authors["items"]}
    assert set(names) >= {"Ursula K. Le Guin", "J. R. R. Tolkien", "Zed Alpha", "George Guidall"}
    narrators = world.client.get(
        f"/api/v1/repos/{world.repo}/authors", headers=world.h("ann"), params={"role": "narrator"}
    ).json()
    assert {a["name"] for a in narrators["items"]} == {"George Guidall", "Andy Serkis"}
    assert ids(author_id=names["Zed Alpha"]["id"]) == [pdf]
    series = world.client.get(f"/api/v1/repos/{world.repo}/series", headers=world.h("ann")).json()
    by_name = {s["name"]: s for s in series["items"]}
    assert set(by_name) == {"Hainish Cycle", "Middle-earth"}
    assert ids(series_id=by_name["Middle-earth"]["id"]) == [hobbit]
    summary = world.client.get(url, headers=world.h("ann")).json()["items"][0]
    assert summary["has_cover"] is True and summary["formats"] == ["mp3"]


def test_permissions_through_shares(world: World) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    (file,) = world.book(book)["files"]
    urls = [
        f"/api/v1/repos/{world.repo}/books",
        f"/api/v1/repos/{world.repo}/authors",
        f"/api/v1/repos/{world.repo}/series",
        f"/api/v1/books/{book}",
        f"/api/v1/books/{book}/files/{file['id']}",
        f"/api/v1/books/{book}/cover",
    ]
    for url in urls:
        assert world.client.get(url, headers=world.h("cat")).status_code == 404, url
    assert (
        world.client.patch(f"/api/v1/books/{book}", headers=world.h("cat"), json={}).status_code
        == 404
    )
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("cat")).status_code == 404
    world.share("cat", "read")
    for url in urls:
        assert world.client.get(url, headers=world.h("cat")).status_code == 200, url
    assert (
        world.client.patch(
            f"/api/v1/books/{book}", headers=world.h("cat"), json={"title": "Mine"}
        ).status_code
        == 403
    )
    # A group share reaches bob through the Kids group.
    assert world.client.get(urls[3], headers=world.h("bob")).status_code == 404
    world.client.post(
        f"/api/v1/repos/{world.repo}/shares",
        headers=world.h("ann"),
        json={"group_id": world.kids, "permission": "write"},
    )
    assert world.client.get(urls[4], headers=world.h("bob")).status_code == 200
    edited = world.client.patch(
        f"/api/v1/books/{book}",
        headers=world.h("bob"),
        json={"description": "Winter.", "move_files": False},
    )
    assert edited.status_code == 200 and edited.json()["description"] == "Winter."
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("bob")).status_code == 403
    # An organization that requires two-factor sign-in keeps its groups' shares from bob.
    world.client.patch(
        f"/api/v1/orgs/{world.org}", headers=world.h("admin"), json={"require_mfa": True}
    )
    assert world.client.get(urls[4], headers=world.h("bob")).status_code == 404


def test_editing_rewrites_the_sidecar_and_moves_the_folder(world: World) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    before = world.book(book)
    stay = world.client.patch(
        f"/api/v1/books/{book}",
        headers=world.h("ann"),
        json={"subjects": ["Winter"], "move_files": False, "title": "Left Hand"},
    )
    assert stay.status_code == 200 and stay.json()["move_job_id"] is None
    assert stay.json()["folder"] == before["folder"]
    opf = (world.repo_path / before["folder"] / "metadata.opf").read_text()
    assert "<dc:subject>Winter</dc:subject>" in opf and ">Left Hand<" in opf

    moved = world.client.patch(
        f"/api/v1/books/{book}",
        headers=world.h("ann"),
        json={
            "title": "The Dispossessed",
            "contributors": [{"name": "Ursula K. Le Guin", "role": "author"}],
            "series_index": 5,
        },
    )
    assert moved.status_code == 200, moved.text
    body = moved.json()
    new = "Le Guin, Ursula K/Hainish Cycle/05 - The Dispossessed"
    assert body["folder"] == new and body["move_job_id"]
    assert world.wait_job(body["move_job_id"])["status"] == "done"
    assert world.files_on_disk() == {
        f"{new}/The Left Hand of Darkness.epub",
        f"{new}/cover.jpg",
        f"{new}/metadata.opf",
    }
    assert not (world.repo_path / before["folder"]).exists()
    assert "The Dispossessed" in (world.repo_path / new / "metadata.opf").read_text()
    (file,) = world.book(book)["files"]
    got = world.client.get(f"/api/v1/books/{book}/files/{file['id']}", headers=world.h("ann"))
    assert got.status_code == 200 and got.content == b.epub3()
    people = [c["name"] for c in world.book(book)["contributors"]]
    assert people == ["Ursula K. Le Guin"]  # the narrator went with the list that replaced it
    # A new person and a new series are added as they're needed.
    again = world.client.patch(
        f"/api/v1/books/{book}",
        headers=world.h("ann"),
        json={
            "contributors": [
                {"name": "Ursula K. Le Guin", "role": "author"},
                {"name": "New Narrator", "role": "narrator"},
            ],
            "series": "Ekumen",
            "move_files": False,
        },
    )
    assert again.status_code == 200, again.text
    assert again.json()["series"]["name"] == "Ekumen"
    assert [c["name"] for c in again.json()["contributors"]] == [
        "Ursula K. Le Guin",
        "New Narrator",
    ]


def test_covers_have_thumbnails_and_cache_headers(world: World) -> None:
    book = world.add_book([("x/01.mp3", b.mp3()), ("x/cover.jpg", jpeg())], name="x")
    detail = world.book(book)
    # The MP3's embedded test cover is too broken for Pillow, so the folder's cover.jpg wins.
    assert [c["kind"] for c in detail["covers"]] == ["original", "thumbnail"]
    assert detail["covers"][0]["width"] == 900
    second = world.add_book(
        [("y/01.flac", b.flac()), ("y/Folder.jpg", jpeg())], name="y", title="Other"
    )
    covers = {c["kind"]: c for c in world.book(second)["covers"]}
    assert covers["thumbnail"]["width"] == 300 and covers["thumbnail"]["height"] == 400
    assert covers["original"]["width"] == 900
    thumb = world.client.get(f"/api/v1/books/{second}/cover", headers=world.h("ann"))
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    assert thumb.headers["cache-control"] == "private, max-age=86400"
    assert Image.open(io.BytesIO(thumb.content)).size == (300, 400)
    original = world.client.get(
        f"/api/v1/books/{second}/cover", headers=world.h("ann"), params={"size": "original"}
    )
    assert Image.open(io.BytesIO(original.content)).size == (900, 1200)
    again = world.client.get(
        f"/api/v1/books/{second}/cover",
        headers={**world.h("ann"), "If-None-Match": thumb.headers["etag"]},
    )
    assert again.status_code == 304


def test_delete_removes_files_and_frees_space(world: World) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    assert world.used()[0] > 0
    world.share("cat", "write")
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("cat")).status_code == 403
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("ann")).status_code == 204
    assert world.files_on_disk() == set()
    assert world.used() == (0, 0)
    assert world.client.get(f"/api/v1/books/{book}", headers=world.h("ann")).status_code == 404
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("ann")).status_code == 404


def test_auto_approve(world: World) -> None:
    world.client.patch(
        f"/api/v1/repos/{world.repo}", headers=world.h("ann"), json={"auto_approve": True}
    )
    repo = world.client.get(f"/api/v1/repos/{world.repo}", headers=world.h("ann")).json()
    assert repo["auto_approve"] is True
    first = world.upload([("a.epub", b.epub3())])
    done = world.wait(first, "done")
    assert done["book_id"]
    # A duplicate still waits for a person.
    second = world.upload([("b.epub", b.epub3())])
    assert world.wait(second, "needs_review")["duplicates"]
    # So does a book whose metadata is only guessed from its name.
    third = world.upload([("Some Author - Some Title.pdf", b.pdf(image=False))])
    assert world.wait(third, "needs_review")["confidence"] < 0.9


def test_abandoned_uploads_are_cleaned_up(world: World, fast: Settings) -> None:
    fast.upload_expiry_hours = 0.5 / 3600  # half a second
    item = world.start([("a.epub", b"x" * 10)]).json()["id"]
    world.chunk(item, 0, 0, b"x" * 5)
    staged = world.settings.resolved_staging_dir() / uuid.UUID(item).hex
    assert staged.exists()
    time.sleep(1)
    job = world.client.portal.call(schedule_cleanup, world.client.app.state.sessionmaker)  # type: ignore[attr-defined]
    assert job is not None
    assert world.client.portal.call(schedule_cleanup, world.client.app.state.sessionmaker) is None  # type: ignore[attr-defined]
    result = world.wait_job(str(job.id), who="admin")
    assert result["status"] == "done" and result["result"]["abandoned"] == 1
    failed = world.item(item)
    assert failed["status"] == "failed" and "abandoned" in failed["error"]
    assert not staged.exists()
    assert world.chunk(item, 0, 5, b"x" * 5).status_code == 409


# -- crashes -------------------------------------------------------------------------------------


def test_organise_resumes_after_a_crash_mid_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = library.copy_in
    calls = {"n": 0}

    async def crash_once(
        op: Any, source: Any, target: str, total: int = 0, task: Any = None
    ) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            async with await op.open(target, "wb") as out:
                await out.write(source.read(100))  # half a file on the storage
            raise OSError("the disk went away")
        await real(op, source, target, total, task)

    monkeypatch.setattr(library, "copy_in", crash_once)
    data = b.epub3()
    item = world.upload([("a.epub", data)])
    world.wait(item, "needs_review")
    world.approve(item)
    failed = world.wait(item, "failed")
    assert failed["error"] == "something went wrong while handling this book"
    job = world.wait_job(failed["job_id"])
    assert job["status"] == "failed"
    # Nobody sees the half-made book.
    assert (
        world.client.get(f"/api/v1/repos/{world.repo}/books", headers=world.h("ann")).json()[
            "total"
        ]
        == 0
    )
    retried = world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    assert retried.status_code == 200
    done = world.wait(item, "done")
    assert done["book_id"] == failed["book_id"]  # the same book, not a second one
    book = world.book(done["book_id"])
    (file,) = book["files"]
    assert (world.repo_path / book["folder"] / file["name"]).read_bytes() == data
    assert (
        world.client.get(f"/api/v1/repos/{world.repo}/books", headers=world.h("ann")).json()[
            "total"
        ]
        == 1
    )
    assert world.used()[0] == len(data) + len(b.JPEG)


def test_organise_resumes_after_a_crash_after_the_copy(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = library.write_sidecar
    calls = {"n": 0}

    async def crash_once(*args: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("power cut")
        await real(*args)

    monkeypatch.setattr(library, "write_sidecar", crash_once)
    item = world.upload([("a.mp3", b.mp3())])
    world.wait(item, "needs_review")
    world.approve(item)
    failed = world.wait(item, "failed")
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    done = world.wait(item, "done")
    book = world.book(done["book_id"])
    assert len(book["files"]) == 1 and len(book["covers"]) == 1
    assert world.used()[0] == len(b.mp3()) + len(b.JPEG)  # counted once
    job = world.wait_job(done["job_id"])
    ran = {t["key"]: t["status"] for t in job["tasks"]}
    assert set(ran.values()) == {"done"}
