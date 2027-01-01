"""Komga reader against respx fixtures trimmed from Komga 1.30 responses."""

import json
import os

import httpx
import pytest
import respx

from echobook_server.imports import (
    AssetKind,
    AuthenticationFailed,
    Capability,
    CollectionKind,
    Identifier,
    MediaKind,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    UnsafeURL,
)
from echobook_server.imports.komga import KomgaSource

from .helpers import Sink, collect, fixture, fixture_json, make_http, run

BASE = "https://komga.example"
KEY = "komga-secret-key-0123456789"


def source(**options: object) -> KomgaSource:
    return KomgaSource(make_http(), BASE, api_key=Secret(KEY), **options)  # type: ignore[arg-type]


def json_response(name: str) -> httpx.Response:
    return httpx.Response(200, json=fixture_json(f"komga/{name}"))


def paged(*names: str):  # type: ignore[no-untyped-def]
    """A side effect answering `?page=n` with the n-th fixture."""

    def answer(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "0"))
        return json_response(names[page])

    return answer


def mock_me(admin: bool = True) -> respx.Route:
    return respx.get(f"{BASE}/api/v2/users/me").mock(
        return_value=json_response("me_admin.json" if admin else "me_user.json")
    )


@respx.mock
def test_check_with_api_key_reads_version_and_admin() -> None:
    me = mock_me()
    respx.get(f"{BASE}/actuator/info").mock(return_value=json_response("actuator_info.json"))

    info = run(lambda: source().check())

    assert info.version == "1.30.3"
    assert info.is_admin
    assert info.user == "admin@example.org"
    assert Capability.USERS in info.capabilities
    assert me.calls.last.request.headers["X-API-Key"] == KEY


@respx.mock
def test_check_with_basic_auth_as_plain_user() -> None:
    me = mock_me(admin=False)
    src = KomgaSource(make_http(), BASE, username="reader@example.org", password=Secret("pw!"))

    info = run(src.check)

    assert not info.is_admin
    assert info.version is None
    assert Capability.USERS not in info.capabilities
    assert me.calls.last.request.headers["Authorization"].startswith("Basic ")


def test_needs_credentials() -> None:
    with pytest.raises(ValueError):
        KomgaSource(make_http(), BASE)


@respx.mock
def test_libraries_skip_ids_that_are_not_komga_ids() -> None:
    respx.get(f"{BASE}/api/v1/libraries").mock(return_value=json_response("libraries.json"))

    libraries = run(lambda: collect(source().libraries()))

    assert [(lib.source_id, lib.name, lib.kind) for lib in libraries] == [
        ("0AVRG3ZKQ3FPN", "Comics", MediaKind.COMIC),
        ("0AVRG4AAAAEBK", "Books", MediaKind.EBOOK),
    ]
    assert libraries[0].folders == ("/data/comics",)


@respx.mock
def test_series_are_listed_with_a_library_condition_and_stable_sort() -> None:
    route = respx.post(f"{BASE}/api/v1/series/list").mock(
        return_value=json_response("series_page0.json")
    )

    series = run(lambda: collect(source().series("0AVRG3ZKQ3FPN")))

    assert [s.name for s in series] == ["Saga"]
    assert series[0].book_count == 66
    assert series[0].cover is not None
    assert series[0].cover.url == f"{BASE}/api/v1/series/0AVRG5SER1ES1/thumbnail"
    request = route.calls.last.request
    assert json.loads(request.content) == {
        "condition": {"libraryId": {"operator": "is", "value": "0AVRG3ZKQ3FPN"}}
    }
    assert request.url.params.get_list("sort") == ["name,asc", "createdDate,asc"]


@respx.mock
def test_books_stream_across_pages_with_series_metadata() -> None:
    route = respx.post(f"{BASE}/api/v1/books/list").mock(
        side_effect=paged("books_page0.json", "books_page1.json")
    )
    series = respx.get(f"{BASE}/api/v1/series/0AVRG5SER1ES1").mock(
        return_value=json_response("series_1.json")
    )
    respx.get(f"{BASE}/api/v1/series/0AVRG5SER1ES2").mock(return_value=httpx.Response(404))

    books = run(lambda: collect(source(page_size=2).books()))

    assert [b.title for b in books] == ["Chapter One", "Chapter Two", "A Novel"]
    assert route.call_count == 2
    assert series.call_count == 1  # cached for the series' second book
    assert route.calls[0].request.url.params["sort"] == "url,asc"
    first = books[0]
    assert first.kind is MediaKind.COMIC
    assert first.series[0].name == "Saga" and first.series[0].index == "1"
    assert first.publisher == "Image" and first.language == "en"
    assert first.genres == ("Science Fiction",)
    assert [(c.name, c.role) for c in first.contributors] == [
        ("Brian K. Vaughan", "author"),
        ("Fiona Staples", "penciller"),
    ]
    assert first.identifiers == (Identifier("isbn", "9781607066019"),)
    assert first.extra == (("link:Image", "https://imagecomics.com/comics/series/saga"),)
    assert first.page_count == 30
    asset = first.assets[0]
    assert asset.kind is AssetKind.COMIC
    assert asset.name == "Saga 001.cbz"
    assert asset.url == f"{BASE}/api/v1/books/0AVRG6B00K001/file"
    assert first.cover is not None and first.cover.url.endswith("/0AVRG6B00K001/thumbnail")
    novel = books[2]
    assert novel.kind is MediaKind.EBOOK
    assert novel.series == ()  # a oneshot
    assert novel.publisher is None  # its series could not be read


@respx.mock
def test_books_since_skips_unchanged_ones() -> None:
    respx.post(f"{BASE}/api/v1/books/list").mock(
        side_effect=paged("books_page0.json", "books_page1.json")
    )
    respx.get(url__regex=rf"{BASE}/api/v1/series/.*").mock(
        return_value=json_response("series_1.json")
    )
    from datetime import UTC, datetime

    since = datetime(2026, 5, 15, tzinfo=UTC)
    books = run(lambda: collect(source(page_size=2).books(since=since)))

    assert [b.title for b in books] == ["Chapter Two", "A Novel"]


@respx.mock
def test_progress_pages_and_epub_locator() -> None:
    mock_me()
    route = respx.post(f"{BASE}/api/v1/books/list").mock(
        side_effect=paged("books_page0.json", "books_page1.json")
    )
    respx.get(f"{BASE}/api/v1/books/0AVRG6B00K003/progression").mock(
        return_value=json_response("progression.json")
    )

    progress = run(lambda: collect(source(page_size=2).progress()))

    body = json.loads(route.calls[0].request.content)
    assert body["condition"]["anyOf"][0] == {
        "readStatus": {"operator": "is", "value": "IN_PROGRESS"}
    }
    done, reading, epub = progress
    assert done.user_id == "0AVRGJ4MZ4MRX"
    assert done.finished and done.fraction == 1.0 and done.finished_at is not None
    assert reading.position.page == 12 and reading.fraction == pytest.approx(0.5)
    assert epub.fraction == pytest.approx(0.31)
    assert epub.position.locator is not None
    assert json.loads(epub.position.locator)["href"] == "OEBPS/chapter3.xhtml"


@respx.mock
def test_progress_without_a_saved_epub_position() -> None:
    mock_me()
    respx.post(f"{BASE}/api/v1/books/list").mock(return_value=json_response("books_page1.json"))
    respx.get(f"{BASE}/api/v1/books/0AVRG6B00K003/progression").mock(
        return_value=httpx.Response(204)
    )

    (epub,) = run(lambda: collect(source().progress()))

    assert epub.position.locator is None
    assert epub.position.page == 3


@respx.mock
def test_collections_and_read_lists() -> None:
    respx.get(f"{BASE}/api/v1/collections").mock(return_value=json_response("collections.json"))
    respx.get(f"{BASE}/api/v1/readlists").mock(return_value=json_response("readlists.json"))

    collections = run(lambda: collect(source().collections()))

    favourites, order = collections
    assert favourites.kind is CollectionKind.COLLECTION
    assert favourites.series_ids == ("0AVRG5SER1ES1",)  # the traversal id is dropped
    assert order.kind is CollectionKind.READING_LIST
    assert order.book_ids == ("0AVRG6B00K002", "0AVRG6B00K001")
    assert order.description == "Read these in order."


@respx.mock
def test_authors_are_deduplicated_across_roles() -> None:
    respx.get(f"{BASE}/api/v2/authors").mock(return_value=json_response("authors.json"))

    authors = run(lambda: collect(source().authors()))

    assert [a.name for a in authors] == ["Brian K. Vaughan", "Fiona Staples"]


@respx.mock
def test_users_need_an_admin() -> None:
    mock_me()
    respx.get(f"{BASE}/api/v2/users").mock(return_value=json_response("users.json"))

    users = run(lambda: collect(source().users()))

    assert [(u.username, u.is_admin) for u in users] == [
        ("admin@example.org", True),
        ("reader@example.org", False),
    ]


@respx.mock
def test_users_as_plain_user_yield_nothing() -> None:
    mock_me(admin=False)
    users_route = respx.get(f"{BASE}/api/v2/users")

    assert run(lambda: collect(source().users())) == []
    assert not users_route.called


@respx.mock
def test_download_sends_the_key_to_the_source_only() -> None:
    route = respx.get(f"{BASE}/api/v1/books/0AVRG6B00K001/file").mock(
        return_value=httpx.Response(
            200, content=b"PK\x03\x04cbz", headers={"Content-Type": "application/zip"}
        )
    )
    respx.post(f"{BASE}/api/v1/books/list").mock(
        side_effect=paged("books_page0.json", "books_page1.json")
    )
    respx.get(url__regex=rf"{BASE}/api/v1/series/.*").mock(
        return_value=json_response("series_1.json")
    )
    sink = Sink()

    async def scenario() -> None:
        src = source()
        book = (await collect(src.books()))[0]
        done = await src.download(book.assets[0], sink, max_bytes=1024)
        assert done.size == 7

    run(scenario)
    assert bytes(sink.data) == b"PK\x03\x04cbz"
    assert route.calls.last.request.headers["X-API-Key"] == KEY


# -- hostile servers ----------------------------------------------------------------------------


@respx.mock
def test_401_is_authentication_failed_without_the_key() -> None:
    respx.get(f"{BASE}/api/v2/users/me").mock(return_value=httpx.Response(401))

    with pytest.raises(AuthenticationFailed) as caught:
        run(lambda: source().check())

    assert KEY not in str(caught.value)
    assert caught.value.__cause__ is None


def test_credentials_are_not_in_repr() -> None:
    src = KomgaSource(make_http(), BASE, username="reader", password=Secret("hunter2"))
    keyed = source()

    for text in (
        repr(src),
        repr(keyed),
        repr(vars(src)),
        repr(vars(keyed)),
        repr(vars(keyed.http)),
    ):
        assert "hunter2" not in text
        assert KEY not in text
        assert "aHVudGVyMg" not in text  # the base64 of the password


@respx.mock
def test_a_page_repeated_forever_is_a_loop() -> None:
    # The server ignores `page` and always claims there is more.
    respx.post(f"{BASE}/api/v1/series/list").mock(
        return_value=httpx.Response(
            200,
            json={**fixture_json("komga/series_page0.json"), "last": False, "totalElements": 99},
        )
    )

    with pytest.raises(PaginationLoop):
        run(lambda: collect(source().series()))


@respx.mock
def test_oversized_json_is_refused() -> None:
    huge = b'{"content": [' + b" " * (2 * 1024 * 1024) + b"]}"
    respx.get(f"{BASE}/api/v1/collections").mock(return_value=httpx.Response(200, content=huge))
    src = KomgaSource(make_http(), BASE, api_key=Secret(KEY))
    src.http.max_json_bytes = 1024 * 1024

    with pytest.raises(ResponseTooLarge):
        run(lambda: collect(src.collections()))


def test_download_from_another_host_is_refused() -> None:
    from echobook_server.imports import Asset

    asset = Asset(kind=AssetKind.COMIC, name="x.cbz", url="https://evil.example/steal")

    with pytest.raises(UnsafeURL):
        run(lambda: source().download(asset, Sink(), max_bytes=10))


@respx.mock
def test_redirect_to_another_host_is_refused() -> None:
    respx.get(f"{BASE}/api/v1/books/0AVRG6B00K001/file").mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/x"})
    )
    evil = respx.get("https://evil.example/x")
    from echobook_server.imports import Asset

    asset = Asset(kind=AssetKind.COMIC, name="x.cbz", url=f"{BASE}/api/v1/books/0AVRG6B00K001/file")

    with pytest.raises(UnsafeURL):
        run(lambda: source().download(asset, Sink(), max_bytes=10))
    assert not evil.called


def test_fixture_files_are_json() -> None:
    for name in ("books_page0.json", "books_page1.json", "libraries.json"):
        json.loads(fixture(f"komga/{name}"))


# -- live ---------------------------------------------------------------------------------------


@pytest.mark.live
@pytest.mark.skipif(
    not (os.environ.get("ECHOBOOK_LIVE_KOMGA_URL") and os.environ.get("ECHOBOOK_LIVE_KOMGA_KEY")),
    reason="set ECHOBOOK_LIVE_KOMGA_URL and ECHOBOOK_LIVE_KOMGA_KEY",
)
def test_live_komga() -> None:
    async def scenario() -> None:
        src = KomgaSource(
            make_http(),
            os.environ["ECHOBOOK_LIVE_KOMGA_URL"],
            api_key=Secret(os.environ["ECHOBOOK_LIVE_KOMGA_KEY"]),
        )
        info = await src.check()
        assert info.user
        libraries = await collect(src.libraries())
        if libraries:
            async for book in src.books(libraries[0].source_id):
                assert book.title
                break

    run(scenario)
