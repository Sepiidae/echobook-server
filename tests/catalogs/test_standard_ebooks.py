import asyncio
import base64

import pytest
import respx

from echobook_server.catalogs import NotFound, StandardEbooksCatalog

from .helpers import fixture, make_http

NEW_RELEASES = "https://standardebooks.org/feeds/atom/new-releases"
OPDS_ALL = "https://standardebooks.org/feeds/opds/all"
ATOM = {"Content-Type": "application/atom+xml; charset=utf-8"}


@respx.mock
def test_without_patron_access_search_covers_the_open_new_releases_feed() -> None:
    route = respx.get(NEW_RELEASES).respond(
        200, content=fixture("se_new_releases.atom"), headers=ATOM
    )

    async def scenario() -> None:
        async with make_http() as http:
            catalog = StandardEbooksCatalog(http)
            page = await catalog.search("woolf")
            assert [e.id for e in page.entries] == ["virginia-woolf/the-waves"]
            assert (await catalog.search("fiction")).total == 2
            assert (await catalog.search("nothing like this")).entries == ()
            book = await catalog.get("william-faulkner/sanctuary")
        assert book.catalog == "standard-ebooks"
        assert book.title == "Sanctuary"
        assert book.source_url == "https://standardebooks.org/ebooks/william-faulkner/sanctuary"
        assert book.rights and book.rights.startswith("Public domain in the United States")
        # The single-page XHTML reading view is not offered as a download.
        assert [a.media_type for a in book.acquisitions] == [
            "application/epub+zip",
            "application/epub+zip",
            "application/kepub+zip",
            "application/x-mobipocket-ebook",
        ]

    asyncio.run(scenario())
    assert "Authorization" not in route.calls.last.request.headers


@respx.mock
def test_without_patron_access_older_books_explain_why_they_are_missing() -> None:
    respx.get(NEW_RELEASES).respond(200, content=fixture("se_new_releases.atom"), headers=ATOM)

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(NotFound, match="Patrons Circle"):
                await StandardEbooksCatalog(http).get("jane-austen/pride-and-prejudice")

    asyncio.run(scenario())


@respx.mock
def test_patrons_search_the_full_opds_catalog() -> None:
    route = respx.get(OPDS_ALL).respond(200, content=fixture("se_opds_search.xml"), headers=ATOM)

    async def scenario() -> None:
        async with make_http() as http:
            catalog = StandardEbooksCatalog(http, patron_email="patron@example.org")
            page = await catalog.search("pride and prejudice")
            assert page.total == 30
            assert page.has_more
            (book,) = page.entries  # the entry from another site is dropped
            assert book.id == "jane-austen/pride-and-prejudice"
            assert book.language == "en-GB"
            # Only links on standardebooks.org survive: no honeypot, off-site or script links.
            assert [a.url for a in book.acquisitions] == [
                "https://standardebooks.org/ebooks/jane-austen/pride-and-prejudice/downloads/"
                "jane-austen_pride-and-prejudice.epub?source=feed",
                "https://standardebooks.org/ebooks/jane-austen/pride-and-prejudice/downloads/"
                "jane-austen_pride-and-prejudice.azw3?source=feed",
            ]
            assert (await catalog.get("jane-austen/pride-and-prejudice")).title == (
                "Pride and Prejudice"
            )

    asyncio.run(scenario())
    request = route.calls[0].request
    expected = base64.b64encode(b"patron@example.org:").decode()
    assert request.headers["Authorization"] == f"Basic {expected}"
    assert request.url.params["query"] == "pride and prejudice"
    assert request.url.params["per-page"] == "24"
    assert route.calls[1].request.url.params["query"] == "pride and prejudice"


def test_ids_are_checked_before_any_request() -> None:
    async def scenario() -> None:
        async with make_http() as http:
            catalog = StandardEbooksCatalog(http)
            for bad in ("../../honeypot", "jane-austen", "https://evil.example/x"):
                with pytest.raises(NotFound):
                    await catalog.get(bad)

    asyncio.run(scenario())
