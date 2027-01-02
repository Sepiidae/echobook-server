"""Import connections through the API: saving them (credentials sealed, never returned), testing,
previewing, and the import job bringing books through ingest, with dedupe, re-sync, progress and
quotas. respx stands in for the other servers; nothing reaches the network."""

import asyncio
import io
import json
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.models import ImportConnection, ImportProgress, ImportRecord, Job

from . import metadata_builders as b
from .helpers import admin_tokens, bearer, login
from .imports.calibre_schema import CalibreDb
from .imports.helpers import fixture_json

PASSWORD = "a member's password"
ABS = "https://abs.example"
TOKEN = "abs-secret-token-123"


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (600, 900), (20, 60, 200)).save(out, "JPEG")
    return out.getvalue()


def abs_json(name: str) -> Any:
    return fixture_json(f"audiobookshelf/{name}")


@pytest.fixture
def roots(tmp_path: Path) -> Path:
    root = tmp_path / "imports"
    root.mkdir()
    return root


@pytest.fixture
def fast(tmp_path: Path, database_url: str, roots: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        data_dir=tmp_path / "data",
        database_url=database_url,
        job_poll_seconds=0.05,
        import_roots=[roots],
        _env_file=None,
    )


class World:
    """An admin and ann, each with a repo on the server location; bob with nothing."""

    def __init__(self, client: TestClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings
        self.tokens: dict[str, dict[str, Any]] = {"admin": admin_tokens(client)}
        self.ids: dict[str, str] = {}
        for name in ("ann", "bob"):
            created = client.post(
                "/api/v1/users",
                headers=self.h("admin"),
                json={"username": name, "password": PASSWORD},
            )
            self.ids[name] = created.json()["id"]
            self.tokens[name] = login(client, name, PASSWORD)
        (location,) = client.get("/api/v1/storage", headers=self.h("admin")).json()
        self.location = location["id"]
        self.grants: dict[str, str] = {}
        self.repos: dict[str, str] = {}
        me = client.get("/api/v1/me", headers=self.h("admin")).json()
        self.ids["admin"] = me["id"]
        self.grants["ann"] = client.post(
            f"/api/v1/storage/{self.location}/grants",
            headers=self.h("admin"),
            json={"user_id": self.ids["ann"]},
        ).json()["id"]
        for who in ("admin", "ann"):  # the first administrator has a grant from setup
            repo = client.post(
                "/api/v1/repos",
                headers=self.h(who),
                json={"name": f"{who} books", "location_id": self.location},
            )
            assert repo.status_code == 201, repo.text
            self.repos[who] = repo.json()["id"]
            # Imported books whose files say who wrote them go straight in.
            client.patch(
                f"/api/v1/repos/{self.repos[who]}",
                headers=self.h(who),
                json={"auto_approve": True},
            )

    def h(self, who: str) -> dict[str, str]:
        return bearer(self.tokens[who])

    def create(self, who: str = "ann", **body: Any) -> Any:
        payload = {
            "name": "My ABS",
            "kind": "audiobookshelf",
            "repo_id": self.repos.get(who),
            "config": {"url": ABS},
            "credentials": {"token": TOKEN},
            **body,
        }
        return self.client.post("/api/v1/imports", headers=self.h(who), json=payload)

    def sync(self, connection: str, who: str = "ann", full: bool = False) -> dict[str, Any]:
        started = self.client.post(
            f"/api/v1/imports/{connection}/sync", headers=self.h(who), json={"full": full}
        )
        assert started.status_code == 202, started.text
        return self.wait_job(started.json()["job"]["id"], who)

    def wait_job(self, job: str, who: str = "ann") -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            body = self.client.get(f"/api/v1/jobs/{job}", headers=self.h(who)).json()
            if body["status"] in ("done", "failed", "cancelled"):
                return dict(body)
            time.sleep(0.05)
        raise AssertionError(f"job stuck at {body['status']}")

    def wait_item(self, item: str, *statuses: str, who: str = "ann") -> dict[str, Any]:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            body = self.client.get(f"/api/v1/ingest/{item}", headers=self.h(who)).json()
            if body["status"] in statuses:
                return dict(body)
            time.sleep(0.05)
        raise AssertionError(f"item stuck at {body['status']}: {body.get('error')}")

    def records(self, connection: str, who: str = "ann") -> list[dict[str, Any]]:
        response = self.client.get(f"/api/v1/imports/{connection}/records", headers=self.h(who))
        assert response.status_code == 200, response.text
        return list(response.json()["items"])

    def settle(self, connection: str, who: str = "ann") -> list[dict[str, Any]]:
        """Wait until no record is still queued (identify and organise have run)."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = self.records(connection, who)
            if all(r["status"] != "queued" for r in rows):
                return rows
            time.sleep(0.1)
        raise AssertionError(f"records stuck: {rows}")

    def books(self, who: str = "ann") -> list[dict[str, Any]]:
        response = self.client.get(f"/api/v1/repos/{self.repos[who]}/books", headers=self.h(who))
        assert response.status_code == 200, response.text
        return list(response.json()["items"])


@pytest.fixture
def world(fast: Settings) -> Iterator[World]:
    with TestClient(create_app(fast)) as client:
        yield World(client, fast)


def db_rows(settings: Settings, model: Any) -> list[Any]:
    async def read() -> list[Any]:
        engine = make_engine(settings.resolved_database_url())
        try:
            async with make_sessionmaker(engine)() as session:
                return list((await session.scalars(select(model))).all())
        finally:
            await engine.dispose()

    return asyncio.run(read())


# -- the other server, faked -------------------------------------------------------------------

MP3 = b.mp3()
EPUB = b.epub3()


def mock_abs(
    router: respx.Router,
    *,
    admin: bool = False,
    updated: int | None = None,
    listened: tuple[float, int] | None = None,
) -> None:
    me = abs_json("me.json")
    if admin:
        me["type"] = "admin"
    if listened is not None:  # (progress, lastUpdate in ms) for li-1
        for entry in me["mediaProgress"]:
            if entry["libraryItemId"] == "li-1":
                entry["progress"], entry["lastUpdate"] = listened
    item = abs_json("item_li-1.json")
    if updated is not None:
        item["updatedAt"] = updated
    page = abs_json("items_page0.json")
    router.get(f"{ABS}/status").respond(json=abs_json("status.json"))
    router.get(f"{ABS}/api/me").respond(json=me)
    router.get(f"{ABS}/api/libraries").respond(json=abs_json("libraries.json"))
    router.get(f"{ABS}/api/libraries/lib-books/items").respond(json=page)
    router.get(f"{ABS}/api/items/li-1").respond(json=item)
    router.get(f"{ABS}/api/items/li-old").respond(
        json={**page["results"][1], "media": {"metadata": {"title": "Old"}}}
    )
    router.get(f"{ABS}/api/users").respond(403)
    router.get(url__regex=rf"{ABS}/api/items/li-1/file/\d+/download").mock(
        side_effect=lambda request: httpx.Response(
            200,
            content=EPUB if request.url.path.endswith("270/download") else MP3,
            headers={
                "Content-Type": "application/epub+zip"
                if request.url.path.endswith("270/download")
                else "audio/mpeg"
            },
        )
    )
    router.get(f"{ABS}/api/items/li-1/cover").respond(
        content=jpeg(), headers={"Content-Type": "image/jpeg"}
    )


# -- connections -------------------------------------------------------------------------------


def test_kinds_are_listed(world: World) -> None:
    kinds = world.client.get("/api/v1/imports/kinds", headers=world.h("bob")).json()
    by_kind = {k["kind"]: k for k in kinds}
    assert set(by_kind) == {
        "audiobookshelf",
        "calibre-server",
        "calibre-library",
        "kavita",
        "komga",
        "booklore",
        "storyteller",
    }
    assert by_kind["audiobookshelf"]["required"] == [["token"]]
    assert by_kind["calibre-library"] == {
        "kind": "calibre-library",
        "label": "Calibre library folder",
        "url": False,
        "username": False,
        "credentials": [],
        "required": [],
        "admin_only": True,
    }


def test_credentials_are_sealed_and_never_returned(world: World) -> None:
    created = world.create()
    assert created.status_code == 201, created.text
    body = created.json()
    assert TOKEN not in created.text
    assert body["credentials"] == ["token"]
    assert body["config"] == {
        "url": ABS,
        "path": None,
        "username": None,
        "library_ids": None,
        "auto_approve": None,
        "import_progress": True,
    }
    listed = world.client.get("/api/v1/imports", headers=world.h("ann"))
    assert TOKEN not in listed.text and [c["id"] for c in listed.json()] == [body["id"]]
    (row,) = db_rows(world.settings, ImportConnection)
    assert row.secrets_sealed and TOKEN not in row.secrets_sealed
    assert TOKEN not in json.dumps(row.config)
    # Only the owner sees it, administrators included.
    for who in ("bob", "admin"):
        other = world.client.get(f"/api/v1/imports/{body['id']}", headers=world.h(who))
        assert other.status_code == 404
        assert world.client.get("/api/v1/imports", headers=world.h(who)).json() == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"config": {"url": "ftp://abs.example"}}, "only http(s)"),
        ({"config": {"url": "https://user:pw@abs.example"}}, "credentials"),
        ({"config": {"url": "https://abs.example/?a=1"}}, "query"),
        ({"credentials": {}}, "needs token"),
        ({"credentials": {"token": TOKEN, "password": "x"}}, "doesn't take password"),
        ({"credentials": {"token": "two\nlines"}}, "one non-empty line"),
    ],
)
def test_bad_settings_are_refused(world: World, change: dict[str, Any], message: str) -> None:
    response = world.create(**change)
    assert response.status_code == 422, response.text
    assert message in response.text


def test_only_repo_managers_make_connections(world: World) -> None:
    # bob can't see ann's repo at all.
    response = world.create("bob", repo_id=world.repos["ann"])
    assert response.status_code == 404
    world.client.post(
        f"/api/v1/repos/{world.repos['ann']}/shares",
        headers=world.h("ann"),
        json={"username": "bob", "permission": "write"},
    )
    response = world.create("bob", repo_id=world.repos["ann"])
    assert response.status_code == 403 and "manage" in response.text


def test_folder_imports_are_for_administrators_inside_the_allowed_roots(
    world: World, roots: Path, tmp_path: Path
) -> None:
    library = roots / "Calibre Library"
    library.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (roots / "escape").symlink_to(outside)

    def make(who: str, path: Path) -> Any:
        return world.create(who, kind="calibre-library", config={"path": str(path)}, credentials={})

    assert make("ann", library).status_code == 422
    assert "only administrators" in make("ann", library).text
    refused = make("admin", outside)
    assert refused.status_code == 422 and "isn't inside" in refused.text
    assert make("admin", roots / "escape").status_code == 422  # a symlink out is followed
    assert make("admin", roots / "missing").status_code == 422
    made = make("admin", library)
    assert made.status_code == 201, made.text
    assert made.json()["config"]["path"] == str(library.resolve())


def test_changing_the_url_needs_the_credentials_again(world: World) -> None:
    connection = world.create().json()["id"]
    patched = world.client.patch(
        f"/api/v1/imports/{connection}",
        headers=world.h("ann"),
        json={"config": {"url": "https://other.example"}},
    )
    assert patched.status_code == 422 and "credentials again" in patched.text
    patched = world.client.patch(
        f"/api/v1/imports/{connection}",
        headers=world.h("ann"),
        json={
            "name": "Renamed",
            "config": {"url": "https://other.example", "library_ids": ["lib-books"]},
            "credentials": {"token": "a-new-token"},
        },
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["config"]["url"] == "https://other.example"
    assert patched.json()["config"]["library_ids"] == ["lib-books"]
    assert "a-new-token" not in patched.text


def test_user_mapping_rules(world: World) -> None:
    connection = world.create().json()["id"]

    def put(mapping: dict[str, Any], who: str = "ann") -> Any:
        return world.client.patch(
            f"/api/v1/imports/{connection}", headers=world.h(who), json={"user_map": mapping}
        )

    refused = put({"u-other": world.ids["bob"]})
    assert refused.status_code == 422 and "administrators" in refused.text
    done = put({"u-reader": world.ids["ann"]})
    assert done.status_code == 200 and done.json()["user_map"] == {"u-reader": world.ids["ann"]}
    # An administrator maps others, but only people who can read the repo.
    admin_conn = world.create("admin", repo_id=world.repos["admin"]).json()["id"]
    refused = world.client.patch(
        f"/api/v1/imports/{admin_conn}",
        headers=world.h("admin"),
        json={"user_map": {"u-reader": world.ids["bob"]}},
    )
    assert refused.status_code == 422 and "can't read" in refused.text


def test_test_reports_success_and_failure(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        ok = world.client.post(f"/api/v1/imports/{connection}/test", headers=world.h("ann"))
        assert router.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True
    assert ok.json()["server"]["user"] == "reader" and ok.json()["server"]["version"] == "3.0.1"
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{ABS}/api/me").respond(401, text=f"bad token {TOKEN}")
        failed = world.client.post(f"/api/v1/imports/{connection}/test", headers=world.h("ann"))
    assert failed.json()["ok"] is False
    assert "401" in failed.json()["error"] and TOKEN not in failed.text
    got = world.client.get(f"/api/v1/imports/{connection}", headers=world.h("ann")).json()
    assert got["last_error"] and got["last_checked_at"]


def test_preview_shows_what_would_happen_and_changes_nothing(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        preview = world.client.post(f"/api/v1/imports/{connection}/preview", headers=world.h("ann"))
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert [lib["id"] for lib in body["libraries"]] == ["lib-books", "lib-pods"]
    assert body["users"] == []  # not an admin token on the source
    books = {book["source_id"]: book for book in body["books"]}
    assert books["li-1"]["status"] == "new"
    assert books["li-1"]["formats"] == ["audio", "ebook"]
    assert books["li-1"]["authors"] == ["Terry Goodkind"]
    assert books["li-old"]["status"] == "no_files"
    assert body["counts"] == {"new": 1, "no_files": 1} and body["more"] is False
    assert world.records(connection) == []
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{ABS}/api/me").respond(500)
        router.get(f"{ABS}/status").respond(500)
        down = world.client.post(f"/api/v1/imports/{connection}/preview", headers=world.h("ann"))
    assert down.status_code == 502


def test_preview_suggests_users_for_an_admin_token(world: World) -> None:
    connection = world.create("admin", repo_id=world.repos["admin"]).json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router, admin=True)
        router.get(f"{ABS}/api/users").respond(
            json={
                "users": [
                    {"id": "u-1", "username": "ANN", "type": "user"},
                    {"id": "u-2", "username": "nobody", "type": "user"},
                ]
            }
        )
        preview = world.client.post(
            f"/api/v1/imports/{connection}/preview", headers=world.h("admin")
        )
    assert preview.status_code == 200, preview.text
    users = {u["id"]: u for u in preview.json()["users"]}
    assert users["u-1"]["suggested"] == world.ids["ann"]
    assert users["u-2"]["suggested"] is None


# -- importing ---------------------------------------------------------------------------------


def test_abs_import_brings_the_book_its_metadata_and_progress(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        job = world.sync(connection)
        assert job["status"] == "done", job
        rows = world.settle(connection)
    (record,) = rows
    assert record["source_id"] == "li-1" and record["status"] == "imported", rows
    book = world.client.get(f"/api/v1/books/{record['book_id']}", headers=world.h("ann")).json()
    # The source's metadata wins over the files' own.
    assert book["title"] == "Wizards First Rule"
    assert book["series"]["name"] == "Sword of Truth"
    assert {f["format"] for f in book["files"]} == {"mp3", "epub"}
    assert len(book["files"]) == 3
    (progress,) = db_rows(world.settings, ImportProgress)
    assert str(progress.user_id) == world.ids["ann"]
    connection_row = world.client.get(f"/api/v1/imports/{connection}", headers=world.h("ann"))
    assert connection_row.json()["cursor"] is not None
    assert connection_row.json()["last_error"] == ""

    # A re-sync sees nothing new: the source says li-1 hasn't changed since the cursor.
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        again = world.sync(connection)
    assert again["status"] == "done"
    assert len(world.books()) == 1
    # A full re-sync looks again and finds it unchanged.
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection, full=True)["status"] == "done"
    assert len(world.books()) == 1
    assert len(db_rows(world.settings, ImportRecord)) == 1


def test_books_already_in_the_repo_are_linked_not_downloaded(world: World) -> None:
    first = world.create(name="one").json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(first)["status"] == "done"
        world.settle(first)
    second = world.create(name="two").json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(second)["status"] == "done"
        downloads = [c for c in router.calls if c.request.url.path.endswith("/download")]
    assert downloads == []
    (record,) = world.records(second)
    assert record["status"] == "duplicate"
    assert record["book_id"] == world.records(first)[0]["book_id"]
    assert len(world.books()) == 1


def test_an_import_that_does_not_fit_fails_with_a_message(world: World) -> None:
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grants['ann']}",
        headers=world.h("admin"),
        json={"quota_bytes": 1000},
    )
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        job = world.sync(connection)
    assert job["status"] == "failed"
    assert "space" in job["message"]
    (record,) = world.records(connection)
    assert record["status"] == "failed"
    assert world.books() == []


def test_a_running_import_blocks_another_and_changes(world: World) -> None:
    connection = world.create().json()["id"]
    world.client.app.state.worker.slots = 0  # type: ignore[attr-defined]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        first = world.client.post(f"/api/v1/imports/{connection}/sync", headers=world.h("ann"))
        assert first.status_code == 202
        second = world.client.post(f"/api/v1/imports/{connection}/sync", headers=world.h("ann"))
        assert second.status_code == 409
        deleted = world.client.delete(f"/api/v1/imports/{connection}", headers=world.h("ann"))
        assert deleted.status_code == 409
        world.client.app.state.worker.slots = 2  # type: ignore[attr-defined]
        world.wait_job(first.json()["job"]["id"])


def test_calibre_library_import_and_resync_adds_new_formats(world: World, roots: Path) -> None:
    root = roots / "Calibre Library"
    db = CalibreDb(root)
    db.add_book(
        "Left Hand",
        path="Ursula K. Le Guin/Left Hand (1)",
        authors=(("Ursula K. Le Guin", "Le Guin, Ursula K."),),
        series=("Hainish", 4.0),
        tags=("Science Fiction",),
        formats={"EPUB": "Left Hand"},
        has_cover=True,
    )
    db.close()
    folder = root / "Ursula K. Le Guin/Left Hand (1)"
    folder.mkdir(parents=True)
    (folder / "Left Hand.epub").write_bytes(EPUB)
    (folder / "cover.jpg").write_bytes(jpeg())
    made = world.create(
        "admin",
        repo_id=world.repos["admin"],
        kind="calibre-library",
        config={"path": str(root)},
        credentials={},
    )
    assert made.status_code == 201, made.text
    connection = made.json()["id"]
    assert world.sync(connection, "admin")["status"] == "done"
    (record,) = world.settle(connection, "admin")
    assert record["status"] == "imported", record
    book = world.client.get(f"/api/v1/books/{record['book_id']}", headers=world.h("admin")).json()
    assert book["title"] == "Left Hand"
    assert [f["format"] for f in book["files"]] == ["epub"]

    # A new format in Calibre: a re-sync adds it to the same book.
    conn = sqlite3.connect(root / "metadata.db")
    conn.execute(
        "INSERT INTO data (book, format, uncompressed_size, name)"
        " VALUES (1, 'PDF', 10, 'Left Hand')"
    )
    conn.execute("UPDATE books SET last_modified = '2030-01-01 00:00:00+00:00'")
    conn.commit()
    conn.close()
    (folder / "Left Hand.pdf").write_bytes(b.pdf())
    assert world.sync(connection, "admin")["status"] == "done"
    # A PDF's own metadata is weak, so the repo's rule asks for a review: the import never
    # approves what the repo wouldn't.
    (record,) = world.records(connection, "admin")
    item = world.wait_item(record["item_id"], "needs_review", who="admin")
    assert item["book_id"] == record["book_id"]
    approved = world.client.post(
        f"/api/v1/ingest/{record['item_id']}/approve", headers=world.h("admin"), json={}
    )
    assert approved.status_code == 200, approved.text
    (record,) = world.settle(connection, "admin")
    book = world.client.get(f"/api/v1/books/{record['book_id']}", headers=world.h("admin")).json()
    assert sorted(f["format"] for f in book["files"]) == ["epub", "pdf"]
    assert len(world.books("admin")) == 1


ST = "https://storyteller.example"
ST_TOKEN = "st_0123456789abcdefsecret"


def mock_storyteller(router: respx.Router) -> None:
    def st(name: str) -> Any:
        return fixture_json(f"storyteller/{name}")

    def files(request: httpx.Request) -> httpx.Response:
        fmt = request.url.params["format"]
        if fmt == "audiobook" and request.url.path.endswith("7a80/files"):
            tracks = b.zip_bytes([("01 Loomings.mp3", MP3), ("02 The Carpet-Bag.mp3", MP3)])
            return httpx.Response(200, content=tracks, headers={"Content-Type": "application/zip"})
        if fmt == "audiobook":
            return httpx.Response(200, content=b.m4b(), headers={"Content-Type": "audio/mp4"})
        # Each book its own bytes: the same file in two books would be a duplicate to review.
        book = EPUB if request.url.path.endswith("7a80/files") else b.epub2()
        return httpx.Response(200, content=book, headers={"Content-Type": "application/epub+zip"})

    router.get(f"{ST}/api/v2/server/details").respond(json=st("details.json"))
    router.get(f"{ST}/api/v2/user").respond(json=st("user.json"))
    router.get(f"{ST}/api/v2/users").respond(json=st("users.json"))
    books = st("books.json")
    router.get(f"{ST}/api/v2/books").mock(
        side_effect=lambda request: httpx.Response(
            200, json=books if request.url.params.get("offset") == "0" else []
        )
    )
    router.get(url__regex=rf"{ST}/api/v2/books/[0-9a-f-]+/files").mock(side_effect=files)
    router.get(url__regex=rf"{ST}/api/v2/images/.*").respond(
        content=jpeg(), headers={"Content-Type": "image/jpeg"}
    )


def test_storyteller_import_brings_read_along_audio_tracks_and_progress(world: World) -> None:
    made = world.create(
        kind="storyteller", config={"url": ST}, credentials={"token": ST_TOKEN}, name="ST"
    )
    assert made.status_code == 201, made.text
    connection = made.json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_storyteller(router)
        job = world.sync(connection)
        assert job["status"] == "done", job
        rows = world.settle(connection)
    assert {r["status"] for r in rows} == {"imported"}, rows
    moby = next(r for r in rows if r["source_id"].endswith("7a80"))
    book = world.client.get(f"/api/v1/books/{moby['book_id']}", headers=world.h("ann")).json()
    formats = sorted(f["format"] for f in book["files"])
    # The aligned EPUB 3 and the plain one, and the zipped tracks unpacked.
    assert formats == ["epub", "epub", "mp3", "mp3"], book["files"]
    # The aligned EPUB 3 (Media Overlays) asks for the book's read-along sync map.
    builds = [j for j in db_rows(world.settings, Job) if j.kind == "sync_map"]
    assert any(j.params.get("book_id") == moby["book_id"] for j in builds), builds
    progress = db_rows(world.settings, ImportProgress)
    assert len(progress) == 2
    assert {str(p.user_id) for p in progress} == {world.ids["ann"]}
    assert any(p.finished for p in progress)


# -- security review fixes ---------------------------------------------------------------------


def _sealed(world: World) -> dict[str, str]:
    from echobook_server.imports.connections import unseal
    from echobook_server.security.crypto import SecretBox, load_master_key

    (row,) = db_rows(world.settings, ImportConnection)
    box = SecretBox(load_master_key(None, world.settings.data_dir))
    return unseal(box, row.secrets_sealed)


def test_a_new_url_never_gets_the_old_credentials(world: World) -> None:
    connection = world.create().json()["id"]

    def patch(body: dict[str, Any]) -> Any:
        return world.client.patch(
            f"/api/v1/imports/{connection}", headers=world.h("ann"), json=body
        )

    # An empty credentials object is not "the credentials again".
    moved = patch({"config": {"url": "https://other.example"}, "credentials": {}})
    assert moved.status_code == 422 and "credentials again" in moved.text
    assert _sealed(world) == {"token": TOKEN}
    # Same URL: nothing to re-enter.
    assert patch({"name": "Renamed", "credentials": {}}).status_code == 200
    assert _sealed(world) == {"token": TOKEN}


def test_a_partial_resupply_drops_the_other_credentials(world: World) -> None:
    made = world.create(
        kind="booklore",
        config={"url": "https://booklore.example", "username": "reader"},
        credentials={"token": "booklore-token", "password": "booklore-password"},
    )
    assert made.status_code == 201, made.text
    moved = world.client.patch(
        f"/api/v1/imports/{made.json()['id']}",
        headers=world.h("ann"),
        json={"config": {"url": "https://elsewhere.example"}, "credentials": {"password": "new"}},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["credentials"] == ["password"]
    assert _sealed(world) == {"password": "new"}


def test_moving_a_connection_forgets_its_records_and_needs_both_repos(world: World) -> None:
    # bob manages ann's repo through a share, and has his own repo.
    world.client.post(
        f"/api/v1/storage/{world.location}/grants",
        headers=world.h("admin"),
        json={"user_id": world.ids["bob"]},
    )
    bobs = world.client.post(
        "/api/v1/repos",
        headers=world.h("bob"),
        json={"name": "bob books", "location_id": world.location},
    ).json()["id"]
    world.client.patch(f"/api/v1/repos/{bobs}", headers=world.h("bob"), json={"auto_approve": True})
    share = world.client.post(
        f"/api/v1/repos/{world.repos['ann']}/shares",
        headers=world.h("ann"),
        json={"username": "bob", "permission": "manage"},
    ).json()["id"]
    connection = world.create("bob", repo_id=world.repos["ann"]).json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection, "bob")["status"] == "done"
        (record,) = world.settle(connection, "bob")
    old_book = record["book_id"]
    assert old_book is not None

    # Removed from ann's repo, bob can't point the connection elsewhere to reach its books.
    world.client.delete(
        f"/api/v1/repos/{world.repos['ann']}/shares/{share}", headers=world.h("ann")
    )
    refused = world.client.patch(
        f"/api/v1/imports/{connection}", headers=world.h("bob"), json={"repo_id": bobs}
    )
    assert refused.status_code in (403, 404), refused.text

    # With both, the move forgets the records: a re-sync only ever adds to the new repo.
    world.client.post(
        f"/api/v1/repos/{world.repos['ann']}/shares",
        headers=world.h("ann"),
        json={"username": "bob", "permission": "manage"},
    )
    moved = world.client.patch(
        f"/api/v1/imports/{connection}", headers=world.h("bob"), json={"repo_id": bobs}
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["cursor"] is None and world.records(connection, "bob") == []
    before = world.client.get(f"/api/v1/books/{old_book}", headers=world.h("ann")).json()
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection, "bob")["status"] == "done"
        (record,) = world.settle(connection, "bob")
    assert record["book_id"] != old_book
    after = world.client.get(f"/api/v1/books/{old_book}", headers=world.h("ann")).json()
    assert len(after["files"]) == len(before["files"])


def test_files_never_join_a_book_of_another_repo(world: World) -> None:
    """Defence in depth in organise: an item whose book_id names another repo's book fails."""
    import uuid as uuid_

    from sqlalchemy import update

    from echobook_server.models import IngestItem

    connection = world.create("admin", repo_id=world.repos["admin"]).json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection, "admin")["status"] == "done"
        (record,) = world.settle(connection, "admin")
    admins_book = uuid_.UUID(record["book_id"])
    world.client.patch(
        f"/api/v1/repos/{world.repos['ann']}", headers=world.h("ann"), json={"auto_approve": False}
    )
    started = world.client.post(
        "/api/v1/ingest",
        headers=world.h("ann"),
        json={
            "repo_id": world.repos["ann"],
            "name": "x",
            "files": [{"path": "x.epub", "size": len(EPUB)}],
        },
    ).json()
    item = started["id"]
    world.client.put(
        f"/api/v1/ingest/{item}/files/0",
        params={"offset": 0},
        content=EPUB,
        headers={**world.h("ann"), "Content-Type": "application/octet-stream"},
    )
    world.client.post(f"/api/v1/ingest/{item}/complete", headers=world.h("ann"))
    world.wait_item(item, "needs_review")

    async def point_elsewhere() -> None:
        engine = make_engine(world.settings.resolved_database_url())
        try:
            async with make_sessionmaker(engine)() as session:
                await session.execute(
                    update(IngestItem)
                    .where(IngestItem.id == uuid_.UUID(item))
                    .values(book_id=admins_book, status="needs_review")
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(point_elsewhere())
    world.client.post(f"/api/v1/ingest/{item}/approve", headers=world.h("ann"), json={})
    failed = world.wait_item(item, "failed", "done")
    assert failed["status"] == "failed" and "another repo" in failed["error"]
    book = world.client.get(f"/api/v1/books/{admins_book}", headers=world.h("admin")).json()
    assert len(book["files"]) == 3


def test_a_retried_old_import_cannot_run_beside_another(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{ABS}/api/me").respond(500)
        router.get(f"{ABS}/status").respond(500)
        old = world.sync(connection)
    assert old["status"] == "failed"
    worker = world.client.app.state.worker  # type: ignore[attr-defined]
    worker.slots = 0
    started = world.client.post(f"/api/v1/imports/{connection}/sync", headers=world.h("ann"))
    assert started.status_code == 202
    retried = world.client.post(f"/api/v1/jobs/{old['id']}/retry", headers=world.h("ann"))
    assert retried.status_code == 200, retried.text
    # The retried job counts as running for the guards too.
    world.client.post(f"/api/v1/jobs/{started.json()['job']['id']}/cancel", headers=world.h("ann"))
    assert (
        world.client.delete(f"/api/v1/imports/{connection}", headers=world.h("ann")).status_code
        == 409
    )
    assert (
        world.client.post(f"/api/v1/imports/{connection}/sync", headers=world.h("ann")).status_code
        == 409
    )
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        worker.slots = 2
        first = world.wait_job(started.json()["job"]["id"])
        second = world.wait_job(old["id"])
    assert first["status"] == "cancelled"
    assert second["status"] in ("done", "failed")


def test_a_retried_old_job_fails_while_another_is_queued(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{ABS}/api/me").respond(500)
        router.get(f"{ABS}/status").respond(500)
        old = world.sync(connection)
    worker = world.client.app.state.worker  # type: ignore[attr-defined]
    worker.slots = 0
    started = world.client.post(f"/api/v1/imports/{connection}/sync", headers=world.h("ann"))
    world.client.post(f"/api/v1/jobs/{old['id']}/retry", headers=world.h("ann"))
    job = world.client.get(f"/api/v1/jobs/{old['id']}", headers=world.h("ann")).json()
    # Run only the retried one first: it finds the new one queued and stops.
    world.client.post(f"/api/v1/jobs/{started.json()['job']['id']}/pause", headers=world.h("ann"))
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        worker.slots = 2
        second = world.wait_job(old["id"])
    assert job["status"] == "queued"
    assert second["status"] == "failed" and "another import" in second["message"]


def test_auto_approve_only_makes_approval_stricter(world: World) -> None:
    world.client.patch(
        f"/api/v1/repos/{world.repos['ann']}", headers=world.h("ann"), json={"auto_approve": False}
    )
    connection = world.create(config={"url": ABS, "auto_approve": True}).json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection)["status"] == "done"
        (record,) = world.records(connection)
        assert world.wait_item(record["item_id"], "needs_review")["status"] == "needs_review"
    world.client.patch(
        f"/api/v1/repos/{world.repos['admin']}",
        headers=world.h("admin"),
        json={"auto_approve": True},
    )
    strict = world.create(
        "admin", repo_id=world.repos["admin"], config={"url": ABS, "auto_approve": False}
    ).json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(strict, "admin")["status"] == "done"
        (record,) = world.records(strict, "admin")
        item = world.wait_item(record["item_id"], "needs_review", who="admin")
    assert item["status"] == "needs_review"


def test_folder_connections_stop_working_for_a_former_admin(world: World, roots: Path) -> None:
    library = roots / "Calibre Library"
    CalibreDb(library).close()
    made = world.client.post(
        "/api/v1/users",
        headers=world.h("admin"),
        json={"username": "root2", "password": PASSWORD, "is_admin": True},
    )
    assert made.status_code == 201, made.text
    root2 = made.json()["id"]
    if not made.json()["is_admin"]:
        world.client.patch(
            f"/api/v1/users/{root2}", headers=world.h("admin"), json={"is_admin": True}
        )
    world.tokens["root2"] = login(world.client, "root2", PASSWORD)
    world.client.post(
        f"/api/v1/storage/{world.location}/grants",
        headers=world.h("admin"),
        json={"user_id": root2},
    )
    repo = world.client.post(
        "/api/v1/repos",
        headers=world.h("root2"),
        json={"name": "r2", "location_id": world.location},
    ).json()["id"]
    connection = world.client.post(
        "/api/v1/imports",
        headers=world.h("root2"),
        json={
            "name": "Calibre",
            "kind": "calibre-library",
            "repo_id": repo,
            "config": {"path": str(library)},
        },
    )
    assert connection.status_code == 201, connection.text
    cid = connection.json()["id"]
    world.client.patch(f"/api/v1/users/{root2}", headers=world.h("admin"), json={"is_admin": False})
    tested = world.client.post(f"/api/v1/imports/{cid}/test", headers=world.h("root2")).json()
    assert tested["ok"] is False and "administrators" in tested["error"]
    preview = world.client.post(f"/api/v1/imports/{cid}/preview", headers=world.h("root2"))
    assert preview.status_code == 502
    job = world.sync(cid, "root2")
    assert job["status"] == "failed" and "administrators" in job["message"]


def test_preview_and_test_need_the_repo_still(world: World) -> None:
    share = world.client.post(
        f"/api/v1/repos/{world.repos['ann']}/shares",
        headers=world.h("ann"),
        json={"username": "bob", "permission": "manage"},
    ).json()["id"]
    connection = world.create("bob", repo_id=world.repos["ann"]).json()["id"]
    world.client.patch(
        f"/api/v1/repos/{world.repos['ann']}/shares/{share}",
        headers=world.h("ann"),
        json={"permission": "read"},
    )
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        preview = world.client.post(f"/api/v1/imports/{connection}/preview", headers=world.h("bob"))
        tested = world.client.post(f"/api/v1/imports/{connection}/test", headers=world.h("bob"))
    assert preview.status_code == 403
    assert tested.status_code == 403


@pytest.mark.parametrize(
    ("url", "expected"),
    [("http://127.0.0.1:9", "loopback"), ("http://169.254.169.254", "link-local")],
)
def test_imports_never_reach_the_server_itself(world: World, url: str, expected: str) -> None:
    connection = world.create(config={"url": url}).json()["id"]
    tested = world.client.post(f"/api/v1/imports/{connection}/test", headers=world.h("ann"))
    assert tested.json()["ok"] is False
    assert expected in tested.json()["error"], tested.json()


def test_admins_can_refuse_private_networks_for_imports(
    tmp_path: Path, database_url: str, roots: Path
) -> None:
    settings = Settings(  # type: ignore[call-arg]
        data_dir=tmp_path / "data",
        database_url=database_url,
        job_poll_seconds=0.05,
        import_roots=[roots],
        import_allow_private=False,
        _env_file=None,
    )
    with TestClient(create_app(settings)) as client:
        world = World(client, settings)
        connection = world.create(config={"url": "http://192.168.1.20:13378"}).json()["id"]
        tested = client.post(f"/api/v1/imports/{connection}/test", headers=world.h("ann"))
    assert tested.json()["ok"] is False
    assert "private network" in tested.json()["error"], tested.json()


def test_imported_progress_reaches_reading_progress_newest_wins(world: World) -> None:
    connection = world.create().json()["id"]
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection)["status"] == "done"
        (record,) = world.settle(connection)
    book = record["book_id"]

    def mine() -> dict[str, Any]:
        response = world.client.get(f"/api/v1/books/{book}/progress", headers=world.h("ann"))
        assert response.status_code == 200, response.text
        return dict(response.json())

    # The book arrived after the job saved the source's progress: it came along then.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if (
            world.client.get(f"/api/v1/books/{book}/progress", headers=world.h("ann")).status_code
            == 200
        ):
            break
        time.sleep(0.05)
    got = mine()
    # MariaDB's FLOAT is single precision, so allow a few milliseconds.
    assert got["percent"] == 0.25 and got["audio_seconds"] == pytest.approx(9000.125, abs=0.01)
    assert got["locator"] == {"type": "epub", "cfi": "epubcfi(/6/14!/4/2/1:0)"}
    assert got["device_name"] == "Import"

    # ann reads on here: an older source place doesn't overwrite hers.
    put = world.client.put(
        f"/api/v1/books/{book}/progress",
        headers=world.h("ann"),
        json={"percent": 0.5, "base_updated_at": got["updated_at"]},
    )
    assert put.status_code == 200, put.text
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router)
        assert world.sync(connection, full=True)["status"] == "done"
    assert mine()["percent"] == 0.5

    # A newer place on the source wins.
    with respx.mock(assert_all_called=False) as router:
        mock_abs(router, listened=(0.75, 4102444800000))  # 2100-01-01
        assert world.sync(connection)["status"] == "done"
    assert mine()["percent"] == 0.75
