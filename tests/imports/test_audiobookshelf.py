"""Audiobookshelf reader against respx fixtures trimmed from a 3.0.1 server's answers."""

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
    CollectionKind,
    MediaKind,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    UnsafeURL,
)
from echobook_server.imports.audiobookshelf import PAGE_SIZE, AudiobookshelfSource
from echobook_server.imports.models import Asset

from .helpers import Sink, collect, fixture_json, make_http

BASE = "https://abs.example"
TOKEN = "abs-secret-token-123"


def js(name: str) -> Any:
    return fixture_json(f"audiobookshelf/{name}")


def source(**http_options: Any) -> AudiobookshelfSource:
    return AudiobookshelfSource(make_http(**http_options), BASE, Secret(TOKEN))


def mock_library(router: respx.Router, me: dict[str, Any] | None = None) -> None:
    router.get(f"{BASE}/status").respond(json=js("status.json"))
    router.get(f"{BASE}/api/me").respond(json=me or js("me.json"))
    router.get(f"{BASE}/api/libraries").respond(json=js("libraries.json"))
    router.get(f"{BASE}/api/libraries/lib-books/items").respond(json=js("items_page0.json"))
    router.get(f"{BASE}/api/items/li-1").respond(json=js("item_li-1.json"))
    router.get(f"{BASE}/api/items/li-old").respond(
        json={**js("items_page0.json")["results"][1], "media": {"metadata": {"title": "Old"}}}
    )
    router.get(f"{BASE}/api/libraries/lib-books/authors").respond(json=js("authors.json"))
    router.get(f"{BASE}/api/libraries/lib-books/series").respond(json=js("series.json"))
    router.get(f"{BASE}/api/collections").respond(json=js("collections.json"))
    router.get(f"{BASE}/api/playlists").respond(json=js("playlists.json"))


def test_check_reports_version_and_user() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)

        async def scenario() -> None:
            info = await source().check()
            assert info.version == "3.0.1"
            assert info.user == "reader"
            assert info.is_admin is False

        asyncio.run(scenario())
        sent = router.calls[0].request.headers["Authorization"]
        assert sent == f"Bearer {TOKEN}"


def test_libraries_mark_podcasts() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        libs = asyncio.run(collect(source().libraries()))
    assert [(lib.source_id, lib.kind) for lib in libs] == [
        ("lib-books", MediaKind.MIXED),
        ("lib-pods", MediaKind.PODCAST),
    ]
    assert libs[0].folders == ("/audiobooks",)


def test_books_are_expanded_with_files_chapters_and_identifiers() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        books = asyncio.run(collect(source().books()))
        items_call = next(c for c in router.calls if c.request.url.path.endswith("/items"))
        assert items_call.request.url.params["limit"] == str(PAGE_SIZE)
        assert items_call.request.url.params["page"] == "0"
    # The podcast library is never asked for.
    assert [b.source_id for b in books] == ["li-1", "li-old"]
    book = books[0]
    assert book.title == "Wizards First Rule"
    assert book.kind == MediaKind.MIXED
    assert [(c.name, c.role) for c in book.contributors] == [
        ("Terry Goodkind", "author"),
        ("Sam Tsoutsouvas", "narrator"),
    ]
    assert book.series[0].name == "Sword of Truth" and book.series[0].index == "1"
    assert {(i.scheme, i.value) for i in book.identifiers} == {
        ("isbn", "9781423306993"),
        ("asin", "B002V0QK4C"),
    }
    assert book.published == "2008" and book.tags == ("Favourites",)
    assert book.genres == ("Fantasy",)
    assert [c.title for c in book.chapters] == ["Part 1", "Part 2"]
    audio = [a for a in book.assets if a.kind == AssetKind.AUDIO]
    # Sorted by index; the excluded file is left out.
    assert [a.name for a in audio] == ["Wizards First Rule 01.mp3", "Wizards First Rule 02.mp3"]
    assert audio[0].url == f"{BASE}/api/items/li-1/file/649644248522215261/download"
    assert audio[0].index == 0 and audio[0].duration == 18000.25
    ebook = next(a for a in book.assets if a.kind == AssetKind.EBOOK)
    assert ebook.media_type == "application/epub+zip"
    supplements = [a.name for a in book.assets if a.kind == AssetKind.SUPPLEMENT]
    assert supplements == ["Maps.pdf"]
    assert book.cover is not None and book.cover.url == f"{BASE}/api/items/li-1/cover"
    assert book.updated_at == datetime(2026, 1, 1, tzinfo=UTC)


def test_resync_fetches_only_changed_items() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        since = datetime(2025, 6, 1, tzinfo=UTC)
        books = asyncio.run(collect(source().books("lib-books", since=since)))
        fetched = [c.request.url.path for c in router.calls if "/api/items/" in c.request.url.path]
    assert [b.source_id for b in books] == ["li-1"]
    assert fetched == ["/api/items/li-1"]


def test_authors_and_series() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        authors = asyncio.run(collect(source().authors("lib-books")))
        series = asyncio.run(collect(source().series("lib-books")))
    assert authors[0].sort_name == "Goodkind, Terry"
    assert authors[0].image is not None
    assert authors[0].image.url == f"{BASE}/api/authors/au-1/image"
    assert authors[1].image is None
    assert series[0].name == "Sword of Truth" and series[0].book_count == 1


def test_progress_and_bookmarks_of_the_token_user() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        progress = asyncio.run(collect(source().progress()))
        bookmarks = asyncio.run(collect(source().bookmarks()))
    # The podcast episode's progress is skipped.
    assert len(progress) == 1
    p = progress[0]
    assert (p.user_id, p.book_id, p.finished) == ("u-reader", "li-1", False)
    assert p.position.seconds == 9000.125
    assert p.position.locator == "epubcfi(/6/14!/4/2/1:0)"
    assert p.fraction == 0.25
    assert bookmarks[0].position.seconds == 1234.5 and bookmarks[0].title == "Great line"


def test_admin_reads_every_users_progress_and_lists_users() -> None:
    admin = {**js("me.json"), "id": "u-root", "username": "root", "type": "root"}
    with respx.mock(assert_all_called=False) as router:
        mock_library(router, me=admin)
        router.get(f"{BASE}/api/users").respond(json=js("users.json"))
        router.get(f"{BASE}/api/users/u-root").respond(json={**admin, "mediaProgress": []})
        router.get(f"{BASE}/api/users/u-reader").respond(json=js("me.json"))
        router.get(f"{BASE}/api/users/u-gone").respond(json={"id": "u-gone", "mediaProgress": []})

        async def scenario() -> None:
            abs_ = source()
            assert (await abs_.check()).is_admin
            progress = await collect(abs_.progress())
            assert [(p.user_id, p.book_id) for p in progress] == [("u-reader", "li-1")]
            users = await collect(abs_.users())
            assert [(u.username, u.is_admin, u.disabled) for u in users] == [
                ("root", True, False),
                ("reader", False, False),
                ("gone", False, True),
            ]

        asyncio.run(scenario())


def test_users_needs_an_admin_token() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/users").respond(403)
        assert asyncio.run(collect(source().users())) == []


def test_collections_and_playlists() -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_library(router)
        found = asyncio.run(collect(source().collections()))
    assert [(c.source_id, c.kind, c.book_ids) for c in found] == [
        ("col-1", CollectionKind.COLLECTION, ("li-1",)),
        ("pl-1", CollectionKind.PLAYLIST, ("li-1",)),
    ]
    assert found[0].owner_id is None and found[1].owner_id == "u-reader"


def test_download_sends_the_token_to_the_server() -> None:
    with respx.mock(assert_all_called=False) as router:
        route = router.get(f"{BASE}/api/items/li-1/file/9/download").respond(
            200, content=b"ID3data", headers={"Content-Type": "audio/mpeg"}
        )
        sink = Sink()
        asset = Asset(
            kind=AssetKind.AUDIO, name="a.mp3", url=f"{BASE}/api/items/li-1/file/9/download"
        )
        result = asyncio.run(source().download(asset, sink, max_bytes=1024))
    assert bytes(sink.data) == b"ID3data" and result.extension == ".mp3"
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


# Malicious and broken servers.


def test_download_url_on_another_host_is_refused() -> None:
    with respx.mock(assert_all_called=False) as router:
        evil = router.get("https://evil.example/steal").respond(200)
        asset = Asset(kind=AssetKind.AUDIO, name="a.mp3", url="https://evil.example/steal")
        with pytest.raises(UnsafeURL):
            asyncio.run(source().download(asset, Sink(), max_bytes=1024))
        assert not evil.called


def test_redirect_to_another_host_does_not_carry_the_token() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/items/li-1/file/9/download").respond(
            302, headers={"Location": "https://evil.example/x"}
        )
        evil = router.get("https://evil.example/x").respond(200, content=b"x")
        asset = Asset(
            kind=AssetKind.AUDIO, name="a.mp3", url=f"{BASE}/api/items/li-1/file/9/download"
        )
        with pytest.raises(UnsafeURL):
            asyncio.run(source().download(asset, Sink(), max_bytes=1024))
        assert not evil.called


def test_oversized_json_is_refused() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/libraries").respond(
            200, content=b"[" + b"0," * 5000 + b"0]", headers={"Content-Type": "application/json"}
        )
        abs_ = AudiobookshelfSource(make_http(max_response_bytes=1024), BASE, Secret(TOKEN))
        abs_.http.max_json_bytes = 1024
        with pytest.raises(ResponseTooLarge):
            asyncio.run(collect(abs_.libraries()))


def test_a_server_repeating_the_same_page_is_stopped() -> None:
    page = {
        "results": [
            {"id": f"li-{n}", "mediaType": "book", "updatedAt": 1} for n in range(PAGE_SIZE)
        ],
        "total": 10**9,
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/libraries/lib-books/items").respond(json=page)
        router.get(url__regex=rf"{BASE}/api/items/li-\d+").respond(json={})
        with pytest.raises(PaginationLoop):
            asyncio.run(
                collect(source().books("lib-books", since=datetime(2030, 1, 1, tzinfo=UTC)))
            )


def test_bad_token_raises_without_leaking_it() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/me").respond(401)
        abs_ = source()
        with pytest.raises(AuthenticationFailed) as caught:
            asyncio.run(abs_.check())
    assert TOKEN not in str(caught.value)
    assert TOKEN not in repr(caught.value)
    assert TOKEN not in repr(abs_) and TOKEN not in repr(abs_.http)
    assert TOKEN not in repr(vars(abs_.http))


def test_network_errors_do_not_leak_the_token() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/me").mock(side_effect=httpx.ConnectError("boom"))
        with pytest.raises(Exception) as caught:
            asyncio.run(source().check())
    assert TOKEN not in str(caught.value) and caught.value.__cause__ is None


def test_hostile_ids_stay_inside_one_path_segment() -> None:
    page = {"results": [{"id": "../../users", "mediaType": "book"}], "total": 1}
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/libraries/lib-books/items").respond(json=page)
        item = router.get(f"{BASE}/api/items/..%2F..%2Fusers").respond(json={})
        asyncio.run(collect(source().books("lib-books")))
        assert item.called


def test_malformed_values_are_skipped_not_fatal() -> None:
    page = {
        "results": [
            {"id": 5, "mediaType": "book"},
            "junk",
            {"id": "li-x", "mediaType": "book", "media": {"metadata": {"title": ["no"]}}},
        ],
        "total": 3,
    }
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/api/libraries/lib-books/items").respond(json=page)
        router.get(f"{BASE}/api/items/5").respond(
            json={"id": "5", "media": {"metadata": {"title": "Five", "authors": "nope"}}}
        )
        router.get(f"{BASE}/api/items/li-x").respond(content=json.dumps([1, 2]).encode())
        books = asyncio.run(collect(source().books("lib-books")))
    assert [b.title for b in books] == ["Five"]


@pytest.mark.live
@pytest.mark.skipif(
    not (os.environ.get("ECHOBOOK_LIVE_ABS_URL") and os.environ.get("ECHOBOOK_LIVE_ABS_TOKEN")),
    reason="set ECHOBOOK_LIVE_ABS_URL and ECHOBOOK_LIVE_ABS_TOKEN",
)
def test_live_server() -> None:
    async def scenario() -> None:
        abs_ = AudiobookshelfSource(
            make_http(),
            os.environ["ECHOBOOK_LIVE_ABS_URL"],
            Secret(os.environ["ECHOBOOK_LIVE_ABS_TOKEN"]),
        )
        assert (await abs_.check()).version
        async for library in abs_.libraries():
            async for book in abs_.books(library.source_id):
                assert book.title
                break

    asyncio.run(scenario())
