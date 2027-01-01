"""Talks to the real sites. Skipped unless run with `pytest -m live`; CI never runs it."""

import asyncio

import pytest

from echobook_server.catalogs import CatalogHttp, default_catalogs

pytestmark = pytest.mark.live


@pytest.mark.parametrize("slug", ["gutenberg", "standard-ebooks", "librivox"])
def test_search_and_details(slug: str) -> None:
    async def scenario() -> None:
        async with CatalogHttp() as http:
            catalog = default_catalogs(http)[slug]
            query = "woolf" if slug == "standard-ebooks" else "pride"
            page = await catalog.search(query)
            assert page.entries, f"{slug} found nothing for {query!r}"
            book = await catalog.get(page.entries[0].id)
            assert book.title
            assert await catalog.acquisitions(book.id)

    asyncio.run(scenario())


def test_gutenberg_download() -> None:
    received = bytearray()

    async def write(chunk: bytes) -> None:
        received.extend(chunk)

    async def scenario() -> None:
        async with CatalogHttp() as http:
            catalog = default_catalogs(http)["gutenberg"]
            epub = (await catalog.acquisitions("1342"))[0]
            result = await catalog.download(epub, write, max_bytes=50 * 1024 * 1024)
            assert result.extension == ".epub"
            assert result.size == len(received) > 0
            assert received[:2] == b"PK"

    asyncio.run(scenario())
