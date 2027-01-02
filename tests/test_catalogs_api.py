"""/api/v1/catalogs: listing, admin switches, search and browse, details, proxied covers, and "add
to library" through the ingest pipeline. A fake transport answers for the catalog sites; nothing
reaches the network. Runs on every database (see conftest.py)."""

import gzip
import io
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from echobook_server.app import create_app
from echobook_server.catalogs import CatalogHttp, MemoryCache
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.library.metadata import BookMetadata, Contributor
from echobook_server.models import ServerSetting
from echobook_server.services import catalogs as catalog_service

from . import metadata_builders as b
from .catalogs.helpers import fixture
from .test_ingest import World

MIRROR = "https://gutenberg.pglaf.org/cache/epub/"
INDEX = MIRROR + "feeds/pg_catalog.csv.gz"
RDF = MIRROR + "1342/pg1342.rdf"
EPUB = MIRROR + "1342/pg1342-images-3.epub"
COVER = MIRROR + "1342/pg1342.cover.medium.jpg"


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (60, 90), (20, 90, 160)).save(out, "JPEG")
    return out.getvalue()


def _key(url: str) -> str:
    return str(httpx.URL(url).copy_with(query=None))


class FakeSites:
    """Answers catalog requests from a table of URL -> (status, body, content type)."""

    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, bytes, str]] = {}
        self.requests: list[httpx.Request] = []

    def add(self, url: str, body: bytes, content_type: str = "", status: int = 200) -> None:
        self.pages[_key(url)] = (status, body, content_type)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = _key(str(request.url))
        status, body, content_type = self.pages.get(url, (404, b"", "text/plain"))
        headers = {"Content-Type": content_type} if content_type else {}
        return httpx.Response(status, content=body, headers=headers)

    def count(self, url: str) -> int:
        return sum(1 for r in self.requests if _key(str(r.url)) == _key(url))


@pytest.fixture
def sites() -> FakeSites:
    fake = FakeSites()
    fake.add(RDF, fixture("gutenberg_1342.rdf"), "application/rdf+xml")
    fake.add(EPUB, b.epub3(), "application/epub+zip")
    fake.add(COVER, jpeg(), "image/jpeg")
    return fake


@pytest.fixture
def fast(tmp_path: Path, database_url: str) -> Settings:
    return Settings(  # type: ignore[call-arg]
        data_dir=tmp_path,
        database_url=database_url,
        job_poll_seconds=0.05,
        catalog_index_refresh_hours=0,
        _env_file=None,
    )


@pytest.fixture
def world(fast: Settings, sites: FakeSites) -> Iterator[World]:
    http = CatalogHttp(
        client=httpx.AsyncClient(transport=httpx.MockTransport(sites.handle)),
        cache=MemoryCache(),
        min_interval=0,
        max_attempts=1,
    )
    with TestClient(create_app(fast, catalog_http=http)) as client:
        yield World(client, fast)


def get(world: World, path: str, who: str = "ann", **params: Any) -> httpx.Response:
    return world.client.get(f"/api/v1/catalogs{path}", headers=world.h(who), params=params)


def load_index(world: World, sites: FakeSites) -> None:
    sites.add(INDEX, gzip.compress(fixture("pg_catalog.csv")), "application/gzip")
    refreshed = world.client.post("/api/v1/catalogs/gutenberg/refresh", headers=world.h("admin"))
    assert refreshed.status_code == 202, refreshed.text
    assert world.wait_job(refreshed.json()["id"], who="admin")["status"] == "done"


# -- listing and settings ------------------------------------------------------------------------


def test_catalogs_are_listed_and_admins_turn_them_off(world: World) -> None:
    assert get(world, "").status_code == 200
    listed = {c["slug"]: c for c in get(world, "").json()}
    assert set(listed) == {"gutenberg", "standard-ebooks", "librivox"}
    assert listed["librivox"]["kinds"] == ["audiobook"]
    assert listed["gutenberg"]["browsable"]
    assert not listed["standard-ebooks"]["full_catalog"] and listed["standard-ebooks"]["note"]

    assert get(world, "/settings").status_code == 403
    changed = world.client.put(
        "/api/v1/catalogs/settings",
        headers=world.h("admin"),
        json={"enabled": {"librivox": False}, "standard_ebooks_patron_email": "p@example.org"},
    )
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["enabled"] == {"gutenberg": True, "standard-ebooks": True, "librivox": False}
    assert body["standard_ebooks_patron"] is True
    assert "p@example.org" not in changed.text

    # Members no longer see it, nor reach it; administrators still see it, marked off.
    assert "librivox" not in {c["slug"] for c in get(world, "").json()}
    off = get(world, "/librivox/search", q="pride")
    assert off.status_code == 404 and "turned off" in off.json()["detail"]
    admin_view = {c["slug"]: c for c in get(world, "", who="admin").json()}
    assert admin_view["librivox"]["enabled"] is False
    assert admin_view["standard-ebooks"]["full_catalog"] is True

    # Other switches stay as they were; null removes the patron address.
    again = world.client.put(
        "/api/v1/catalogs/settings",
        headers=world.h("admin"),
        json={"standard_ebooks_patron_email": None},
    ).json()
    assert again["enabled"]["librivox"] is False
    assert again["standard_ebooks_patron"] is False
    bad = world.client.put(
        "/api/v1/catalogs/settings", headers=world.h("admin"), json={"enabled": {"nope": True}}
    )
    assert bad.status_code == 422


def test_the_patron_address_is_sealed_at_rest(world: World, fast: Settings) -> None:
    world.client.put(
        "/api/v1/catalogs/settings",
        headers=world.h("admin"),
        json={"standard_ebooks_patron_email": "patron@example.org"},
    )

    async def stored() -> str:
        engine = make_engine(fast.resolved_database_url())
        async with make_sessionmaker(engine)() as session:
            rows = (await session.scalars(select(ServerSetting))).all()
            text = repr([r.value for r in rows])
        await engine.dispose()
        return text

    import asyncio

    assert "patron@example.org" not in asyncio.run(stored())


# -- Gutenberg: index, search, browse, details, covers -------------------------------------------


def test_gutenberg_index_is_downloaded_by_a_job_then_searched(
    world: World, sites: FakeSites, fast: Settings
) -> None:
    # Before the catalog is here, a search queues its download and asks the client to wait.
    waiting = get(world, "/gutenberg/search", q="austen")
    assert waiting.status_code == 503 and waiting.headers["Retry-After"]
    status = get(world, "/settings", who="admin").json()["gutenberg_index"]
    assert status["refreshed_at"] is None

    sites.add(INDEX, gzip.compress(fixture("pg_catalog.csv")), "application/gzip")
    deadline = time.monotonic() + 30
    while get(world, "/gutenberg/search", q="austen").status_code != 200:
        assert time.monotonic() < deadline, "the index never arrived"
        time.sleep(0.05)
    assert (fast.data_dir / "catalogs" / "gutenberg" / "pg_catalog.csv.gz").is_file()
    status = get(world, "/settings", who="admin").json()["gutenberg_index"]
    assert status["books"] and status["refreshed_at"] and status["error"] is None

    page = get(world, "/gutenberg/search", q="austen").json()
    assert page["total"] == 4 and page["page"] == 1
    first = page["entries"][0]
    assert first["catalog"] == "gutenberg" and first["authors"] == ["Jane Austen"]
    assert first["cover"].startswith("/api/v1/catalogs/gutenberg/cover?")
    assert first["source_url"].startswith("https://www.gutenberg.org/ebooks/")
    assert "Project Gutenberg" in first["rights"]
    # Browsing lists the newest (highest numbered) books first.
    newest = get(world, "/gutenberg/search").json()["entries"]
    numbers = [int(e["id"]) for e in newest]
    assert numbers == sorted(numbers, reverse=True)
    # Searches read the index in memory: one download in all.
    assert sites.count(INDEX) == 1
    # Nothing went to www.gutenberg.org, which is for people only.
    assert all(not r.url.host.startswith("www.") for r in sites.requests)


def test_details_covers_and_signed_links(world: World, sites: FakeSites) -> None:
    detail = get(world, "/gutenberg/entries/1342")
    assert detail.status_code == 200, detail.text
    book = detail.json()
    assert book["title"] == "Pride and Prejudice"
    assert book["formats"][0] == {
        "url": EPUB,
        "media_type": "application/epub+zip",
        "size": book["formats"][0]["size"],
        "title": "EPUB3 (with images)",
        "extension": ".epub",
    }
    assert get(world, "/gutenberg/entries/99999999").status_code == 404
    assert get(world, "/gutenberg/entries/not-a-number").status_code == 404

    cover = world.client.get(book["cover"], headers=world.h("ann"))
    assert cover.status_code == 200
    assert cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["x-content-type-options"] == "nosniff"
    assert world.client.get(book["cover"], headers=world.h("ann")).status_code == 200
    assert sites.count(COVER) == 1  # cached
    assert world.client.get(book["cover"]).status_code == 401

    # Only links the server signed are fetched, and only images come back.
    forged = book["cover"].replace("cover.medium", "cover.small")
    assert world.client.get(forged, headers=world.h("ann")).status_code == 404
    link = world.client.app.state.catalogs.cover_link("gutenberg", MIRROR + "1342/pg1342.rdf")  # type: ignore[attr-defined]
    assert world.client.get(link, headers=world.h("ann")).status_code == 404
    elsewhere = world.client.app.state.catalogs.cover_link("gutenberg", "https://example.com/a.jpg")  # type: ignore[attr-defined]
    assert world.client.get(elsewhere, headers=world.h("ann")).status_code == 404
    assert not any(r.url.host == "example.com" for r in sites.requests)


def test_a_catalog_that_fails_is_a_bad_gateway(world: World, sites: FakeSites) -> None:
    sites.add(MIRROR + "77/pg77.rdf", b"", status=500)
    failed = get(world, "/gutenberg/entries/77")
    assert failed.status_code == 502


# -- add to library ----------------------------------------------------------------------------


def add(world: World, who: str = "ann", **body: Any) -> httpx.Response:
    payload = {"entry_id": "1342", "repo_id": world.repo, **body}
    return world.client.post("/api/v1/catalogs/gutenberg/add", headers=world.h(who), json=payload)


def test_add_to_library_downloads_and_goes_through_review(world: World) -> None:
    added = add(world)
    assert added.status_code == 202, added.text
    body = added.json()
    assert body["format"]["url"] == EPUB
    item = world.wait(body["item_id"], "needs_review")
    assert item["source"] == "catalog"
    assert item["formats"] == ["epub"]
    proposed = item["proposed"]
    # The catalog's curated metadata wins over the file's, and the catalog id is kept.
    assert proposed["title"] == "Pride and Prejudice"
    assert proposed["contributors"][0] == {
        "name": "Jane Austen",
        "sort_name": None,
        "role": "author",
    }
    assert proposed["identifiers"]["gutenberg"] == "1342"
    assert item["confidence"] >= 0.9
    detail = world.item(body["item_id"])
    assert "Project Gutenberg" in detail["detected"]["catalog"]["rights"]
    assert detail["detected"]["catalog"]["source_url"] == "https://www.gutenberg.org/ebooks/1342"
    download = world.wait_job(body["job_id"])
    assert download["status"] == "done" and download["kind"] == "catalog.add"

    # A catalog item takes no chunks and can't be "completed" by hand.
    chunk = world.chunk(body["item_id"], 0, 0, b"x")
    assert chunk.status_code == 404
    done = world.client.post(f"/api/v1/ingest/{body['item_id']}/complete", headers=world.h("ann"))
    assert done.status_code == 404

    assert world.approve(body["item_id"]).status_code == 200
    book = world.wait(body["item_id"], "done")["book_id"]
    assert world.book(book)["title"] == "Pride and Prejudice"


def test_add_checks_permissions_formats_and_space(world: World, fast: Settings) -> None:
    assert add(world, who="bob").status_code == 404  # bob can't see ann's repo
    world.share("bob", "read")
    assert add(world, who="bob").status_code == 403
    assert add(world, url="https://example.com/x.epub").status_code == 422
    assert add(world, repo_id=str(uuid.uuid4())).status_code == 404
    # A declared size over the space left is refused at once...
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"quota_bytes": 1000},
    )
    full = add(world)
    assert full.status_code == 413 and "quota" in full.json()["detail"]


def test_a_download_larger_than_the_space_left_fails_the_item(
    world: World, sites: FakeSites
) -> None:
    # Declared sizes can be wrong: the download itself stops at the space left.
    declared = get(world, "/gutenberg/entries/1342").json()["formats"][0]["size"]
    sites.add(EPUB, b"x" * (declared + 5000), "application/epub+zip")
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"quota_bytes": declared + 100},
    )
    added = add(world)
    assert added.status_code == 202, added.text
    item = world.wait(added.json()["item_id"], "failed")
    assert "space" in item["error"]
    job = world.wait_job(added.json()["job_id"])
    assert job["status"] == "failed" and "space" in job["message"]
    # Its reserved space is free again.
    del sites.pages[_key(EPUB)]
    sites.add(EPUB, b.epub3(), "application/epub+zip")
    assert add(world).status_code == 202


def test_a_missing_file_fails_with_a_message(world: World, sites: FakeSites) -> None:
    del sites.pages[_key(EPUB)]
    added = add(world)
    assert added.status_code == 202
    item = world.wait(added.json()["item_id"], "failed")
    assert "no longer offers" in item["error"]


def test_a_turned_off_catalog_takes_no_downloads(world: World) -> None:
    world.client.put(
        "/api/v1/catalogs/settings",
        headers=world.h("admin"),
        json={"enabled": {"gutenberg": False}},
    )
    assert add(world).status_code == 404
    assert get(world, "/gutenberg/entries/1342").status_code == 404


# -- units -------------------------------------------------------------------------------------


def test_catalog_hints_fill_the_proposal() -> None:
    meta = BookMetadata(
        title="pride_and_prejudice",
        contributors=[
            Contributor(name="Unknown", role="author"),
            Contributor(name="Hugh Thomson", role="illustrator"),
        ],
        subjects=["Fiction"],
        identifiers={"isbn": "123"},
    )
    merged = catalog_service.apply_hints(
        meta,
        {
            "catalog": "librivox",
            "id": "253",
            "title": "Pride and Prejudice",
            "authors": ["Jane Austen"],
            "narrators": ["Karen Savage"],
            "language": "en",
            "subjects": ["Romance", "Fiction"],
            "description": "A novel.",
        },
    )
    assert merged.title == "Pride and Prejudice"
    assert [(c.name, c.role) for c in merged.contributors] == [
        ("Jane Austen", "author"),
        ("Karen Savage", "narrator"),
        ("Hugh Thomson", "illustrator"),
    ]
    assert merged.subjects == ["Fiction", "Romance"]
    assert merged.identifiers == {"isbn": "123", "librivox": "253"}
    assert merged.language == "en" and merged.description == "A novel."
    # Nothing from the catalog: the file's metadata stays.
    assert catalog_service.apply_hints(meta, {}).contributors == meta.contributors


def test_the_periodic_refresh_is_queued_once_when_due(world: World, sites: FakeSites) -> None:
    from echobook_server.ingest.catalog import schedule_refresh

    app = world.client.app
    maker, box = app.state.sessionmaker, app.state.box  # type: ignore[attr-defined]
    portal = world.client.portal
    assert portal is not None
    sites.add(INDEX, gzip.compress(fixture("pg_catalog.csv")), "application/gzip")
    first = portal.call(schedule_refresh, maker, box, 24.0)
    assert first is not None
    assert world.wait_job(str(first), who="admin")["status"] == "done"
    # Refreshed just now: not due for another day (an admin may still ask for one).
    assert portal.call(schedule_refresh, maker, box, 24.0) is None
    assert portal.call(schedule_refresh, maker, box, 0.0) is not None
    # One is queued (or running) now: another is refused.
    again = world.client.post("/api/v1/catalogs/gutenberg/refresh", headers=world.h("admin"))
    assert again.status_code in (202, 409)
    member = world.client.post("/api/v1/catalogs/gutenberg/refresh", headers=world.h("ann"))
    assert member.status_code == 403


def test_standard_ebooks_browse_and_ids_with_slashes(world: World, sites: FakeSites) -> None:
    sites.add(
        "https://standardebooks.org/feeds/atom/new-releases",
        fixture("se_new_releases.atom"),
        "application/atom+xml",
    )
    newest = get(world, "/standard-ebooks/search")
    assert newest.status_code == 200, newest.text
    ids = [e["id"] for e in newest.json()["entries"]]
    assert "virginia-woolf/the-waves" in ids
    detail = get(world, "/standard-ebooks/entries/virginia-woolf/the-waves")
    assert detail.status_code == 200, detail.text
    assert detail.json()["title"] == "The Waves"
    assert all(f["media_type"] != "application/xhtml+xml" for f in detail.json()["formats"])
    found = get(world, "/standard-ebooks/search", q="waves").json()["entries"]
    assert [e["id"] for e in found] == ["virginia-woolf/the-waves"]
    # Older books need Patrons Circle access, and the answer says so.
    assert get(world, "/standard-ebooks/entries/jane-austen/emma").status_code == 404


def test_a_librivox_zip_becomes_an_audiobook_with_its_readers(
    world: World, sites: FakeSites
) -> None:
    import json

    book = json.loads(fixture("librivox_253.json"))["books"][0]
    sites.add(
        "https://librivox.org/api/feed/audiobooks/",
        fixture("librivox_253.json"),
        "application/json",
    )
    sites.add(
        "https://archive.org/metadata/pride_and_prejudice_librivox",
        fixture("archive_metadata.json"),
        "application/json",
    )
    sites.add(
        book["url_zip_file"],
        b.zip_bytes([("01.mp3", b.mp3()), ("02.mp3", b.mp3())]),
        "application/zip",
    )
    detail = get(world, "/librivox/entries/253").json()
    assert detail["kind"] == "audiobook" and detail["narrators"]
    added = world.client.post(
        "/api/v1/catalogs/librivox/add",
        headers=world.h("ann"),
        json={"entry_id": "253", "repo_id": world.repo, "url": book["url_zip_file"]},
    )
    assert added.status_code == 202, added.text
    item = world.wait(added.json()["item_id"], "needs_review")
    assert item["formats"] == ["mp3"]
    roles = {(c["name"], c["role"]) for c in item["proposed"]["contributors"]}
    assert ("Jane Austen", "author") in roles
    assert any(role == "narrator" for _, role in roles)
    assert item["proposed"]["identifiers"]["librivox"] == "253"
