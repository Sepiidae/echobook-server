import asyncio
import gzip
import json

import pytest
import respx

from echobook_server.catalogs import GutenbergCatalog, Kind, NotFound

from .helpers import fixture, make_http

GUTENDEX = "https://gutendex.com/books/"
RDF = "https://gutenberg.pglaf.org/cache/epub/1342/pg1342.rdf"
MIRROR = "https://gutenberg.pglaf.org/cache/epub/1342/"
OFFLINE = "https://gutenberg.pglaf.org/cache/epub/feeds/pg_catalog.csv.gz"


# respx fails any request that has no route, so these tests also prove that nothing is sent to
# www.gutenberg.org, which Gutenberg's robot policy reserves for people.


@respx.mock
def test_search_uses_the_offline_catalog_from_the_mirror_once() -> None:
    route = respx.get(OFFLINE).respond(200, content=gzip.compress(fixture("pg_catalog.csv")))

    async def scenario() -> None:
        async with make_http() as http:
            catalog = GutenbergCatalog(http, page_size=2)
            page = await catalog.search("Austen")
            # Title matches first, then the rest; datasets and collections are not books.
            emma = await catalog.search("emma")
            nothing = await catalog.search("pi")
            second = await catalog.search("austen", page=2)
        assert page.total == 4
        assert page.has_more
        assert [e.id for e in page.entries] == ["105", "158"]
        assert [(e.id, e.kind) for e in emma.entries] == [
            ("158", Kind.EBOOK),
            ("19839", Kind.AUDIOBOOK),
        ]
        assert nothing.total == 0
        assert [e.id for e in second.entries] == ["1342", "19839"]
        assert not second.has_more
        book = second.entries[0]
        assert book.title == "Pride and Prejudice"
        assert book.authors == ("Jane Austen",)
        assert book.language == "en"
        assert book.subjects[0] == "England -- Fiction"
        assert book.cover_url == MIRROR + "pg1342.cover.medium.jpg"
        assert book.acquisitions == ()  # formats and sizes come from get()

    asyncio.run(scenario())
    assert route.call_count == 1


def test_people_lose_life_dates_and_contributor_roles() -> None:
    from echobook_server.catalogs.gutenberg_index import split_people

    assert split_people("Austen, Jane, 1775-1817; Thomson, Hugh, 1860-1920 [Illustrator]") == (
        "Austen, Jane",
    )
    assert split_people("Kennedy, John F. (John Fitzgerald), 1917-1963") == (
        "Kennedy, John F. (John Fitzgerald)",
    )
    assert split_people("Homer, 751? BCE-651? BCE") == ("Homer, 751? BCE-651? BCE",)


def test_a_catalog_that_expands_too_far_is_refused() -> None:
    from echobook_server.catalogs import ResponseTooLarge
    from echobook_server.catalogs.gutenberg_index import parse_catalog

    bomb = gzip.compress(b"Text#,Type,Title,Language,Authors,Subjects\n" + b"x" * 100_000)
    with pytest.raises(ResponseTooLarge):
        parse_catalog(bomb, limit=10_000)


@respx.mock
def test_gutendex_search_points_downloads_at_the_mirror() -> None:
    route = respx.get(GUTENDEX).respond(200, content=fixture("gutendex_search.json"))

    async def scenario() -> None:
        async with make_http() as http:
            page = await GutenbergCatalog(http, search_url=GUTENDEX).search("austen")
        assert page.total == 49
        assert page.has_more
        book = page.entries[0]
        assert (book.catalog, book.id, book.title) == ("gutenberg", "1342", "Pride and Prejudice")
        assert book.authors == ("Jane Austen",)
        assert book.language == "en"
        assert "Love stories" in book.subjects
        assert book.description and book.description.startswith('"Pride and Prejudice"')
        assert book.cover_url == MIRROR + "pg1342.cover.medium.jpg"
        assert [a.url for a in book.acquisitions] == [
            MIRROR + "pg1342-images-3.epub",
            MIRROR + "pg1342-images-kf8.mobi",
            MIRROR + "pg1342-images.html",
            MIRROR + "pg1342.txt",
        ]
        assert book.acquisitions[0].media_type == "application/epub+zip"
        assert book.rights and "Project Gutenberg" in book.rights
        assert book.source_url == "https://www.gutenberg.org/ebooks/1342"

    asyncio.run(scenario())
    params = route.calls.last.request.url.params
    assert (params["search"], params["page"]) == ("austen", "1")


@respx.mock
def test_gutendex_search_past_the_last_page_is_empty() -> None:
    respx.get(GUTENDEX).respond(404, json={"detail": "Invalid page."})

    async def scenario() -> None:
        async with make_http() as http:
            page = await GutenbergCatalog(http, search_url=GUTENDEX).search("austen", page=99)
        assert page.entries == ()
        assert not page.has_more

    asyncio.run(scenario())


@respx.mock
def test_get_reads_the_official_rdf_record_from_the_mirror() -> None:
    respx.get(RDF).respond(200, content=fixture("gutenberg_1342.rdf"))

    async def scenario() -> None:
        async with make_http() as http:
            catalog = GutenbergCatalog(http)
            book = await catalog.get("1342")
            assert await catalog.acquisitions("1342") == book.acquisitions
        assert book.title == "Pride and Prejudice"
        assert book.kind is Kind.EBOOK
        assert book.authors == ("Jane Austen",)
        assert book.language == "en"
        # LCSH headings only; the LCC class "PR" is not a subject.
        assert book.subjects == ("Love stories", "Sisters -- Fiction")
        assert book.description and "Elizabeth Bennet" in book.description
        assert book.cover_url == MIRROR + "pg1342.cover.medium.jpg"
        formats = [(a.url.removeprefix(MIRROR), a.media_type) for a in book.acquisitions]
        assert formats == [
            ("pg1342-images-3.epub", "application/epub+zip"),
            ("pg1342.epub", "application/epub+zip"),
            ("pg1342-images-kf8.mobi", "application/x-mobipocket-ebook"),
            ("pg1342.txt", "text/plain; charset=utf-8"),
        ]
        assert all(a.size for a in book.acquisitions)

    asyncio.run(scenario())


@respx.mock
def test_unknown_books_are_not_found() -> None:
    respx.get("https://gutenberg.pglaf.org/cache/epub/99999999/pg99999999.rdf").respond(404)

    async def scenario() -> None:
        async with make_http() as http:
            catalog = GutenbergCatalog(http)
            with pytest.raises(NotFound):
                await catalog.get("99999999")
            with pytest.raises(NotFound):
                await catalog.get("../etc/passwd")

    asyncio.run(scenario())


def test_mirror_can_be_changed_and_unknown_links_are_dropped() -> None:
    async def scenario() -> None:
        async with make_http() as http:
            catalog = GutenbergCatalog(http, mirror="https://mirror.example/gutenberg")
            assert catalog.download_hosts == ("mirror.example",)
            mapped = catalog.mirror_url("https://www.gutenberg.org/ebooks/84.epub3.images")
            assert mapped == (
                "https://mirror.example/gutenberg/cache/epub/84/pg84-images-3.epub",
                "epub3.images",
            )
            assert catalog.mirror_url("https://www.gutenberg.org/ebooks/84.rdf") is None
            assert catalog.mirror_url("https://www.gutenberg.org/files/84/84-h/84-h.htm") is None
            assert catalog.mirror_url("https://evil.example/ebooks/84.epub3.images") is None

    asyncio.run(scenario())


@respx.mock
def test_gutendex_search_leaves_out_books_still_in_copyright() -> None:
    document = json.loads(fixture("gutendex_search.json"))
    document["results"][1]["copyright"] = True
    respx.get(GUTENDEX).respond(200, json=document)

    async def scenario() -> None:
        async with make_http() as http:
            page = await GutenbergCatalog(http, search_url=GUTENDEX).search("austen")
        assert [e.id for e in page.entries] == ["1342"]

    asyncio.run(scenario())
