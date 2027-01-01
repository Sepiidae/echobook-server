import asyncio
import os
from pathlib import Path

import httpx
import pytest
import respx

from echobook_server.imports import (
    AuthenticationFailed,
    Forbidden,
    PaginationLoop,
    ResponseTooLarge,
    Secret,
    SourceHttp,
    SourceUnavailable,
    UnsafePath,
    UnsafeURL,
)
from echobook_server.imports.base import after, download_local
from echobook_server.imports.http import normalise_base_url
from echobook_server.imports.models import Asset, AssetKind
from echobook_server.imports.paging import Page, paginate
from echobook_server.imports.paths import safe_join
from echobook_server.imports.values import epoch_ms, fraction, integer, iso_datetime, number, text

from .helpers import Sink, collect, make_http

BASE = "https://books.example/abs"
TOKEN = "s3cret-token-value"


def source(**kwargs: object) -> SourceHttp:
    return SourceHttp(
        make_http(), BASE, headers={"Authorization": Secret(f"Bearer {TOKEN}")}, **kwargs
    )  # type: ignore[arg-type]


def test_secret_hides_its_value() -> None:
    secret = Secret(TOKEN)
    assert TOKEN not in repr(secret)
    assert TOKEN not in str(secret)
    assert TOKEN not in f"{secret}"
    assert secret.reveal() == TOKEN
    with pytest.raises(ValueError):
        Secret("a\r\nInjected: header")
    with pytest.raises(TypeError):
        import pickle

        pickle.dumps(secret)


def test_base_url_is_normalised_and_checked() -> None:
    assert normalise_base_url("https://x.example/abs/") == "https://x.example/abs"
    for bad in ("ftp://x.example", "https://user:pw@x.example", "https://x.example/?a=1", "x"):
        with pytest.raises(UnsafeURL):
            normalise_base_url(bad)


def test_urls_stay_on_the_source_host() -> None:
    http = source()
    assert http.url("/api/me") == "https://books.example/abs/api/me"
    assert http.url("https://books.example/other") == "https://books.example/other"
    for bad in ("https://evil.example/x", "//evil.example/x", "file:///etc/passwd"):
        with pytest.raises(UnsafeURL):
            http.url(bad)
    assert TOKEN not in repr(http)


@respx.mock
def test_credentials_are_sent_and_never_in_errors() -> None:
    route = respx.get(f"{BASE}/api/me").respond(401)

    async def scenario() -> None:
        with pytest.raises(AuthenticationFailed) as info:
            await source().get_json("/api/me")
        assert TOKEN not in str(info.value)
        assert info.value.__cause__ is None

    asyncio.run(scenario())
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


@respx.mock
def test_key_in_query_never_in_errors() -> None:
    respx.get(f"{BASE}/api/x").mock(side_effect=httpx.ConnectError("boom"))

    async def scenario() -> None:
        http = SourceHttp(make_http(max_attempts=1), BASE, params={"apiKey": Secret(TOKEN)})
        with pytest.raises(SourceUnavailable) as info:
            await http.get_json("/api/x")
        assert TOKEN not in str(info.value)

    asyncio.run(scenario())


@respx.mock
def test_oversized_json_is_refused() -> None:
    respx.get(f"{BASE}/api/items").respond(200, content=b"[" + b"1," * 600 + b"1]")

    async def scenario() -> None:
        with pytest.raises(ResponseTooLarge):
            await source(max_json_bytes=1000).get_json("/api/items")

    asyncio.run(scenario())


@respx.mock
def test_redirect_to_another_host_is_refused_and_post_is_never_redirected() -> None:
    respx.get(f"{BASE}/api/a").respond(302, headers={"Location": "https://evil.example/a"})
    respx.post(f"{BASE}/api/b").respond(307, headers={"Location": f"{BASE}/api/c"})

    async def scenario() -> None:
        with pytest.raises(UnsafeURL):
            await source().get_json("/api/a")
        with pytest.raises(SourceUnavailable):
            await source().get_json("/api/b", method="POST", json_body={"q": 1})

    asyncio.run(scenario())


@respx.mock
def test_download_sends_credentials_and_caps_size() -> None:
    route = respx.get(f"{BASE}/file").respond(200, content=b"x" * 100)

    async def scenario() -> None:
        sink = Sink()
        got = await source().download("/file", sink, max_bytes=100, media_type_hint="audio/mpeg")
        assert got.size == 100
        assert got.extension == ".mp3"
        with pytest.raises(ResponseTooLarge):
            await source().download("/file", Sink(), max_bytes=10)

    asyncio.run(scenario())
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"


def _pages(pages: list[list[str]], **kw: object):  # type: ignore[no-untyped-def]
    calls: list[int] = []

    async def fetch(number: int, cursor: str | None) -> Page[str]:
        calls.append(number)
        items = pages[number] if number < len(pages) else []
        return Page(items=items, keys=items, **kw)  # type: ignore[arg-type]

    return fetch, calls


def test_paginate_stops_at_an_empty_page() -> None:
    fetch, calls = _pages([["a", "b"], ["c"]])
    assert asyncio.run(collect(paginate(fetch))) == ["a", "b", "c"]
    assert calls == [0, 1, 2]


def test_paginate_stops_at_the_declared_total() -> None:
    fetch, calls = _pages([["a", "b"], ["c"], ["d"]], total=3)
    assert asyncio.run(collect(paginate(fetch))) == ["a", "b", "c"]
    assert calls == [0, 1]


def test_paginate_detects_a_repeated_page() -> None:
    async def fetch(number: int, cursor: str | None) -> Page[str]:
        return Page(items=["a", "b"], keys=["a", "b"], has_more=True)

    with pytest.raises(PaginationLoop):
        asyncio.run(collect(paginate(fetch)))


def test_paginate_detects_a_repeated_cursor_and_caps_pages() -> None:
    async def cursors(number: int, cursor: str | None) -> Page[str]:
        return Page(items=[str(number)], keys=[str(number)], next_cursor="same")

    with pytest.raises(PaginationLoop):
        asyncio.run(collect(paginate(cursors)))

    async def endless(number: int, cursor: str | None) -> Page[str]:
        return Page(items=[str(number)], keys=[str(number)], has_more=True)

    with pytest.raises(PaginationLoop):
        asyncio.run(collect(paginate(endless, max_pages=50)))


def test_safe_join_keeps_paths_inside(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / "Author" / "Book (1)").mkdir(parents=True)
    assert safe_join(root, "Author/Book (1)/b.epub") == (root / "Author/Book (1)/b.epub").resolve()
    for bad in ("../x", "a/../../x", "/etc/passwd", "C:\\x", "a\\..\\..\\x", "", "a\x00b"):
        with pytest.raises(UnsafePath):
            safe_join(root, bad)
    (tmp_path / "secret.txt").write_text("nope")
    os.symlink(tmp_path / "secret.txt", root / "Author" / "link.epub")
    os.symlink(tmp_path, root / "out")
    with pytest.raises(UnsafePath):
        safe_join(root, "Author/link.epub")
    with pytest.raises(UnsafePath):
        safe_join(root, "out/secret.txt")


def test_download_local_rechecks_and_caps(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    (root / "b.epub").write_bytes(b"e" * 50)

    async def scenario() -> None:
        asset = Asset(AssetKind.EBOOK, "b.epub", "application/epub+zip", path=root / "b.epub")
        sink = Sink()
        got = await download_local(root, asset, sink, max_bytes=50)
        assert (got.size, got.extension, bytes(sink.data)) == (50, ".epub", b"e" * 50)
        with pytest.raises(ResponseTooLarge):
            await download_local(root, asset, Sink(), max_bytes=10)
        # Swapped for a symlink out after it was listed.
        (tmp_path / "secret").write_bytes(b"s")
        (root / "b.epub").unlink()
        os.symlink(tmp_path / "secret", root / "b.epub")
        with pytest.raises(UnsafePath):
            await download_local(root, asset, Sink(), max_bytes=50)

    asyncio.run(scenario())


def test_values_are_lenient() -> None:
    assert text("  a\x00b ") == "ab"
    assert text(5) == "5"
    assert text(True) is None
    assert integer("12") == 12
    assert integer(1.5) is None
    assert number("nan") is None
    assert number("2.5") == 2.5
    assert fraction(3) == 1.0
    assert iso_datetime("0001-01-01T00:00:00") is None
    assert iso_datetime("2024-05-01T10:00:00Z") is not None
    assert iso_datetime("garbage") is None
    assert epoch_ms(1714557600000) is not None
    assert epoch_ms(-1) is None


def test_after_includes_undated_items() -> None:
    when = iso_datetime("2024-05-01T10:00:00Z")
    since = iso_datetime("2024-06-01T10:00:00Z")
    assert after(None, since)
    assert after(when, None)
    assert not after(when, since)
    assert after(since, when)


@respx.mock
def test_private_headers_are_dropped_on_a_cross_host_redirect() -> None:
    respx.get("https://a.example/x").respond(302, headers={"Location": "https://b.example/y"})
    target = respx.get("https://b.example/y").respond(200, text="ok")

    async def scenario() -> None:
        http = make_http()
        async with http.stream(
            "https://a.example/x",
            headers={"X-Api-Key": TOKEN, "Authorization": "Bearer t", "Accept": "a/b"},
            private_headers=("x-api-key",),
        ) as response:
            assert response.status_code == 200

    asyncio.run(scenario())
    sent = target.calls.last.request.headers
    assert "X-Api-Key" not in sent
    assert "Authorization" not in sent
    assert sent["Accept"] == "a/b"


@respx.mock
def test_403_is_forbidden_and_forms_are_sent() -> None:
    respx.get(f"{BASE}/api/users").respond(403)
    login = respx.post(f"{BASE}/api/token").respond(200, json={"access_token": "t"})

    async def scenario() -> None:
        with pytest.raises(Forbidden):
            await source().get_json("/api/users")
        got = await source().get_json(
            "/api/token", method="POST", form={"username": "u", "password": Secret("pw")}
        )
        assert got == {"access_token": "t"}

    asyncio.run(scenario())
    assert login.calls.last.request.content == b"username=u&password=pw"
