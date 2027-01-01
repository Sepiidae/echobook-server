"""Kavita reader against respx fixtures trimmed from Kavita 0.9.2 responses."""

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
    CollectionKind,
    Identifier,
    MediaKind,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    SourceUnavailable,
    UnsafeURL,
)
from echobook_server.imports.kavita import KavitaSource
from echobook_server.imports.models import Asset

from .helpers import Sink, collect, fixture_json, make_http, run

BASE = "https://kavita.example"
API = f"{BASE}/api"
KEY = "8f1c6a52-kavita-auth-key"
JWT = "eyJhbGciOiJIUzI1NiJ9.session-token.signature"


def kavita(**options: Any) -> KavitaSource:
    return KavitaSource(make_http(), BASE, Secret(KEY), **options)


def data(name: str) -> Any:
    return fixture_json(f"kavita/{name}.json")


def pagination(total: int, page: int = 1, size: int = 100) -> dict[str, str]:
    header = {"currentPage": page, "itemsPerPage": size, "totalItems": total, "totalPages": 1}
    return {"Pagination": json.dumps(header)}


def mock_account(admin: bool = True) -> respx.Route:
    account = data("account")
    if not admin:
        account = {**account, "roles": ["Login"], "username": "reader", "id": 2}
    return respx.get(f"{API}/Account").respond(json=account)


def mock_series() -> respx.Route:
    series = data("series")
    return respx.post(f"{API}/Series/v2").respond(json=series, headers=pagination(len(series)))


def mock_series_details() -> None:
    for series_id in (10, 11):
        respx.get(f"{API}/Series/volumes", params={"seriesId": str(series_id)}).respond(
            json=data(f"volumes_{series_id}")
        )
        respx.get(f"{API}/Series/metadata", params={"seriesId": str(series_id)}).respond(
            json=data(f"metadata_{series_id}")
        )


@respx.mock
def test_check_uses_the_key_header_and_reports_the_account() -> None:
    route = mock_account()

    info = run(kavita().check)

    assert info.name == "Kavita"
    assert info.version == "0.9.2.0"
    assert info.user == "admin"
    assert info.is_admin
    assert Capability.USERS in info.capabilities
    request = route.calls.last.request
    assert request.headers["x-api-key"] == KEY
    assert KEY not in str(request.url)


@respx.mock
def test_non_admin_cannot_list_users() -> None:
    mock_account(admin=False)
    users = respx.get(f"{API}/Users")

    async def scenario() -> tuple[Any, list[Any]]:
        source = kavita()
        return await source.check(), await collect(source.users())

    info, listed = run(scenario)
    assert not info.is_admin
    assert Capability.USERS not in info.capabilities
    assert listed == []
    assert not users.called


@respx.mock
def test_older_kavita_falls_back_to_a_plugin_jwt() -> None:
    account = respx.get(f"{API}/Account")
    account.side_effect = [httpx.Response(401), httpx.Response(200, json=data("account"))]
    login = respx.post(f"{API}/Plugin/authenticate").respond(
        json={"username": "admin", "token": JWT, "kavitaVersion": "0.8.4.0", "apiKey": KEY}
    )

    info = run(kavita().check)

    assert info.user == "admin"
    assert login.calls.last.request.url.params["apiKey"] == KEY
    assert login.calls.last.request.url.params["pluginName"] == "EchoBook"
    assert account.calls.last.request.headers["Authorization"] == f"Bearer {JWT}"


@respx.mock
def test_bad_key_is_an_authentication_failure_that_never_names_the_key() -> None:
    respx.get(f"{API}/Account").respond(401)
    respx.post(f"{API}/Plugin/authenticate").respond(401)

    with pytest.raises(AuthenticationFailed) as caught:
        run(kavita().check)

    assert KEY not in str(caught.value)
    assert caught.value.__cause__ is None


@respx.mock
def test_server_errors_never_carry_the_key_or_token() -> None:
    account = respx.get(f"{API}/Account")
    account.side_effect = [httpx.Response(401), httpx.Response(200, json=data("account"))]
    respx.post(f"{API}/Plugin/authenticate").respond(json={"username": "admin", "token": JWT})
    respx.get(f"{API}/Library/libraries").respond(500)

    source = kavita()
    with pytest.raises(SourceUnavailable) as caught:
        run(lambda: collect(source.libraries()))

    assert caught.value.__cause__ is None
    for text in (str(caught.value), repr(source), repr(source.http)):
        assert KEY not in text
        assert JWT not in text


def test_repr_hides_credentials() -> None:
    source = kavita()
    assert KEY not in repr(source)
    assert KEY not in repr(source.__dict__)


@respx.mock
def test_libraries() -> None:
    mock_account()
    respx.get(f"{API}/Library/libraries").respond(json=data("libraries"))

    libraries = run(lambda: collect(kavita().libraries()))

    assert [(lib.source_id, lib.name, lib.kind) for lib in libraries] == [
        ("1", "Books", MediaKind.EBOOK),
        ("2", "Manga", MediaKind.COMIC),
    ]
    assert libraries[1].folders == ("/manga", "/more-manga")


@respx.mock
def test_books_are_chapters_with_series_metadata_and_files() -> None:
    mock_account()
    series = mock_series()
    mock_series_details()

    books = run(lambda: collect(kavita().books("1")))

    body = json.loads(series.calls.last.request.content)
    assert body["statements"] == [{"comparison": 5, "field": 19, "value": "1"}]
    assert series.calls.last.request.url.params["PageNumber"] == "1"

    by_id = {book.source_id: book for book in books}
    assert set(by_id) == {"1000", "1100", "1101", "1110"}

    novel = by_id["1000"]
    assert novel.title == "The Left Hand of Darkness"
    assert novel.kind == MediaKind.EBOOK
    assert novel.library_id == "1"
    assert [(c.name, c.role) for c in novel.contributors] == [("Ursula K. Le Guin", "author")]
    assert novel.series[0].name == "The Left Hand of Darkness"
    assert novel.series[0].index == "1"
    assert novel.series[0].source_id == "10"
    assert novel.publisher == "Ace Books"
    assert novel.published == "1969-03-01"
    assert novel.language == "en"
    assert novel.genres == ("Science Fiction",)
    assert novel.tags == ("Hainish Cycle",)
    assert Identifier("isbn", "9780441478125") in novel.identifiers
    assert Identifier("hardcover", "1234") in novel.identifiers
    assert novel.page_count == 300
    assert novel.updated_at == datetime(2026, 6, 1, 10, tzinfo=UTC)
    assert ("word_count", "98000") in novel.extra
    (epub,) = novel.assets
    assert epub.kind == AssetKind.EBOOK
    assert epub.name == "The Left Hand of Darkness.epub"
    assert epub.media_type == "application/epub+zip"
    assert epub.size == 412345
    assert epub.url == "api/Download/chapter?chapterId=1000"
    assert epub.path is None
    assert novel.cover is not None
    assert novel.cover.url == "api/Image/chapter-cover?chapterId=1000"

    manga = by_id["1100"]
    assert manga.kind == MediaKind.COMIC
    assert manga.title == "Yotsuba&! Vol. 1 Ch. 1"
    assert manga.series[0].index == "1"
    # Nothing on the chapter itself: the series metadata fills in.
    assert [c.name for c in manga.contributors] == ["Kiyohiko Azuma"]
    assert manga.publisher == "Yen Press"
    assert manga.published == "2003"
    assert ("age_rating", "Everyone") in manga.extra
    assert Identifier("anilist", "30104") in manga.identifiers
    assert Identifier("mal", "104") in manga.identifiers
    (cbz,) = manga.assets
    assert cbz.name == "Yotsuba&! v01 c001.cbz"  # a Windows path, reduced to its base name
    assert cbz.media_type == "application/vnd.comicbook+zip"
    assert cbz.kind == AssetKind.COMIC

    loose = by_id["1101"].assets[0]
    assert loose.name == "chapter-1101.zip"
    assert loose.media_type == "application/zip"
    assert loose.size == 300

    special = by_id["1110"]
    assert special.title == "Yotsuba&! Artbook"
    assert special.series[0].index is None
    assert special.assets[0].media_type == "application/pdf"


@respx.mock
def test_books_since_skips_unchanged_chapters_and_series() -> None:
    mock_account()
    mock_series()
    mock_series_details()

    since = datetime(2026, 10, 1, tzinfo=UTC)
    books = run(lambda: collect(kavita().books(since=since)))

    assert sorted(book.source_id for book in books) == ["1101", "1110"]


@respx.mock
def test_series_listing() -> None:
    mock_account()
    mock_series()
    mock_series_details()

    series = run(lambda: collect(kavita().series()))

    assert [(s.source_id, s.name, s.library_id) for s in series] == [
        ("10", "The Left Hand of Darkness", "1"),
        ("11", "Yotsuba&!", "2"),
    ]
    assert series[0].sort_name == "Left Hand of Darkness, The"
    assert series[0].description == "Series summary."
    assert series[0].cover is not None
    assert series[0].cover.url == "api/Image/series-cover?seriesId=10"


@respx.mock
def test_authors_are_writers_only() -> None:
    mock_account()
    people = respx.post(f"{API}/Person/all").respond(json=data("people"), headers=pagination(2))

    authors = run(lambda: collect(kavita().authors()))

    assert [a.name for a in authors] == ["Ursula K. Le Guin"]
    assert authors[0].identifiers == (
        Identifier("asin", "B000APEQ1M"),
        Identifier("hardcover", "ursula-k-le-guin"),
    )
    assert authors[0].image is not None
    body = json.loads(people.calls.last.request.content)
    assert body["statements"] == [{"comparison": 5, "field": 1, "value": "3"}]


@respx.mock
def test_progress_reads_only_started_series_and_keeps_the_epub_position() -> None:
    mock_account()
    mock_series()
    mock_series_details()
    unread = respx.get(f"{API}/Series/volumes", params={"seriesId": "11"})
    saved = respx.get(f"{API}/Reader/get-progress", params={"chapterId": "1000"}).respond(
        json=data("progress_1000")
    )

    progress = run(lambda: collect(kavita().progress()))

    (only,) = progress
    assert only.user_id == "1"
    assert only.book_id == "1000"
    assert only.position.page == 120
    assert only.position.locator == "//html[1]/BODY/APP-ROOT[1]/DIV[1]/P[14]"
    assert only.fraction == pytest.approx(0.4)
    assert not only.finished
    assert only.updated_at == datetime(2026, 12, 1, 20, 5, tzinfo=UTC)
    assert saved.called
    assert not unread.called


@respx.mock
def test_bookmarks() -> None:
    mock_account()
    respx.post(f"{API}/Reader/all-bookmarks").respond(json=data("bookmarks"))

    (bookmark,) = run(lambda: collect(kavita().bookmarks()))

    assert bookmark.user_id == "1"
    assert bookmark.book_id == "1100"
    assert bookmark.position.page == 1
    assert bookmark.title == "Yotsuba&! v01 c001"
    assert bookmark.source_id == "3"


@respx.mock
def test_collections_and_reading_lists() -> None:
    mock_account()
    respx.get(f"{API}/Collection").respond(json=data("collections"))
    respx.get(f"{API}/Series/series-by-collection", params={"collectionId": "2"}).respond(
        json=[{"id": 10}, {"id": 11}], headers=pagination(2)
    )
    respx.get(f"{API}/Series/series-by-collection", params={"collectionId": "3"}).respond(
        json=[{"id": 11}], headers=pagination(1)
    )
    respx.post(f"{API}/ReadingList/lists").respond(json=data("readinglists"), headers=pagination(1))
    respx.get(f"{API}/ReadingList/items", params={"readingListId": "5"}).respond(
        json=data("readinglist_items_5")
    )

    collections = run(lambda: collect(kavita().collections()))

    mine, shared, reading = collections
    assert (mine.source_id, mine.name, mine.kind) == ("collection:2", "Favourites", "collection")
    assert mine.owner_id == "1"
    assert mine.series_ids == ("10", "11")
    assert shared.owner_id is None
    assert shared.series_ids == ("11",)
    assert reading.kind == CollectionKind.READING_LIST
    assert reading.source_id == "reading-list:5"
    assert reading.book_ids == ("1000", "1100")  # in reading order, not response order
    assert reading.owner_id == "1"


@respx.mock
def test_users_for_an_admin() -> None:
    mock_account()
    respx.get(f"{API}/Users").respond(json=data("users"))

    users = run(lambda: collect(kavita().users()))

    assert [(u.username, u.is_admin, u.disabled) for u in users] == [
        ("admin", True, False),
        ("reader", False, False),
        ("invited", False, True),
        ("locked-out", False, True),
    ]
    assert users[1].email is None


@respx.mock
def test_download_sends_the_key_only_to_kavita() -> None:
    route = respx.get(f"{API}/Download/chapter", params={"chapterId": "1000"}).respond(
        content=b"PK-epub-bytes", headers={"Content-Type": "application/epub+zip"}
    )
    asset = Asset(kind=AssetKind.EBOOK, name="x.epub", url="api/Download/chapter?chapterId=1000")
    sink = Sink()

    result = run(lambda: kavita().download(asset, sink, max_bytes=1024))

    assert bytes(sink.data) == b"PK-epub-bytes"
    assert result.extension == ".epub"
    assert route.calls.last.request.headers["x-api-key"] == KEY


def test_download_from_another_host_is_refused() -> None:
    asset = Asset(kind=AssetKind.EBOOK, name="x", url="https://evil.example/steal")

    with pytest.raises(UnsafeURL):
        run(lambda: kavita().download(asset, Sink(), max_bytes=1024))


@respx.mock
def test_oversized_listing_is_refused() -> None:
    mock_account()
    huge = b"[" + b",".join(b'{"id": %d}' % i for i in range(20_000)) + b"]"
    respx.post(f"{API}/Series/v2").respond(content=huge)

    source = kavita()
    source.http.max_json_bytes = 64 * 1024
    with pytest.raises(ResponseTooLarge):
        run(lambda: collect(source.series()))


@respx.mock
def test_a_series_listing_that_repeats_forever_is_stopped() -> None:
    mock_account()
    respx.post(f"{API}/Series/v2").respond(json=[{"id": 10}, {"id": 11}])
    respx.get(f"{API}/Series/metadata").respond(json={})

    with pytest.raises(PaginationLoop):
        run(lambda: collect(kavita(page_size=2).series()))


@respx.mock
def test_pages_are_walked_until_a_short_page() -> None:
    mock_account()
    route = respx.post(f"{API}/Series/v2")
    route.side_effect = [
        httpx.Response(200, json=[{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]),
        httpx.Response(200, json=[{"id": 3, "name": "c"}]),
    ]
    respx.get(f"{API}/Series/metadata").respond(json={})

    series = run(lambda: collect(kavita(page_size=2).series()))

    assert [s.source_id for s in series] == ["1", "2", "3"]
    assert [c.request.url.params["PageNumber"] for c in route.calls] == ["1", "2"]


@respx.mock
def test_malformed_answers_are_skipped_or_refused() -> None:
    mock_account()
    respx.get(f"{API}/Library/libraries").respond(
        json=[{"id": "not-a-number"}, "junk", {"id": 3, "name": None, "type": 99}]
    )

    libraries = run(lambda: collect(kavita().libraries()))

    assert [(lib.source_id, lib.name, lib.kind) for lib in libraries] == [
        ("3", "Library 3", MediaKind.UNKNOWN)
    ]


@pytest.mark.live
@pytest.mark.skipif(
    not (os.environ.get("ECHOBOOK_LIVE_KAVITA_URL") and os.environ.get("ECHOBOOK_LIVE_KAVITA_KEY")),
    reason="set ECHOBOOK_LIVE_KAVITA_URL and ECHOBOOK_LIVE_KAVITA_KEY",
)
def test_live_kavita() -> None:
    from echobook_server.imports import source_http

    async def scenario() -> None:
        async with source_http() as http:
            source = KavitaSource(
                http,
                os.environ["ECHOBOOK_LIVE_KAVITA_URL"],
                Secret(os.environ["ECHOBOOK_LIVE_KAVITA_KEY"]),
            )
            info = await source.check()
            assert info.user
            libraries = await collect(source.libraries())
            async for book in source.books(libraries[0].source_id if libraries else None):
                assert book.title
                break

    run(scenario)
