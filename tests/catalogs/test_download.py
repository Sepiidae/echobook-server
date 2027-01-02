import asyncio
import hashlib

import httpx
import pytest
import respx

from echobook_server.catalogs import NotFound, ResponseTooLarge, UnsafeURL, download
from echobook_server.catalogs.download import extension_for

from .helpers import make_http

URL = "https://files.example/book"


class Sink:
    def __init__(self) -> None:
        self.data = bytearray()

    async def __call__(self, chunk: bytes) -> None:
        self.data += chunk


@respx.mock
def test_streams_into_the_writer_and_ignores_server_file_names() -> None:
    body = b"PK\x03\x04" + b"e" * 5000
    respx.get(URL).respond(
        200,
        content=body,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": 'attachment; filename="../../etc/cron.d/evil.sh"',
        },
    )
    sink = Sink()

    async def scenario() -> None:
        async with make_http() as http:
            result = await download(
                http, URL, sink, max_bytes=10_000, media_type_hint="application/epub+zip"
            )
        assert result.size == len(body)
        assert result.sha256 == hashlib.sha256(body).hexdigest()
        assert result.media_type == "application/epub+zip"
        assert result.extension == ".epub"
        assert not hasattr(result, "filename")

    asyncio.run(scenario())
    assert bytes(sink.data) == body


@respx.mock
def test_asks_for_the_file_uncompressed() -> None:
    route = respx.get(URL).respond(200, content=b"text", headers={"Content-Type": "text/plain"})

    async def scenario() -> None:
        async with make_http() as http:
            result = await download(http, URL, Sink(), max_bytes=100)
        assert result.extension == ".txt"

    asyncio.run(scenario())
    assert route.calls.last.request.headers["Accept-Encoding"] == "identity"


@respx.mock
def test_refuses_a_declared_size_over_the_limit_before_writing() -> None:
    respx.get(URL).respond(200, content=b"x" * 10, headers={"Content-Length": "5000"})
    sink = Sink()

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(ResponseTooLarge):
                await download(http, URL, sink, max_bytes=1000)

    asyncio.run(scenario())
    assert sink.data == b""


@respx.mock
def test_stops_streaming_past_the_limit() -> None:
    respx.get(URL).respond(200, stream=httpx.ByteStream(b"x" * 5000))

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(ResponseTooLarge):
                await download(http, URL, Sink(), max_bytes=1000)

    asyncio.run(scenario())


@respx.mock
def test_follows_redirects_only_to_allowed_hosts() -> None:
    respx.get(URL).respond(302, headers={"Location": "https://cdn.files.example/book"})
    respx.get("https://cdn.files.example/book").respond(200, content=b"ok")
    respx.get("https://files.example/away").respond(302, headers={"Location": "http://10.0.0.1/"})

    async def scenario() -> None:
        async with make_http() as http:
            result = await download(
                http, URL, Sink(), max_bytes=100, allowed_hosts=["files.example"]
            )
            assert result.url == "https://cdn.files.example/book"
            with pytest.raises(UnsafeURL):
                await download(
                    http,
                    "https://files.example/away",
                    Sink(),
                    max_bytes=100,
                    allowed_hosts=["files.example"],
                )
            with pytest.raises(UnsafeURL):
                await download(http, "file:///etc/passwd", Sink(), max_bytes=100)

    asyncio.run(scenario())


@respx.mock
def test_missing_files_are_errors() -> None:
    respx.get(URL).respond(404)

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(NotFound, match="404"):  # a CatalogError too
                await download(http, URL, Sink(), max_bytes=100)

    asyncio.run(scenario())


def test_extensions_come_from_media_types_only() -> None:
    assert extension_for("application/epub+zip") == ".epub"
    assert extension_for("text/plain; charset=utf-8") == ".txt"
    assert extension_for("audio/mpeg") == ".mp3"
    assert extension_for("application/x-sh") == ".bin"
