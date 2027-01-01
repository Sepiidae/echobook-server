import asyncio

import httpx
import pytest
import respx

from echobook_server.catalogs import Kind, LibriVoxCatalog, NotFound

from .helpers import fixture, make_http

API = "https://librivox.org/api/feed/audiobooks/"
METADATA = "https://archive.org/metadata/pride_and_prejudice_librivox"
NOT_FOUND = {"error": "Audiobooks could not be found"}


def _api(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    if params.get("id") == "253":
        return httpx.Response(200, content=fixture("librivox_253.json"))
    if params.get("title") == "^pride":
        return httpx.Response(200, content=fixture("librivox_title.json"))
    if params.get("author", "").lower() == "austen":
        return httpx.Response(200, content=fixture("librivox_author.json"))
    return httpx.Response(404, json=NOT_FOUND)


@respx.mock
def test_search_merges_title_and_author_matches() -> None:
    route = respx.get(API).mock(side_effect=_api)

    async def scenario() -> None:
        async with make_http() as http:
            catalog = LibriVoxCatalog(http, page_size=2)
            titles = await catalog.search("pride")
            assert [e.id for e in titles.entries] == ["253", "254"]
            assert titles.has_more
            authors = await catalog.search("Jane Austen")
            assert [e.title for e in authors.entries] == ["Emma", "Northanger Abbey"]
            assert (await catalog.search("^^^")).entries == ()
        book = titles.entries[0]
        assert book.kind is Kind.AUDIOBOOK
        assert book.authors == ("Jane Austen",)
        assert book.language == "en"
        assert book.cover_url == "https://archive.org/services/img/pride_and_prejudice_librivox"
        assert book.related_urls == ("https://www.gutenberg.org/etext/1342",)
        assert book.duration_seconds == 47204
        assert book.acquisitions[0].media_type == "application/zip"

    asyncio.run(scenario())
    first = route.calls[0].request.url.params
    assert (first["title"], first["format"], first["limit"], first["offset"]) == (
        "^pride",
        "json",
        "2",
        "0",
    )


@respx.mock
def test_get_and_acquisitions_add_internet_archive_files_and_sizes() -> None:
    respx.get(API).mock(side_effect=_api)
    respx.get(METADATA).respond(200, content=fixture("archive_metadata.json"))

    async def scenario() -> None:
        async with make_http() as http:
            catalog = LibriVoxCatalog(http)
            book = await catalog.get("253")
            files = await catalog.acquisitions("253")
        assert book.narrators
        assert book.subjects == ("Romance",)
        assert [a.title for a in book.acquisitions[1:]] == [
            "1: Chapters 1-3",
            "2: Chapters 4-5",
            "3: Chapter 6",
        ]
        m4b = [a for a in files if a.media_type == "audio/mp4"]
        assert [a.url for a in m4b] == [
            "https://archive.org/download/pride_and_prejudice_librivox/PrideAndPrejudicePart1_librivox.m4b",
            "https://archive.org/download/pride_and_prejudice_librivox/PrideAndPrejudicePart2_librivox.m4b",
        ]
        assert m4b[0].size == 183832053
        mp3 = [a for a in files if a.media_type == "audio/mpeg"]
        assert len(mp3) == 3
        assert all(a.size for a in mp3)
        assert files[: len(m4b)] == tuple(m4b)

    asyncio.run(scenario())


@respx.mock
def test_acquisitions_fall_back_when_the_archive_is_down() -> None:
    respx.get(API).mock(side_effect=_api)
    respx.get(METADATA).respond(404)

    async def scenario() -> None:
        async with make_http() as http:
            catalog = LibriVoxCatalog(http)
            assert await catalog.acquisitions("253") == (await catalog.get("253")).acquisitions

    asyncio.run(scenario())


@respx.mock
def test_unknown_audiobooks_are_not_found() -> None:
    respx.get(API).mock(side_effect=_api)

    async def scenario() -> None:
        async with make_http() as http:
            catalog = LibriVoxCatalog(http)
            with pytest.raises(NotFound):
                await catalog.get("999999")
            with pytest.raises(NotFound):
                await catalog.get("not-a-number")

    asyncio.run(scenario())
