"""BookLore reader. Fixtures are trimmed from BookLore v2.4.0's DTOs (Book, BookMetadata,
BookFile, Library, Shelf, BookMark, BookLoreUser, AuthorSummary)."""

import asyncio
import json
import os
from datetime import UTC, datetime

import httpx
import pytest
import respx

from echobook_server.imports import (
    AssetKind,
    AuthenticationFailed,
    Capability,
    CollectionKind,
    Forbidden,
    Identifier,
    MalformedResponse,
    MediaKind,
    ResponseTooLarge,
    Secret,
    SeriesRef,
    UnsafeURL,
)
from echobook_server.imports.booklore import BookloreSource
from echobook_server.imports.models import Asset

from .helpers import Sink, collect, fixture, make_http

BASE = "https://booklore.example"
PASSWORD = "hunter2-very-secret"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.jwt-secret-token"


def _json(name: str) -> httpx.Response:
    return httpx.Response(200, content=fixture(f"booklore/{name}.json"))


def mock_server(router: respx.Router) -> respx.Route:
    login = router.post(f"{BASE}/api/v1/auth/login").respond(
        200, json={"accessToken": TOKEN, "refreshToken": "refresh-secret"}
    )
    router.get(f"{BASE}/api/v1/users/me").mock(return_value=_json("me"))
    router.get(f"{BASE}/api/v1/version").respond(
        200, json={"current": "v2.4.0", "latest": "v2.4.0"}
    )
    router.get(f"{BASE}/api/v1/libraries").mock(return_value=_json("libraries"))
    router.get(f"{BASE}/api/v1/books").mock(return_value=_json("books"))
    router.get(f"{BASE}/api/v1/authors").mock(return_value=_json("authors"))
    router.get(f"{BASE}/api/v1/shelves").mock(return_value=_json("shelves"))
    router.get(f"{BASE}/api/v1/shelves/5/books").respond(200, json=[{"id": 11}])
    router.get(f"{BASE}/api/v1/shelves/6/books").respond(200, json=[{"id": 12}, {"id": 11}])
    router.get(f"{BASE}/api/v1/bookmarks/book/11").mock(return_value=_json("bookmarks_11"))
    router.get(f"{BASE}/api/v1/bookmarks/book/12").mock(return_value=_json("bookmarks_12"))
    router.get(f"{BASE}/api/v1/bookmarks/book/13").respond(200, json=[])
    router.get(f"{BASE}/api/v1/users").mock(return_value=_json("users"))
    return login


def source(http: object, **options: object) -> BookloreSource:
    return BookloreSource(
        http,  # type: ignore[arg-type]
        BASE,
        username="admin",
        password=Secret(PASSWORD),
        **options,  # type: ignore[arg-type]
    )


def test_needs_credentials() -> None:
    with pytest.raises(ValueError):
        BookloreSource(make_http(), BASE, username="admin")


@respx.mock
def test_check_logs_in_and_reports_admin() -> None:
    login = mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            info = await source(http).check()
        assert info.version == "v2.4.0"
        assert info.user == "admin"
        assert info.is_admin
        assert Capability.USERS in info.capabilities

    asyncio.run(scenario())
    assert json.loads(login.calls.last.request.content) == {
        "username": "admin",
        "password": PASSWORD,
    }
    me = respx.mock.routes  # the bearer token went on every later request
    assert all(
        call.request.headers.get("Authorization") == f"Bearer {TOKEN}"
        for route in me
        if route is not login
        for call in route.calls
    )


@respx.mock
def test_libraries() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            libraries = await collect(source(http).libraries())
        assert [(lib.source_id, lib.name, lib.kind) for lib in libraries] == [
            ("1", "Books", MediaKind.EBOOK),
            ("2", "Audiobooks", MediaKind.AUDIOBOOK),
        ]
        assert libraries[0].folders == ("/books",)

    asyncio.run(scenario())


@respx.mock
def test_books_map_metadata_files_and_covers() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            books = await collect(source(http).books())
        # The book whose id is a path is dropped: ids are put into URLs.
        assert [b.source_id for b in books] == ["11", "12", "13"]
        dune, hail_mary, paper = books

        assert dune.title == "Dune"
        assert dune.subtitle == "Book One"
        assert dune.kind == MediaKind.EBOOK
        assert dune.series == (SeriesRef("Dune", "1"),)
        assert [c.name for c in dune.contributors] == ["Frank Herbert"]
        assert Identifier("isbn", "9780441013593") in dune.identifiers
        assert Identifier("asin", "B00B7NPRY8") in dune.identifiers
        assert Identifier("goodreads", "44767458") in dune.identifiers
        assert Identifier("google", "B1hSG45JCX4C") in dune.identifiers
        assert dune.genres == ("Science Fiction",)
        assert dune.tags == ("classic",)
        assert dune.page_count == 612
        assert dune.published == "1965-08-01"
        assert dune.added_at == datetime(2026, 10, 1, 12, tzinfo=UTC)
        assert dune.updated_at is None
        assert [(a.kind, a.name, a.media_type, a.size, a.url) for a in dune.assets] == [
            (
                AssetKind.EBOOK,
                "Dune.epub",
                "application/epub+zip",
                1024 * 1024,
                f"{BASE}/api/v1/books/11/download",
            ),
            (
                AssetKind.EBOOK,
                "Dune.pdf",
                "application/pdf",
                4096 * 1024,
                f"{BASE}/api/v1/books/11/files/102/download",
            ),
            # A server-side path in a file name is reduced to its base name.
            (
                AssetKind.SUPPLEMENT,
                "map.pdf",
                "application/pdf",
                10 * 1024,
                f"{BASE}/api/v1/books/11/files/103/download",
            ),
        ]
        assert dune.cover is not None
        assert dune.cover.url == f"{BASE}/api/v1/media/book/11/cover"

        assert hail_mary.kind == MediaKind.AUDIOBOOK
        assert ("Ray Porter", "narrator") in [(c.name, c.role) for c in hail_mary.contributors]
        assert hail_mary.duration == 58200
        assert [(c.title, c.start, c.end) for c in hail_mary.chapters] == [
            ("Chapter 1", 0.0, 600.0),
            ("Chapter 2", 600.0, 1200.0),
        ]
        (audio,) = hail_mary.assets
        assert audio.kind == AssetKind.AUDIO
        assert audio.media_type == "application/zip"  # folder-based: BookLore zips it
        assert audio.name == "Project Hail Mary.zip"
        assert hail_mary.cover is not None
        assert hail_mary.cover.url == f"{BASE}/api/v1/media/book/12/audiobook-cover"

        assert paper.title == "A Paper Book"
        assert paper.assets == ()
        assert paper.cover is None
        assert ("physical", "true") in paper.extra

    asyncio.run(scenario())


@respx.mock
def test_books_filter_by_library() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            books = await collect(source(http).books("2"))
        assert [b.source_id for b in books] == ["12"]

    asyncio.run(scenario())


@respx.mock
def test_progress_is_the_users_own() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            progress = await collect(source(http).progress())
        assert [(p.user_id, p.book_id) for p in progress] == [("1", "11"), ("1", "12")]
        dune, hail_mary = progress
        assert dune.position.locator == "epubcfi(/6/14!/4/2/1:0)"
        assert dune.fraction == pytest.approx(0.425)
        assert not dune.finished
        assert dune.updated_at == datetime(2026, 12, 20, 8, 30, tzinfo=UTC)
        assert hail_mary.position.seconds == 650.0
        assert hail_mary.finished
        assert hail_mary.finished_at == datetime(2026, 12, 1, tzinfo=UTC)

    asyncio.run(scenario())


@respx.mock
def test_bookmarks() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            marks = await collect(source(http).bookmarks())
        # The bookmark with neither a CFI nor a time is dropped.
        assert [(m.book_id, m.title) for m in marks] == [("11", "The litany"), ("12", "Rocky")]
        assert marks[0].position.locator == "epubcfi(/6/10!/4/2/1:0)"
        assert marks[0].note == "fear is the mind-killer"
        assert marks[1].position.seconds == 90.5

    asyncio.run(scenario())


@respx.mock
def test_shelves_authors_and_users() -> None:
    mock_server(respx.mock)

    async def scenario() -> None:
        async with make_http() as http:
            src = source(http)
            shelves = await collect(src.collections())
            authors = await collect(src.authors())
            users = await collect(src.users())
        assert [(s.name, s.kind, s.owner_id, s.book_ids) for s in shelves] == [
            ("Favourites", CollectionKind.SHELF, "1", ("11",)),
            ("Club picks", CollectionKind.SHELF, None, ("12", "11")),
        ]
        assert authors[0].identifiers == (Identifier("asin", "B000APJ4CQ"),)
        assert authors[0].image is not None
        assert authors[0].image.url == f"{BASE}/api/v1/media/author/7/photo"
        assert authors[1].image is None
        assert [(u.username, u.is_admin, u.display_name) for u in users] == [
            ("admin", True, "Admin"),
            ("reader", False, "Reader"),
        ]

    asyncio.run(scenario())


@respx.mock
def test_users_need_an_admin() -> None:
    mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/users/me").respond(
        200, json={"id": 2, "username": "reader", "permissions": {"admin": False}}
    )
    everyone = respx.get(f"{BASE}/api/v1/users")

    async def scenario() -> None:
        async with make_http() as http:
            assert await collect(source(http).users()) == []

    asyncio.run(scenario())
    assert not everyone.called


@respx.mock
def test_downloads_send_the_token_the_way_each_endpoint_wants() -> None:
    mock_server(respx.mock)
    book = respx.get(f"{BASE}/api/v1/books/11/download").respond(
        200, content=b"PK epub", headers={"Content-Type": "application/octet-stream"}
    )
    cover = respx.get(f"{BASE}/api/v1/media/book/11/cover").respond(
        200, content=b"\xff\xd8jpeg", headers={"Content-Type": "image/jpeg"}
    )

    async def scenario() -> None:
        async with make_http() as http:
            src = source(http)
            books = await collect(src.books())
            epub, cover_asset = books[0].assets[0], books[0].cover
            assert cover_asset is not None
            sink = Sink()
            got = await src.download(epub, sink, max_bytes=1000)
            assert bytes(sink.data) == b"PK epub"
            assert got.extension == ".epub"
            got = await src.download(cover_asset, Sink(), max_bytes=1000)
            assert got.media_type == "image/jpeg"

    asyncio.run(scenario())
    assert book.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert "token" not in book.calls.last.request.url.params
    assert cover.calls.last.request.url.params["token"] == TOKEN


@respx.mock
def test_download_refuses_another_host() -> None:
    mock_server(respx.mock)
    elsewhere = respx.get("https://evil.example/steal")

    async def scenario() -> None:
        async with make_http() as http:
            asset = Asset(kind=AssetKind.EBOOK, name="x", url="https://evil.example/steal")
            with pytest.raises(UnsafeURL):
                await source(http).download(asset, Sink(), max_bytes=1000)

    asyncio.run(scenario())
    assert not elsewhere.called


@respx.mock
def test_download_is_capped() -> None:
    mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/books/11/download").respond(200, content=b"x" * 5000)

    async def scenario() -> None:
        async with make_http() as http:
            src = source(http)
            epub = (await collect(src.books()))[0].assets[0]
            with pytest.raises(ResponseTooLarge):
                await src.download(epub, Sink(), max_bytes=100)

    asyncio.run(scenario())


@respx.mock
def test_huge_book_list_is_refused() -> None:
    mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/books").respond(200, content=b"[" + b" " * 10_000 + b"]")

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(ResponseTooLarge):
                await collect(source(http, max_list_bytes=1000).books())

    asyncio.run(scenario())


@respx.mock
def test_wrong_password_and_secrets_stay_hidden() -> None:
    respx.post(f"{BASE}/api/v1/auth/login").respond(401, json={"message": "Bad credentials"})

    async def scenario() -> None:
        async with make_http() as http:
            src = source(http)
            assert PASSWORD not in repr(src)
            assert PASSWORD not in repr(vars(src))
            with pytest.raises(AuthenticationFailed) as caught:
                await src.check()
            assert PASSWORD not in str(caught.value)

    asyncio.run(scenario())


@respx.mock
def test_expired_token_logs_in_again_once() -> None:
    login = mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/libraries").mock(
        side_effect=[httpx.Response(401), _json("libraries")]
    )

    async def scenario() -> None:
        async with make_http() as http:
            libraries = await collect(source(http).libraries())
        assert len(libraries) == 2

    asyncio.run(scenario())
    assert login.call_count == 2


@respx.mock
def test_forbidden_does_not_log_in_again() -> None:
    login = mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/shelves").respond(403)

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(Forbidden):
                await collect(source(http).collections())

    asyncio.run(scenario())
    assert login.call_count == 1


@respx.mock
def test_an_access_token_alone_is_not_renewed_and_not_leaked() -> None:
    respx.get(f"{BASE}/api/v1/users/me").respond(401)
    login = respx.post(f"{BASE}/api/v1/auth/login")

    async def scenario() -> None:
        async with make_http() as http:
            src = BookloreSource(http, BASE, access_token=Secret(TOKEN))
            assert TOKEN not in repr(src)
            with pytest.raises(AuthenticationFailed) as caught:
                await src.check()
            assert TOKEN not in str(caught.value)

    asyncio.run(scenario())
    assert not login.called


@respx.mock
def test_a_non_list_answer_is_malformed() -> None:
    mock_server(respx.mock)
    respx.get(f"{BASE}/api/v1/libraries").respond(200, json={"content": []})

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(MalformedResponse):
                await collect(source(http).libraries())

    asyncio.run(scenario())


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ECHOBOOK_LIVE_BOOKLORE_URL"),
    reason="set ECHOBOOK_LIVE_BOOKLORE_URL, _USER and _PASSWORD",
)
def test_live_booklore() -> None:
    async def scenario() -> None:
        async with make_http() as http:
            src = BookloreSource(
                http,
                os.environ["ECHOBOOK_LIVE_BOOKLORE_URL"],
                username=os.environ["ECHOBOOK_LIVE_BOOKLORE_USER"],
                password=Secret(os.environ["ECHOBOOK_LIVE_BOOKLORE_PASSWORD"]),
            )
            info = await src.check()
            assert info.user
            await collect(src.libraries())
            async for book in src.books():
                assert book.title
                break

    asyncio.run(scenario())
