"""The OPDS catalog: the admin switch, app passwords over HTTP Basic, the feeds (checked against
the Atom/OPDS structure and read back with our own OPDS client parser), downloads, and the same
visibility as the library API."""

import base64
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as SafeET
import pytest
from fastapi.testclient import TestClient

from echobook_server.app import create_app
from echobook_server.catalogs.opds import parse_feed
from echobook_server.config import Settings

from . import metadata_builders as b
from .test_ingest import PASSWORD, World
from .test_ingest import fast as fast

A = "{http://www.w3.org/2005/Atom}"
OS = "{http://a9.com/-/spec/opensearch/1.1/}"
DCTERMS = "{http://purl.org/dc/terms/}"
THR = "{http://purl.org/syndication/thread/1.0}"
ACQ = "http://opds-spec.org/acquisition"
RFC3339 = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)$")
BASE = "http://testserver"


@pytest.fixture
def world(fast: Settings) -> Iterator[World]:
    with TestClient(create_app(fast)) as client:
        yield World(client, fast)


def basic(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def enable(world: World, on: bool = True) -> None:
    response = world.client.put(
        "/api/v1/opds/settings", headers=world.h("admin"), json={"enabled": on}
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is on


def app_password(world: World, who: str, name: str = "KOReader") -> dict[str, Any]:
    response = world.client.post(
        "/api/v1/me/app-passwords", headers=world.h(who), json={"name": name}
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def reader(world: World, who: str) -> dict[str, str]:
    created = app_password(world, who)
    return basic(created["username"], created["password"])


# -- structure checks ------------------------------------------------------------------------


def _one(parent: Element, tag: str) -> Element:
    found = parent.findall(tag)
    assert len(found) == 1, f"{parent.tag} needs exactly one {tag}, has {len(found)}"
    return found[0]


def _links(parent: Element) -> list[Element]:
    links = parent.findall(f"{A}link")
    for link in links:
        assert link.get("href"), "a link without href"
        assert link.get("rel"), "a link without rel"
        assert link.get("type"), f"link {link.get('rel')} without type"
    return links


def check_atom(body: bytes, kind: str) -> Element:
    """RFC 4287 and OPDS 1.2: what a feed and its entries must carry."""
    root: Element = SafeET.fromstring(body, forbid_dtd=True)
    assert root.tag == f"{A}feed"
    for tag in ("id", "title", "updated"):
        assert (_one(root, f"{A}{tag}").text or "").strip()
    assert RFC3339.match(_one(root, f"{A}updated").text or "")
    assert root.find(f"{A}author/{A}name") is not None  # feed-level author (RFC 4287 4.1.1)
    links = {link.get("rel"): link for link in _links(root)}
    assert "self" in links and "start" in links
    assert f"kind={kind}" in (links["self"].get("type") or "")
    assert "profile=opds-catalog" in (links["start"].get("type") or "")
    ids = []
    for entry in root.findall(f"{A}entry"):
        for tag in ("id", "title", "updated"):
            assert (_one(entry, f"{A}{tag}").text or "").strip()
        assert RFC3339.match(_one(entry, f"{A}updated").text or "")
        ids.append(_one(entry, f"{A}id").text)
        entry_links = _links(entry)
        has_content = entry.find(f"{A}content") is not None
        assert has_content or any(x.get("rel") == "alternate" for x in entry_links)
        if kind == "navigation":
            assert any("profile=opds-catalog" in (x.get("type") or "") for x in entry_links)
        else:
            acquisitions = [x for x in entry_links if (x.get("rel") or "").startswith(ACQ)]
            assert acquisitions, "an acquisition entry without acquisition links"
            for x in acquisitions:
                assert int(x.get("length") or "0") > 0
    assert len(ids) == len(set(ids)), "entry ids repeat"
    return root


def feed(world: World, headers: dict[str, str], url: str, kind: str) -> Element:
    response = world.client.get(url, headers=headers)
    assert response.status_code == 200, (url, response.text)
    assert response.headers["content-type"].startswith("application/atom+xml")
    assert f"kind={kind}" in response.headers["content-type"]
    return check_atom(response.content, kind)


def hrefs(root: Element, rel: str | None = None) -> list[str]:
    return [
        link.get("href") or ""
        for entry in root.findall(f"{A}entry")
        for link in entry.findall(f"{A}link")
        if rel is None or link.get("rel") == rel
    ]


def titles(root: Element) -> list[str]:
    """Entry titles without subtitles ("The Hobbit: There and Back Again")."""
    return [(e.findtext(f"{A}title") or "").split(":")[0] for e in root.findall(f"{A}entry")]


# -- the switch and app passwords ------------------------------------------------------------


def test_off_by_default_and_only_admins_switch_it(world: World) -> None:
    creds = reader(world, "ann")
    assert world.client.get("/opds", headers=creds).status_code == 404
    assert world.client.get("/opds/v2").status_code == 404
    status = world.client.get("/api/v1/opds/settings", headers=world.h("ann")).json()
    assert status == {"enabled": False, "feed_path": "/opds", "feed_v2_path": "/opds/v2"}
    refused = world.client.put(
        "/api/v1/opds/settings", headers=world.h("ann"), json={"enabled": True}
    )
    assert refused.status_code == 403
    enable(world)
    anonymous = world.client.get("/opds")
    assert anonymous.status_code == 401
    assert anonymous.headers["www-authenticate"].startswith("Basic ")
    assert world.client.get("/opds", headers=creds).status_code == 200
    enable(world, False)
    assert world.client.get("/opds", headers=creds).status_code == 404


def test_app_passwords_lifecycle(world: World) -> None:
    enable(world)
    created = app_password(world, "ann", "  Kobo   shelf ")
    assert created["name"] == "Kobo shelf" and created["scopes"] == ["opds"]
    assert created["username"] == "ann" and created["last_used_at"] is None
    assert re.fullmatch(r"([a-z2-9]{4}-){5}[a-z2-9]{4}", created["password"])
    listed = world.client.get("/api/v1/me/app-passwords", headers=world.h("ann")).json()
    assert [p["id"] for p in listed] == [created["id"]]
    assert "password" not in listed[0]
    # Nobody else sees or revokes it.
    assert world.client.get("/api/v1/me/app-passwords", headers=world.h("bob")).json() == []
    gone = world.client.delete(f"/api/v1/me/app-passwords/{created['id']}", headers=world.h("bob"))
    assert gone.status_code == 404

    raw = created["password"]
    assert world.client.get("/opds", headers=basic("ann", raw)).status_code == 200
    # Typed on an e-reader: capitals, spaces, no dashes.
    typed = raw.replace("-", " ").upper()
    assert world.client.get("/opds", headers=basic("ANN", typed)).status_code == 200
    used = world.client.get("/api/v1/me/app-passwords", headers=world.h("ann")).json()[0]
    assert used["last_used_at"] is not None
    # The account password never works over Basic, and one user's app password isn't another's.
    assert world.client.get("/opds", headers=basic("ann", PASSWORD)).status_code == 401
    assert world.client.get("/opds", headers=basic("bob", raw)).status_code == 401
    assert world.client.get("/opds", headers={"Authorization": "Basic !!"}).status_code == 401
    # ...and an app password opens nothing in the API.
    api = world.client.get("/api/v1/me", headers=basic("ann", raw))
    assert api.status_code == 401
    # A Bearer access token reads the feeds too.
    assert world.client.get("/opds", headers=world.h("ann")).status_code == 200

    revoked = world.client.delete(
        f"/api/v1/me/app-passwords/{created['id']}", headers=world.h("ann")
    )
    assert revoked.status_code == 204
    assert world.client.get("/opds", headers=basic("ann", raw)).status_code == 401

    bad = world.client.post("/api/v1/me/app-passwords", headers=world.h("ann"), json={"name": " "})
    assert bad.status_code == 422


def test_changing_the_password_revokes_app_passwords(world: World) -> None:
    enable(world)
    creds = reader(world, "ann")
    assert world.client.get("/opds", headers=creds).status_code == 200
    changed = world.client.post(
        "/api/v1/me/password",
        headers=world.h("ann"),
        json={"current_password": PASSWORD, "new_password": "a brand new secret"},
    )
    assert changed.status_code == 200, changed.text
    assert world.client.get("/opds", headers=creds).status_code == 401
    new = changed.json()
    assert world.client.get("/api/v1/me/app-passwords", headers=world.h("ann")).json() == []
    bearer = {"Authorization": f"Bearer {new['access_token']}"}
    assert world.client.get("/opds", headers=bearer).status_code == 200


def login_status(world: World, who: str, password: str) -> int:
    response = world.client.post("/api/v1/auth/login", json={"username": who, "password": password})
    return response.status_code


def test_guessing_locks_out_app_passwords_but_not_signing_in(world: World) -> None:
    enable(world)
    creds = reader(world, "cat")
    wrong = basic("cat", "not-the-app-password")
    statuses = [world.client.get("/opds", headers=wrong).status_code for _ in range(11)]
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429
    locked = world.client.get("/opds", headers=creds)
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    # A reader with a stale password locks out only app passwords, never the sign-in page.
    assert login_status(world, "cat", PASSWORD) == 200


def test_reader_traffic_never_resets_the_sign_in_count(world: World) -> None:
    """Someone guessing the account password can't hide behind the victim's reader app."""
    enable(world)
    creds = reader(world, "cat")
    for _ in range(9):
        assert login_status(world, "cat", "a wrong password") == 401
    for _ in range(5):
        assert world.client.get("/opds", headers=creds).status_code == 200
    assert login_status(world, "cat", "a wrong password") == 401  # the 10th
    assert login_status(world, "cat", "a wrong password") == 429  # locked, as without a reader
    assert world.client.get("/opds", headers=creds).status_code == 200  # readers carry on


def test_a_success_does_not_wipe_app_password_failures(world: World) -> None:
    enable(world)
    creds = reader(world, "cat")
    wrong = basic("cat", "not-the-app-password")
    for _ in range(9):
        assert world.client.get("/opds", headers=wrong).status_code == 401
    assert world.client.get("/opds", headers=creds).status_code == 200
    assert world.client.get("/opds", headers=wrong).status_code == 401  # the 10th failure
    assert world.client.get("/opds", headers=wrong).status_code == 429


# -- feeds -----------------------------------------------------------------------------------


def _library(world: World) -> dict[str, str]:
    return {
        "epub": world.add_book([("a.epub", b.epub3())]),
        "hobbit": world.add_book([("h.mp3", b.mp3())]),
        "pdf": world.add_book(
            [("p.pdf", b.pdf())],
            title="A Zebra Story",
            contributors=[{"name": "Zed Alpha", "role": "author"}],
            series=None,
        ),
    }


def test_opds_1_feeds_browse_and_validate(world: World) -> None:
    books = _library(world)
    enable(world)
    creds = reader(world, "ann")

    start = feed(world, creds, "/opds", "navigation")
    assert titles(start) == ["Recently added", "Fiction"]
    search_links = [x for x in start.findall(f"{A}link") if x.get("rel") == "search"]
    assert {x.get("type") for x in search_links} == {
        "application/opensearchdescription+xml",
        "application/atom+xml;profile=opds-catalog;kind=acquisition",
    }
    repo_href = hrefs(start)[1]
    assert repo_href == f"/opds/repos/{world.repo}"

    repo = feed(world, creds, repo_href, "navigation")
    assert titles(repo) == ["All books", "Recently added", "Authors", "Series"]
    assert next(x.get("rel") for x in repo.iter(f"{A}link") if "recent" in (x.get("href") or ""))
    up = [x for x in repo.findall(f"{A}link") if x.get("rel") == "up"]
    assert up and up[0].get("href") == "/opds"

    all_books = feed(world, creds, f"{repo_href}/books", "acquisition")
    assert titles(all_books) == ["The Hobbit", "The Left Hand of Darkness", "A Zebra Story"]
    assert _one(all_books, f"{OS}totalResults").text == "3"
    epub_entry = next(
        e for e in all_books.findall(f"{A}entry") if books["epub"] in (e.findtext(f"{A}id") or "")
    )
    assert epub_entry.findtext(f"{A}author/{A}name") == "Ursula K. Le Guin"
    assert (epub_entry.findtext(f"{DCTERMS}language") or "").startswith("en")
    acquisition = next(x for x in epub_entry.findall(f"{A}link") if x.get("rel") == ACQ)
    assert acquisition.get("type") == "application/epub+zip"
    rels = {x.get("rel") for x in epub_entry.findall(f"{A}link")}
    assert {"http://opds-spec.org/image", "http://opds-spec.org/image/thumbnail"} <= rels
    series_link = next(x for x in epub_entry.findall(f"{A}link") if x.get("rel") == "related")
    assert (series_link.get("title") or "").startswith("Hainish Cycle")

    recent = feed(world, creds, "/opds/recent", "acquisition")
    assert titles(recent)[0] == "A Zebra Story"  # newest first
    assert len(titles(recent)) == 3
    assert titles(feed(world, creds, f"{repo_href}/recent", "acquisition"))[0] == "A Zebra Story"

    authors = feed(world, creds, f"{repo_href}/authors", "navigation")
    names = titles(authors)
    assert "Zed Alpha" in names and "Andy Serkis" not in names  # narrators aren't authors
    zed = authors.findall(f"{A}entry")[names.index("Zed Alpha")]
    link = _one(zed, f"{A}link")
    assert link.get(f"{THR}count") == "1"
    assert titles(feed(world, creds, link.get("href") or "", "acquisition")) == ["A Zebra Story"]

    series = feed(world, creds, f"{repo_href}/series", "navigation")
    assert sorted(titles(series)) == ["Hainish Cycle", "Middle-earth"]
    middle = series.findall(f"{A}entry")[titles(series).index("Middle-earth")]
    middle_href = _one(middle, f"{A}link").get("href") or ""
    assert titles(feed(world, creds, middle_href, "acquisition")) == ["The Hobbit"]

    found = feed(world, creds, "/opds/search?q=zebra", "acquisition")
    assert titles(found) == ["A Zebra Story"]
    assert titles(feed(world, creds, f"{repo_href}/search?q=guin", "acquisition")) == [
        "The Left Hand of Darkness"
    ]
    assert titles(feed(world, creds, "/opds/search?q=", "acquisition")) == []

    description = world.client.get("/opds/search.xml", headers=creds)
    assert description.headers["content-type"].startswith("application/opensearchdescription+xml")
    root = SafeET.fromstring(description.content, forbid_dtd=True)
    assert root.tag == f"{OS}OpenSearchDescription"
    assert root.findtext(f"{OS}ShortName")
    template = _one(root, f"{OS}Url").get("template") or ""
    assert template == f"{BASE}/opds/search?q={{searchTerms}}"
    url = template.replace("{searchTerms}", "hobbit").removeprefix(BASE)
    assert titles(feed(world, creds, url, "acquisition")) == ["The Hobbit"]

    # Our own OPDS client reads what we publish.
    response = world.client.get(f"{repo_href}/books", headers=creds)
    parsed = parse_feed(response.content, f"{BASE}{repo_href}/books", "self")
    assert parsed.total == 3 and len(parsed.entries) == 3
    assert all(e.acquisitions and e.cover_url for e in parsed.entries if e.title != "A Zebra Story")
    assert parsed.search_url is not None


def test_pages_link_to_each_other(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from echobook_server.api import opds as opds_api

    _library(world)
    enable(world)
    creds = reader(world, "ann")
    monkeypatch.setattr(opds_api, "PAGE_SIZE", 2)
    url = f"/opds/repos/{world.repo}/books"
    first = feed(world, creds, url, "acquisition")
    links = {x.get("rel"): x.get("href") or "" for x in first.findall(f"{A}link")}
    assert "previous" not in links and links["next"].endswith("?page=2")
    assert _one(first, f"{OS}itemsPerPage").text == "2"
    second = feed(world, creds, links["next"], "acquisition")
    links2 = {x.get("rel"): x.get("href") or "" for x in second.findall(f"{A}link")}
    assert "next" not in links2 and links2["previous"] == url
    assert parse_qs(urlsplit(links2["self"]).query) == {"page": ["2"]}
    assert _one(second, f"{OS}startIndex").text == "3"
    assert len(titles(first)) + len(titles(second)) == 3


def test_acquisition_links_download_with_ranges(world: World) -> None:
    books = _library(world)
    enable(world)
    creds = reader(world, "ann")
    root = feed(world, creds, f"/opds/repos/{world.repo}/books", "acquisition")
    entry = next(
        e for e in root.findall(f"{A}entry") if books["hobbit"] in (e.findtext(f"{A}id") or "")
    )
    link = next(x for x in entry.findall(f"{A}link") if x.get("rel") == ACQ)
    href, length = link.get("href") or "", int(link.get("length") or 0)
    full = world.client.get(href, headers=creds)
    assert full.status_code == 200 and len(full.content) == length
    assert full.headers["content-type"] == "audio/mpeg"
    part = world.client.get(href, headers={**creds, "Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == full.content[10:20]
    assert part.headers["content-range"] == f"bytes 10-19/{length}"
    etag = full.headers["etag"]
    assert world.client.get(href, headers={**creds, "If-None-Match": etag}).status_code == 304
    thumb = next(
        x.get("href") or ""
        for x in entry.findall(f"{A}link")
        if x.get("rel") == "http://opds-spec.org/image/thumbnail"
    )
    picture = world.client.get(thumb, headers=creds)
    assert picture.status_code == 200 and picture.headers["content-type"].startswith("image/")
    assert world.client.get(href).status_code == 401
    # The same bytes as the library API's download.
    api = world.client.get(href.replace("/opds/", "/api/v1/"), headers=world.h("ann"))
    assert api.content == full.content


def test_opds_2_json(world: World) -> None:
    books = _library(world)
    enable(world)
    creds = reader(world, "ann")
    start = world.client.get("/opds/v2", headers=creds)
    assert start.status_code == 200
    assert start.headers["content-type"].startswith("application/opds+json")
    doc = start.json()
    assert doc["metadata"]["title"] == "EchoBook"
    rels = {link["rel"]: link for link in doc["links"]}
    assert rels["self"]["href"] == "/opds/v2" and rels["search"]["templated"] is True
    assert [n["title"] for n in doc["navigation"]] == ["Recently added", "Fiction"]
    assert all(n["href"].startswith("/opds/v2/") for n in doc["navigation"])

    repo = world.client.get(doc["navigation"][1]["href"], headers=creds).json()
    books_href = next(n["href"] for n in repo["navigation"] if n["title"] == "All books")
    page = world.client.get(books_href, headers=creds).json()
    assert page["metadata"]["numberOfItems"] == 3
    hobbit = next(
        p
        for p in page["publications"]
        if p["metadata"]["identifier"] == f"urn:uuid:{books['hobbit']}"
    )
    meta = hobbit["metadata"]
    assert meta["@type"] == "http://schema.org/Audiobook"
    assert meta["author"][0]["name"] == "J. R. R. Tolkien"
    assert meta["narrator"][0]["name"] == "Andy Serkis"
    assert meta["belongsTo"]["series"][0]["name"] == "Middle-earth"
    (acq,) = [link for link in hobbit["links"] if link["rel"] == ACQ]
    assert acq["rel"] == ACQ and acq["type"] == "audio/mpeg" and acq["properties"]["size"] > 0
    assert world.client.get(acq["href"], headers=creds).status_code == 200
    assert hobbit["images"]

    template = rels["search"]["href"]
    assert template == "/opds/v2/search{?query}"
    found = world.client.get("/opds/v2/search", params={"query": "zebra"}, headers=creds).json()
    assert [p["metadata"]["title"] for p in found["publications"]] == ["A Zebra Story"]
    # Our own client reads it too.
    raw = world.client.get(books_href, headers=creds).content
    assert len(parse_feed(raw, f"{BASE}{books_href}", "self").entries) == 3
    json.loads(raw)


# -- visibility ------------------------------------------------------------------------------


def test_the_feeds_see_what_the_library_api_sees(world: World) -> None:
    books = _library(world)
    enable(world)
    cat = reader(world, "cat")
    book = world.book(books["epub"])
    file_id = book["files"][0]["id"]
    hidden = [
        f"/opds/repos/{world.repo}",
        f"/opds/repos/{world.repo}/books",
        f"/opds/repos/{world.repo}/recent",
        f"/opds/repos/{world.repo}/authors",
        f"/opds/repos/{world.repo}/series",
        f"/opds/repos/{world.repo}/search?q=a",
        f"/opds/repos/{world.repo}/search.xml",
        f"/opds/v2/repos/{world.repo}/books",
        f"/opds/books/{books['epub']}/files/{file_id}",
        f"/opds/books/{books['epub']}/cover",
    ]
    for url in hidden:
        assert world.client.get(url, headers=cat).status_code == 404, url
    assert titles(feed(world, cat, "/opds", "navigation")) == ["Recently added"]
    assert titles(feed(world, cat, "/opds/recent", "acquisition")) == []
    assert titles(feed(world, cat, "/opds/search?q=hobbit", "acquisition")) == []

    world.share("cat", "read")
    for url in hidden:
        assert world.client.get(url, headers=cat).status_code == 200, url
    assert titles(feed(world, cat, "/opds", "navigation")) == ["Recently added", "Fiction"]
    assert len(titles(feed(world, cat, "/opds/recent", "acquisition"))) == 3

    # Revoking the share takes effect at the next request.
    (share,) = world.client.get(f"/api/v1/repos/{world.repo}/shares", headers=world.h("ann")).json()
    removed = world.client.delete(
        f"/api/v1/repos/{world.repo}/shares/{share['id']}", headers=world.h("ann")
    )
    assert removed.status_code == 204
    for url in hidden:
        assert world.client.get(url, headers=cat).status_code == 404, url

    # Ids from another repo, or made up, are 404 too.
    ann = reader(world, "ann")
    other = world.client.post(
        "/api/v1/repos",
        headers=world.h("ann"),
        json={"name": "Other", "location_id": world.location},
    ).json()["id"]
    authors = feed(world, ann, f"/opds/repos/{world.repo}/authors", "navigation")
    author_href = hrefs(authors)[0]
    wrong = author_href.replace(world.repo, other)
    assert world.client.get(wrong, headers=ann).status_code == 404
    bogus = f"/opds/books/{books['epub']}/files/{books['pdf']}"
    assert world.client.get(bogus, headers=ann).status_code == 404

    # A deactivated account's app passwords stop working.
    world.client.patch(
        f"/api/v1/users/{world.ids['ann']}", headers=world.h("admin"), json={"is_active": False}
    )
    assert world.client.get("/opds", headers=ann).status_code == 401
    # ...and reactivating the account doesn't bring them back.
    reactivated = world.client.patch(
        f"/api/v1/users/{world.ids['ann']}", headers=world.h("admin"), json={"is_active": True}
    )
    assert reactivated.status_code == 200
    assert world.client.get("/opds", headers=ann).status_code == 401
    tokens = world.client.post(
        "/api/v1/auth/login", json={"username": "ann", "password": PASSWORD}
    ).json()["tokens"]
    mine = {"Authorization": f"Bearer {tokens['access_token']}"}
    assert world.client.get("/api/v1/me/app-passwords", headers=mine).json() == []


def test_each_book_has_an_entry_document(world: World) -> None:
    books = _library(world)
    enable(world)
    creds = reader(world, "ann")
    root = feed(world, creds, f"/opds/repos/{world.repo}/books", "acquisition")
    entry = next(
        e for e in root.findall(f"{A}entry") if books["epub"] in (e.findtext(f"{A}id") or "")
    )
    alternate = next(x for x in entry.findall(f"{A}link") if x.get("rel") == "alternate")
    assert alternate.get("type") == "application/atom+xml;type=entry;profile=opds-catalog"
    href = alternate.get("href") or ""
    assert href == f"/opds/books/{books['epub']}"
    response = world.client.get(href, headers=creds)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/atom+xml;type=entry")
    document: Element = SafeET.fromstring(response.content, forbid_dtd=True)
    assert document.tag == f"{A}entry"
    for tag in ("id", "title", "updated"):
        assert (_one(document, f"{A}{tag}").text or "").strip()
    assert document.findtext(f"{A}id") == f"urn:uuid:{books['epub']}"
    assert any(x.get("rel") == ACQ for x in _links(document))

    v2 = world.client.get(f"/opds/v2/books/{books['epub']}", headers=creds)
    assert v2.headers["content-type"].startswith("application/opds+json")
    publication = v2.json()
    assert publication["metadata"]["identifier"] == f"urn:uuid:{books['epub']}"
    assert publication["links"][0] == {
        "rel": "self",
        "href": f"/opds/v2/books/{books['epub']}",
        "type": "application/opds+json",
    }

    cat = reader(world, "cat")
    assert world.client.get(href, headers=cat).status_code == 404
    assert world.client.get(f"/opds/books/{world.repo}", headers=creds).status_code == 404


def test_control_characters_never_reach_the_xml() -> None:
    from datetime import UTC, datetime

    from echobook_server.opds import (
        Contributor,
        Feed,
        Link,
        NavItem,
        Publication,
        atom,
        atom_entry,
        opensearch,
    )

    dirty = "Bell\x07 Book\x00 and\x1b Candle\x0b"
    now = datetime.now(UTC)
    book = Publication(
        id="urn:uuid:1",
        title=dirty,
        subtitle=dirty,
        updated=now,
        added=now,
        authors=[Contributor(dirty, "/opds/a")],
        narrators=[Contributor(dirty)],
        language=dirty,
        publisher=dirty,
        description=dirty,
        subjects=[dirty],
        series=dirty,
        series_href="/opds/s",
        acquisitions=[Link("/opds/f", ACQ, "application/epub+zip", dirty, 3)],
    )
    feed_ = Feed(
        id="urn:x",
        title=dirty,
        updated=now,
        kind="acquisition",
        self_href="/opds/x",
        start_href="/opds",
        navigation=[NavItem("urn:n", dirty, "/opds/n", "acquisition", summary=dirty)],
        publications=[book],
    )
    for body in (
        atom(feed_),
        atom_entry(book),
        opensearch(dirty, "/opds/search?q=\x01{searchTerms}"),
    ):
        root = SafeET.fromstring(body, forbid_dtd=True)  # would raise on a control character
        text = "".join(root.itertext()) + "".join(
            value for element in root.iter() for value in element.attrib.values()
        )
        assert "Bell Book and Candle" in text
        assert not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text)


def test_opensearch_follows_the_request_and_is_never_cached_shared(world: World) -> None:
    enable(world)
    creds = reader(world, "ann")
    for url in ("/opds/search.xml", f"/opds/repos/{world.repo}/search.xml"):
        plain = world.client.get(url, headers=creds)
        assert plain.headers["cache-control"].startswith("private")
        assert "Authorization" in plain.headers["vary"]
        assert "X-Forwarded-Proto" in plain.headers["vary"]
        secure = world.client.get(f"https://testserver{url}", headers=creds)
        template = _one(SafeET.fromstring(secure.content), f"{OS}Url").get("template") or ""
        assert template.startswith("https://testserver/opds/")


PSE = "http://vaemendis.net/opds-pse/stream"
PSE_COUNT = "{http://vaemendis.net/opds-pse/ns}count"


def test_comics_stream_page_by_page(world: World) -> None:
    comic = world.add_book([("c.cbz", b.cbz())])
    epub = world.add_book([("a.epub", b.epub3())])
    enable(world)
    creds = reader(world, "ann")
    root = feed(world, creds, f"/opds/repos/{world.repo}/books", "acquisition")
    entries_by_id = {e.findtext(f"{A}id"): e for e in root.findall(f"{A}entry")}
    entry = entries_by_id[f"urn:uuid:{comic}"]
    stream = next(x for x in entry.findall(f"{A}link") if x.get("rel") == PSE)
    assert stream.get("type") == "image/jpeg"
    assert stream.get(PSE_COUNT) == "3"
    template = stream.get("href") or ""
    assert template.endswith("/pages/{pageNumber}?width={maxWidth}")
    # Only comics stream, and OPDS 2.0 (which has no PSE) leaves it out.
    epub_rels = {x.get("rel") for x in entries_by_id[f"urn:uuid:{epub}"].findall(f"{A}link")}
    assert PSE not in epub_rels
    doc = world.client.get(f"/opds/v2/books/{comic}", headers=creds).json()
    assert all(link["rel"] != PSE for link in doc["links"])

    def page(n: int, **headers: str) -> Any:
        url = template.replace("{pageNumber}", str(n)).replace("{maxWidth}", "800")
        return world.client.get(url, headers={**creds, **headers})

    # Natural order, from 0: page1, page2, page10.
    first = page(0)
    assert first.status_code == 200, first.text
    assert first.headers["content-type"] == "image/jpeg"
    assert first.content.endswith(b"1")
    assert page(1).content.endswith(b"2") and page(2).content.endswith(b"10")
    assert page(3).status_code == 404
    part = page(2, Range="bytes=0-3")
    assert part.status_code == 206 and part.content == page(2).content[:4]
    assert page(0, **{"If-None-Match": first.headers["etag"]}).status_code == 304

    (epub_file,) = world.book(epub)["files"]
    not_comic = f"/opds/books/{epub}/files/{epub_file['id']}/pages/0"
    assert world.client.get(not_comic, headers=creds).status_code == 404
    assert page(0, Authorization=reader(world, "cat")["Authorization"]).status_code == 404
