import pytest

from echobook_server.catalogs import CatalogError, parse_feed

from .helpers import fixture

BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;">]>
<feed xmlns="http://www.w3.org/2005/Atom"><title>&lol2;</title></feed>"""

EXTERNAL_ENTITY = b"""<?xml version="1.0"?>
<!DOCTYPE feed [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<feed xmlns="http://www.w3.org/2005/Atom"><title>&xxe;</title></feed>"""


def test_parses_an_opds_1_2_acquisition_feed() -> None:
    base = "https://standardebooks.org/feeds/opds/all?query=pride"
    feed = parse_feed(fixture("se_opds_search.xml"), base, "test")
    assert feed.total == 30
    assert feed.next_url == (
        "https://standardebooks.org/feeds/opds/all?query=pride+and+prejudice&per-page=24&page=2"
    )
    book = feed.entries[0]
    assert book.title == "Pride and Prejudice"
    assert book.authors == ("Jane Austen",)
    assert book.language == "en-GB"
    assert book.subjects == ("Courtship--Fiction", "Fiction")
    assert book.cover_url == (
        "https://standardebooks.org/ebooks/jane-austen/pride-and-prejudice/downloads/cover.jpg"
    )
    assert book.source_url == "https://standardebooks.org/ebooks/jane-austen/pride-and-prejudice"
    first = book.acquisitions[0]
    assert first.url.startswith("https://standardebooks.org/ebooks/jane-austen/")
    assert (first.media_type, first.size) == ("application/epub+zip", 500000)
    # The javascript: link is dropped by the parser; host policy is left to each catalog.
    assert not any(a.url.startswith("javascript") for a in book.acquisitions)
    assert book.rights == "Public domain in the United States."


def test_plain_atom_enclosures_and_media_thumbnails_count() -> None:
    feed = parse_feed(
        fixture("se_new_releases.atom"), "https://standardebooks.org/feeds/atom/new-releases", "t"
    )
    waves = feed.entries[0]
    assert waves.title == "The Waves"
    assert waves.cover_url and waves.cover_url.endswith("/cover-thumbnail.jpg")
    assert [a.size for a in waves.acquisitions][:2] == [770351, 822221]
    assert waves.description and waves.description.startswith("Six friends")


def test_parses_an_opds_2_feed() -> None:
    feed = parse_feed(fixture("opds2_feed.json"), "https://opds.example/catalog.json", "t")
    assert feed.next_url == "https://opds.example/catalog.json?page=2"
    assert feed.total == 2
    moby, sample = feed.entries
    assert moby.authors == ("Herman Melville",)
    assert moby.language == "en"
    assert moby.subjects == ("Whaling", "Sea stories")
    assert moby.description == "Call me Ishmael."
    assert moby.cover_url == "https://opds.example/covers/moby-dick-large.jpg"
    assert moby.source_url == "https://opds.example/books/moby-dick"
    # The "buy" link is not a free download.
    assert [(a.url, a.size) for a in moby.acquisitions] == [
        ("https://opds.example/files/moby-dick.epub", 1234567)
    ]
    # Samples are not the book.
    assert sample.acquisitions == ()


@pytest.mark.parametrize("body", [BILLION_LAUGHS, EXTERNAL_ENTITY])
def test_refuses_dtds_and_entities(body: bytes) -> None:
    with pytest.raises(CatalogError):
        parse_feed(body, "https://example.org/", "t")


@pytest.mark.parametrize(
    "body",
    [b"<html><body>Just a moment...</body></html>", b"not xml", b"{not json", b"[1, 2]"],
)
def test_rejects_things_that_are_not_feeds(body: bytes) -> None:
    with pytest.raises(CatalogError):
        parse_feed(body, "https://example.org/", "t")
