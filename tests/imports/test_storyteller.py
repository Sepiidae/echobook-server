"""Storyteller reader, against responses trimmed from a Storyteller 3.0 server."""

import asyncio
import json
import os
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from echobook_server.imports import (
    AssetKind,
    AuthenticationFailed,
    Capability,
    MediaKind,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    UnsafeURL,
)
from echobook_server.imports.storyteller import StorytellerSource

from .helpers import Sink, collect, fixture, fixture_json, make_http

BASE = "https://storyteller.example"
TOKEN = "st_0123456789abcdefsecret"
MOBY = "0192f7a2-8d3e-7c61-a1b2-3c4d5e6f7a80"
WALDEN = "0192f7a2-8d3e-7c61-a1b2-3c4d5e6f7a81"


def source(**options: Any) -> StorytellerSource:
    return StorytellerSource(make_http(), BASE, token=Secret(TOKEN), **options)


def books_route(pages: list[Any]) -> respx.Route:
    route = respx.get(f"{BASE}/api/v2/books")
    route.side_effect = [httpx.Response(200, json=page) for page in pages]
    return route


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _books(src: StorytellerSource, **kw: Any) -> list[Any]:
    async with src:
        return await collect(src.books(**kw))


@respx.mock
def test_books_map_metadata_assets_and_read_along() -> None:
    route = books_route([fixture_json("storyteller/books.json")])
    books = run(_books(source(page_size=10)))
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.url.params["orderBy"] == "createdAt"
    assert request.url.params["offset"] == "0"

    moby, walden = books
    assert moby.source_id == MOBY
    assert moby.kind is MediaKind.MIXED
    assert moby.subtitle == "or, The Whale"
    assert [(c.name, c.role, c.sort_name) for c in moby.contributors] == [
        ("Herman Melville", "author", "Melville, Herman"),
        ("Stewart Wills", "narrator", "Wills, Stewart"),
        ("Rockwell Kent", "illustrator", "Kent, Rockwell"),
    ]
    assert [(s.name, s.index) for s in moby.series] == [("Sea Stories", "2")]
    assert moby.tags == ("Classics",)
    assert {(i.scheme, i.value) for i in moby.identifiers} == {
        ("isbn", "9780142437247"),
        ("asin", "B002V0QK4C"),
    }
    assert moby.published == "1851-10-18"
    assert moby.rating == 4.5
    assert moby.updated_at == datetime(2026, 11, 2, 18, 4, 11, tzinfo=UTC)
    assert ("storyteller.alignment_grade", "A") in moby.extra

    kinds = {a.kind: a for a in moby.assets}
    read_along = kinds[AssetKind.READ_ALONG]
    assert read_along.url == f"{BASE}/api/v2/books/{MOBY}/files?format=readaloud"
    assert read_along.media_type == "application/epub+zip"
    assert read_along.name == "Moby Dick (readaloud).epub"
    assert kinds[AssetKind.EBOOK].url.endswith("format=ebook")
    audio = kinds[AssetKind.AUDIO]
    assert audio.media_type == "application/zip"  # a folder of tracks is served zipped
    assert audio.name == "audio.zip"
    assert audio.duration == 88200.5
    assert moby.cover is not None
    # The aligned book's cover comes first.
    assert moby.cover.url == f"{BASE}/api/v2/images/{moby.cover.sha256}"
    assert moby.cover.sha256 is not None and moby.cover.sha256.startswith("cc11")

    # Alignment still processing: no read-along asset, but its ebook and audio come through.
    assert walden.kind is MediaKind.MIXED
    assert AssetKind.READ_ALONG not in {a.kind for a in walden.assets}
    walden_audio = next(a for a in walden.assets if a.kind is AssetKind.AUDIO)
    assert walden_audio.media_type == "audio/mp4"
    assert walden.published == "1854"
    assert walden.cover is None


@respx.mock
def test_paginates_by_offset_and_filters_by_since() -> None:
    page = fixture_json("storyteller/books.json")
    route = books_route([page[:1], page[1:], [], page[:1], page[1:], []])
    since = datetime(2026, 11, 1, tzinfo=UTC)
    books = run(_books(source(page_size=1), since=since))
    # Moby Dick changed on 2 November, Walden's readaloud on 6 November: both newer.
    assert [b.source_id for b in books] == [MOBY, WALDEN]
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "1", "2"]
    books = run(_books(source(page_size=1), since=datetime(2026, 11, 3, tzinfo=UTC)))
    assert [b.source_id for b in books] == [WALDEN]


@respx.mock
def test_other_library_ids_yield_nothing() -> None:
    route = respx.get(f"{BASE}/api/v2/books").respond(200, json=[])
    assert run(_books(source(), library_id="nope")) == []
    assert not route.called


@respx.mock
def test_a_server_repeating_the_same_page_is_stopped() -> None:
    page = fixture_json("storyteller/books.json")[:1]
    respx.get(f"{BASE}/api/v2/books").respond(200, json=page)
    with pytest.raises(PaginationLoop):
        run(_books(source(page_size=1)))


@respx.mock
def test_oversized_book_list_is_refused() -> None:
    respx.get(f"{BASE}/api/v2/books").respond(200, content=b"[" + b" " * 2048 + b"]")
    src = StorytellerSource(make_http(max_response_bytes=1024), BASE, token=Secret(TOKEN))
    src.http.max_json_bytes = 1024
    with pytest.raises(ResponseTooLarge):
        run(_books(src))


@respx.mock
def test_progress_from_positions_and_statuses() -> None:
    respx.get(f"{BASE}/api/v2/user").respond(200, content=fixture("storyteller/user.json"))
    books_route([fixture_json("storyteller/books.json")])

    async def scenario() -> list[Any]:
        async with source(page_size=10) as src:
            return await collect(src.progress())

    moby, walden = run(scenario())
    assert moby.user_id == "0192f7a2-0000-7000-8000-00000000aa01"
    assert moby.book_id == MOBY
    assert moby.fraction == pytest.approx(0.031)
    assert moby.position.seconds == 1204.5
    assert moby.position.locator is not None
    assert json.loads(moby.position.locator)["href"] == "OEBPS/chapter-003.xhtml"
    assert moby.updated_at == datetime.fromtimestamp(1793800000, UTC)
    assert not moby.finished
    assert walden.finished and walden.fraction == 1.0


@respx.mock
def test_reading_scoped_token_still_yields_progress() -> None:
    respx.get(f"{BASE}/api/v2/user").respond(403, json={"message": "API tokens can't be used"})
    books_route([fixture_json("storyteller/books.json")])

    async def scenario() -> list[Any]:
        async with source(page_size=10) as src:
            return await collect(src.progress())

    assert {p.user_id for p in run(scenario())} == {"me"}


@respx.mock
def test_check_reports_version_user_and_admin() -> None:
    respx.get(f"{BASE}/api/v2/server/details").respond(
        200, content=fixture("storyteller/details.json")
    )
    respx.get(f"{BASE}/api/v2/user").respond(200, content=fixture("storyteller/user.json"))
    info = run(source().check())
    assert info.name == "Pequod Library"
    assert info.version == "3.0.1"
    assert info.user == "ishmael"
    assert info.is_admin
    assert Capability.READ_ALONG in info.capabilities
    assert Capability.USERS in info.capabilities


@respx.mock
def test_bad_token_is_authentication_failed_without_the_token() -> None:
    respx.get(f"{BASE}/api/v2/server/details").respond(401, json={"message": "Not authenticated"})
    src = source()
    with pytest.raises(AuthenticationFailed) as caught:
        run(src.check())
    assert TOKEN not in str(caught.value)
    assert TOKEN not in repr(caught.value)
    assert TOKEN not in repr(src)
    assert TOKEN not in repr(src.http)
    assert TOKEN not in repr(vars(src))


def test_token_must_be_a_secret() -> None:
    with pytest.raises(TypeError):
        StorytellerSource(make_http(), BASE, token=TOKEN)  # type: ignore[arg-type]


@respx.mock
def test_authors_series_collections_and_users() -> None:
    respx.get(f"{BASE}/api/v2/creators").respond(200, content=fixture("storyteller/creators.json"))
    respx.get(f"{BASE}/api/v2/series").respond(200, content=fixture("storyteller/series.json"))
    respx.get(f"{BASE}/api/v2/collections").respond(
        200, content=fixture("storyteller/collections.json")
    )
    respx.get(f"{BASE}/api/v2/users").respond(200, content=fixture("storyteller/users.json"))
    books = fixture_json("storyteller/books.json")

    def by_collection(request: httpx.Request) -> httpx.Response:
        wanted = request.url.params["collection"]
        members = [b for b in books if any(c["uuid"] == wanted for c in b["collections"])]
        return httpx.Response(200, json=members)

    respx.get(f"{BASE}/api/v2/books").mock(side_effect=by_collection)

    async def scenario() -> tuple[Any, ...]:
        async with source(page_size=10) as src:
            return (
                await collect(src.authors()),
                await collect(src.series()),
                await collect(src.collections()),
                await collect(src.users()),
            )

    authors, series, collections, users = run(scenario())
    assert [(a.name, a.sort_name) for a in authors] == [("Herman Melville", "Melville, Herman")]
    assert [(s.name, s.description) for s in series] == [("Sea Stories", "Salt water.")]
    favourites, club = collections
    assert favourites.book_ids == (MOBY,)
    assert favourites.owner_id == "0192f7a2-0000-7000-8000-00000000aa01"
    assert club.book_ids == () and club.owner_id is None
    assert [(u.username, u.is_admin) for u in users] == [("ishmael", True), ("queequeg", False)]


@respx.mock
def test_users_without_permission_yield_nothing() -> None:
    respx.get(f"{BASE}/api/v2/users").respond(403)

    async def scenario() -> list[Any]:
        async with source() as src:
            return await collect(src.users())

    assert run(scenario()) == []


@respx.mock
def test_download_sends_the_token_to_the_source_only() -> None:
    books_route([fixture_json("storyteller/books.json")])
    epub = b"PK\x03\x04 aligned epub"
    files = respx.get(f"{BASE}/api/v2/books/{MOBY}/files").respond(
        200, content=epub, headers={"Content-Type": "application/epub+zip"}
    )

    async def scenario() -> Any:
        async with source(page_size=10) as src:
            book = (await collect(src.books()))[0]
            asset = next(a for a in book.assets if a.kind is AssetKind.READ_ALONG)
            sink = Sink()
            result = await src.download(asset, sink, max_bytes=1024)
            return result, bytes(sink.data)

    result, data = run(scenario())
    assert data == epub
    assert result.extension == ".epub"
    assert files.calls.last.request.url.params["format"] == "readaloud"
    assert files.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


@respx.mock
def test_redirect_to_another_host_is_refused() -> None:
    respx.get(f"{BASE}/api/v2/books").respond(
        302, headers={"Location": "https://evil.example/steal"}
    )
    evil = respx.get("https://evil.example/steal").respond(200, json=[])
    with pytest.raises(UnsafeURL):
        run(_books(source()))
    assert not evil.called


def test_download_url_on_another_host_is_refused() -> None:
    from echobook_server.imports import Asset

    async def scenario() -> None:
        async with source() as src:
            asset = Asset(kind=AssetKind.EBOOK, name="x.epub", url="https://evil.example/x.epub")
            await src.download(asset, Sink(), max_bytes=10)

    with pytest.raises(UnsafeURL):
        run(scenario())


@respx.mock
def test_hostile_values_are_dropped() -> None:
    hostile = fixture_json("storyteller/books.json")[0]
    hostile["ebook"]["cover"]["sha256"] = "../../etc/passwd"
    hostile["readaloud"]["cover"] = None
    hostile["audiobook"]["cover"] = None
    hostile["rating"] = 99
    hostile["series"] = [{"name": "X", "position": "NaN"}, {"name": None}]
    books_route([[hostile, {"uuid": "../x", "title": "bad id"}, "not an object"]])
    (book,) = run(_books(source(page_size=10)))
    assert book.cover is None
    assert book.rating is None
    assert [(s.name, s.index) for s in book.series] == [("X", None)]


@pytest.mark.live
@pytest.mark.skipif(
    not (
        os.environ.get("ECHOBOOK_LIVE_STORYTELLER_URL")
        and os.environ.get("ECHOBOOK_LIVE_STORYTELLER_TOKEN")
    ),
    reason="set ECHOBOOK_LIVE_STORYTELLER_URL and ECHOBOOK_LIVE_STORYTELLER_TOKEN",
)
def test_live_storyteller() -> None:
    async def scenario() -> None:
        src = StorytellerSource(
            make_http(),
            os.environ["ECHOBOOK_LIVE_STORYTELLER_URL"],
            token=Secret(os.environ["ECHOBOOK_LIVE_STORYTELLER_TOKEN"]),
        )
        async with src:
            info = await src.check()
            assert info.version
            async for book in src.books():
                assert book.title
                break

    asyncio.run(scenario())


PASSWORD = "call-me-ishmael-secret"
SESSION = "5b8f2c1e-session-token"


@respx.mock
def test_signs_in_with_username_and_password_once() -> None:
    login = respx.post(f"{BASE}/api/v2/token").respond(
        200, json={"access_token": SESSION, "expires_in": 864000000, "token_type": "bearer"}
    )
    route = books_route([fixture_json("storyteller/books.json")])
    src = StorytellerSource(make_http(), BASE, username="ishmael", password=Secret(PASSWORD))
    assert PASSWORD not in repr(src) and PASSWORD not in repr(vars(src))
    books = run(_books(src, library_id=None))
    assert len(books) == 2
    assert login.call_count == 1
    sent = login.calls.last.request
    assert sent.headers["Content-Type"].startswith("application/x-www-form-urlencoded")
    assert dict(httpx.QueryParams(sent.content.decode())) == {
        "usernameOrEmail": "ishmael",
        "password": PASSWORD,
    }
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {SESSION}"
    assert SESSION not in repr(src) and SESSION not in repr(src.http)


@respx.mock
def test_wrong_password_is_authentication_failed_without_the_password() -> None:
    respx.post(f"{BASE}/api/v2/token").respond(401)
    src = StorytellerSource(make_http(), BASE, username="ishmael", password=Secret(PASSWORD))
    with pytest.raises(AuthenticationFailed) as caught:
        run(src.check())
    assert PASSWORD not in str(caught.value) and PASSWORD not in repr(caught.value)


@respx.mock
def test_sign_in_without_a_token_in_the_answer_is_malformed() -> None:
    from echobook_server.imports import MalformedResponse

    respx.post(f"{BASE}/api/v2/token").respond(200, json={"token_type": "bearer"})
    src = StorytellerSource(make_http(), BASE, username="ishmael", password=Secret(PASSWORD))
    with pytest.raises(MalformedResponse):
        run(src.check())


def test_credentials_are_checked() -> None:
    with pytest.raises(ValueError):
        StorytellerSource(make_http(), BASE)
    with pytest.raises(ValueError):
        StorytellerSource(make_http(), BASE, username="ishmael")
    with pytest.raises(TypeError):
        StorytellerSource(make_http(), BASE, username="ishmael", password=PASSWORD)  # type: ignore[arg-type]
