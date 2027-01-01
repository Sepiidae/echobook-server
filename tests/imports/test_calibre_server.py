"""The Calibre content server reader, against responses trimmed from Calibre 9.x."""

import hashlib
import os
import re
from datetime import UTC, datetime

import httpx
import pytest
import respx

from echobook_server.imports import (
    AssetKind,
    AuthenticationFailed,
    Identifier,
    MediaKind,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    UnsafeURL,
    calibre_server,
)
from echobook_server.imports.calibre_server import CalibreServerSource

from .helpers import Sink, collect, fixture, fixture_json, make_http, run

BASE = "http://calibre.example:8080"
LIB = f"{BASE}/ajax/search/Calibre_Library"
PASSWORD = "hunter2-very-secret"
CHALLENGE = 'Digest realm="calibre", nonce="abc123nonce", algorithm="MD5", qop="auth"'


@pytest.fixture(autouse=True)
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calibre_server, "PAGE_SIZE", 2)


def _search(request: httpx.Request) -> httpx.Response:
    offset = request.url.params.get("offset")
    return httpx.Response(200, content=fixture(f"calibre_server/search-{offset}.json"))


def _books(request: httpx.Request) -> httpx.Response:
    data = fixture_json("calibre_server/books.json")
    ids = request.url.params["ids"].split(",")
    return httpx.Response(200, json={i: data.get(i) for i in ids})


def _mock_library() -> None:
    respx.get(f"{BASE}/ajax/library-info").respond(
        200, content=fixture("calibre_server/library-info.json")
    )
    respx.get(LIB).mock(side_effect=_search)
    respx.get(f"{BASE}/ajax/books/Calibre_Library").mock(side_effect=_books)


@respx.mock
def test_libraries_and_books_map_calibre_metadata() -> None:
    _mock_library()

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE)
            libraries = await collect(source.libraries())
            books = await collect(source.books("Calibre_Library"))
        assert [lib.source_id for lib in libraries] == ["Calibre_Library", "Comics"]
        assert [b.source_id for b in books] == ["Calibre_Library:1", "Calibre_Library:2"]
        left, saga = books
        assert left.title == "The Left Hand of Darkness"
        assert left.sort_title == "Left Hand of Darkness, The"
        assert left.contributors[0].sort_name == "Le Guin, Ursula K."
        assert left.series[0].name == "Hainish Cycle" and left.series[0].index == "4"
        assert left.description == "A lone human ambassador is sent to Winter."
        assert left.published == "1969-03-01"
        assert left.language == "eng"
        assert left.rating == 4.5
        assert left.page_count == 304
        assert Identifier("isbn", "9780441478125") in left.identifiers
        assert Identifier("uuid", "6c0d1b6a-9f1e-4d8b-8c2a-3c1c2f7e9a11") in left.identifiers
        assert left.updated_at == datetime(2026, 11, 20, 8, 30, tzinfo=UTC)
        assert left.kind is MediaKind.EBOOK
        epub, pdf = left.assets
        assert epub.url == f"{BASE}/get/EPUB/1/Calibre_Library"
        assert epub.size == 412345 and epub.media_type == "application/epub+zip"
        assert pdf.kind is AssetKind.EBOOK
        assert left.cover is not None and left.cover.url == f"{BASE}/get/cover/1/Calibre_Library"
        assert dict(left.extra) == {
            "#genre": "SF, Anthropology",
            "#read": "true",
            "#myrating": "4",
            "#arc": "Gethen [2.5]",
        }
        assert saga.kind is MediaKind.COMIC
        assert saga.published is None and saga.rating is None and saga.series == ()
        assert [c.name for c in saga.contributors] == ["Brian K. Vaughan", "Fiona Staples"]

    run(scenario)


@respx.mock
def test_resync_asks_calibre_for_recent_books_then_filters_exactly() -> None:
    _mock_library()

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE)
            since = datetime(2025, 6, 1, tzinfo=UTC)
            books = await collect(source.books("Calibre_Library", since=since))
        assert [b.source_id for b in books] == ["Calibre_Library:1"]

    run(scenario)
    query = respx.calls[0].request.url.params["query"]
    assert query == "last_modified:>=2025-05-30"


def _digest_expected(header: str, method: str = "GET") -> str:
    params = dict(re.findall(r'(\w+)="?([^",]*)"?', header.removeprefix("Digest ")))

    def h(value: str) -> str:
        return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()

    ha1 = h(f"{params['username']}:{params['realm']}:{PASSWORD}")
    ha2 = h(f"{method}:{params['uri']}")
    return h(f"{ha1}:{params['nonce']}:{params['nc']}:{params['cnonce']}:auth:{ha2}")


@respx.mock
def test_answers_a_digest_challenge_without_sending_the_password() -> None:
    def info(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        if auth is None:
            return httpx.Response(401, headers={"WWW-Authenticate": CHALLENGE})
        assert auth.startswith("Digest ")
        assert PASSWORD not in auth
        assert re.search(r'response="([0-9a-f]{32})"', auth)[1] == _digest_expected(auth)  # type: ignore[index]
        assert 'uri="/ajax/library-info"' in auth
        return httpx.Response(200, content=fixture("calibre_server/library-info.json"))

    route = respx.get(f"{BASE}/ajax/library-info").mock(side_effect=info)

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE, "reader", Secret(PASSWORD))
            assert PASSWORD not in repr(source)
            assert PASSWORD not in repr(vars(source))
            info = await source.check()
            assert info.user == "reader"
            await collect(source.libraries())

    run(scenario)
    # One challenge, then the nonce is reused with a rising count.
    assert route.call_count == 3
    counts = [re.search(r"nc=(\w+)", c.request.headers["Authorization"]) for c in route.calls[1:]]
    assert [m[1] for m in counts if m] == ["00000001", "00000002"]


@respx.mock
def test_wrong_password_fails_without_revealing_it() -> None:
    route = respx.get(f"{BASE}/ajax/library-info").respond(
        401, headers={"WWW-Authenticate": CHALLENGE}
    )

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE, "reader", Secret(PASSWORD))
            with pytest.raises(AuthenticationFailed) as caught:
                await source.check()
            assert PASSWORD not in str(caught.value)
            assert caught.value.__cause__ is None

    run(scenario)
    assert route.call_count == 2  # one answer to the challenge, no guessing loop


@respx.mock
def test_needs_credentials_when_the_server_asks() -> None:
    respx.get(f"{BASE}/ajax/library-info").respond(401, headers={"WWW-Authenticate": CHALLENGE})

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(AuthenticationFailed):
                await CalibreServerSource(http, BASE).check()

    run(scenario)


@respx.mock
def test_basic_only_over_https() -> None:
    basic = {"WWW-Authenticate": 'Basic realm="calibre", charset="UTF-8"'}
    respx.get(f"{BASE}/ajax/library-info").respond(401, headers=basic)
    secure = "https://calibre.example"

    def info(request: httpx.Request) -> httpx.Response:
        if "Authorization" not in request.headers:
            return httpx.Response(401, headers=basic)
        assert request.headers["Authorization"].startswith("Basic ")
        return httpx.Response(200, content=fixture("calibre_server/library-info.json"))

    respx.get(f"{secure}/ajax/library-info").mock(side_effect=info)

    async def scenario() -> None:
        async with make_http() as http:
            plain = CalibreServerSource(http, BASE, "reader", Secret(PASSWORD))
            with pytest.raises(AuthenticationFailed, match="in the clear"):
                await plain.check()
            tls = CalibreServerSource(http, secure, "reader", Secret(PASSWORD))
            await tls.check()

    run(scenario)


@respx.mock
def test_huge_response_is_refused() -> None:
    respx.get(f"{BASE}/ajax/library-info").respond(
        200, headers={"Content-Length": str(10**10)}, content=b"{}"
    )

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(ResponseTooLarge):
                await CalibreServerSource(http, BASE).check()

    run(scenario)


@respx.mock
def test_server_ignoring_offset_is_a_pagination_loop() -> None:
    respx.get(f"{BASE}/ajax/books/Calibre_Library").mock(side_effect=_books)
    looping = fixture_json("calibre_server/search-0.json")
    looping["total_num"] = 10**9
    respx.get(LIB).respond(200, json=looping)

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(PaginationLoop):
                await collect(CalibreServerSource(http, BASE).books("Calibre_Library"))

    run(scenario)


@respx.mock
def test_download_streams_and_refuses_redirects_off_host() -> None:
    _mock_library()
    body = b"PK\x03\x04epub bytes"
    respx.get(f"{BASE}/get/EPUB/1/Calibre_Library").respond(
        200, headers={"Content-Type": "application/epub+zip"}, content=body
    )
    respx.get(f"{BASE}/get/PDF/1/Calibre_Library").respond(
        302, headers={"Location": "https://evil.example/steal"}
    )
    evil = respx.get("https://evil.example/steal").respond(200, content=b"x")

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE)
            book = (await collect(source.books("Calibre_Library")))[0]
            epub, pdf = book.assets
            sink = Sink()
            got = await source.download(epub, sink, max_bytes=1024)
            assert bytes(sink.data) == body
            assert got.sha256 == hashlib.sha256(body).hexdigest()
            assert got.extension == ".epub"
            with pytest.raises(ResponseTooLarge):
                await source.download(epub, Sink(), max_bytes=4)
            with pytest.raises(UnsafeURL):
                await source.download(pdf, Sink(), max_bytes=1024)
            foreign = epub.__class__(kind=epub.kind, name="x", url="https://evil.example/steal")
            with pytest.raises(UnsafeURL):
                await source.download(foreign, Sink(), max_bytes=1024)

    run(scenario)
    assert not evil.called


@respx.mock
def test_progress_and_bookmarks_of_the_logged_in_user() -> None:
    respx.get(f"{BASE}/ajax/library-info").respond(
        200, json={"library_map": {"Calibre_Library": "Calibre Library"}}
    )
    respx.get(LIB).mock(side_effect=_search)
    respx.get(f"{BASE}/ajax/books/Calibre_Library").mock(side_effect=_books)
    annotations = respx.get(
        url__startswith=f"{BASE}/book-get-annotations/Calibre_Library/"
    ).respond(200, content=fixture("calibre_server/annotations.json"))

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, BASE, "reader", Secret(PASSWORD))
            progress = await collect(source.progress())
            marks = await collect(source.bookmarks())
        assert len(progress) == 1
        (p,) = progress
        assert (p.user_id, p.book_id, p.fraction) == ("reader", "Calibre_Library:1", 0.42)
        assert p.position.locator == "epubcfi(/6/14!/4/2/10/1:0)"
        assert p.position.asset_id == "EPUB"
        assert [m.title for m in marks] == ["The Kings", "Light is the left hand of darkness"]
        assert marks[1].note == "the title" and marks[1].source_id == "hl-1"

    run(scenario)
    path = annotations.calls[0].request.url.path
    assert path.endswith("/1-EPUB_1-PDF")  # the comic is not a viewer format


def test_refuses_usernames_that_could_inject_into_headers() -> None:
    with pytest.raises(ValueError):
        CalibreServerSource(make_http(), BASE, 'a"b', Secret(PASSWORD))
    with pytest.raises(ValueError):
        CalibreServerSource(make_http(), BASE, "reader", None)


@pytest.mark.live
@pytest.mark.skipif(
    not os.environ.get("ECHOBOOK_LIVE_CALIBRE_URL"), reason="set ECHOBOOK_LIVE_CALIBRE_URL"
)
def test_live_calibre_server() -> None:
    url = os.environ["ECHOBOOK_LIVE_CALIBRE_URL"]
    user = os.environ.get("ECHOBOOK_LIVE_CALIBRE_USER")
    password = os.environ.get("ECHOBOOK_LIVE_CALIBRE_PASSWORD")

    async def scenario() -> None:
        async with make_http() as http:
            source = CalibreServerSource(http, url, user, Secret(password) if password else None)
            await source.check()
            libraries = await collect(source.libraries())
            assert libraries
            async for book in source.books(libraries[0].source_id):
                assert book.title
                break

    run(scenario)
