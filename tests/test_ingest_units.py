"""Small pieces of ingest: cleaning names, Range headers, download headers, the OPF sidecar."""

import uuid
from datetime import UTC, datetime

import defusedxml.ElementTree as SafeET
import pytest
from fastapi import HTTPException

from echobook_server.api.files import disposition, parse_range, safe_type
from echobook_server.ingest.paths import safe_name, safe_relpath, stays_inside, with_suffix_number
from echobook_server.library import opf
from echobook_server.library.metadata import BookMetadata, Contributor
from echobook_server.services.library import isbn13


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("../../etc/passwd", "etc/passwd"),
        ("..\\..\\windows\\win.ini", "windows/win.ini"),
        ("/abs/path.mp3", "abs/path.mp3"),
        ("C:\\x.mp3", "C_/x.mp3"),
        ("./a/./b/../c.mp3", "a/b/c.mp3"),
        ("con.mp3", "_con.mp3"),
        ("a\x00b.epub", "a_b.epub"),
        ("...", "file"),
        ("", "file"),
    ],
)
def test_safe_relpath(raw: str, clean: str) -> None:
    assert safe_relpath(raw) == clean
    assert stays_inside(safe_relpath(raw))


def test_long_paths_are_shortened_from_the_outside() -> None:
    deep = "/".join(f"{'d' * 100}{i}" for i in range(8)) + "/track.mp3"
    clean = safe_relpath(deep)
    assert len(clean) <= 500 and clean.endswith("d7/track.mp3")


def test_safe_name_keeps_the_extension_when_shortening() -> None:
    name = safe_name("x" * 300 + ".epub")
    assert len(name) == 120 and name.endswith(".epub")
    assert with_suffix_number("a/Title.epub", 2) == "a/Title (2).epub"
    assert with_suffix_number("Title", 3) == "Title (3)"


def test_stays_inside() -> None:
    assert stays_inside("a/b.epub")
    assert not stays_inside("../a")
    assert not stays_inside("a/../../b")
    assert not stays_inside("/etc/passwd")
    assert not stays_inside("a\\..\\..\\b")
    assert not stays_inside("C:/x")
    assert not stays_inside("")


def test_parse_range() -> None:
    assert parse_range(None, 100) is None
    assert parse_range("bytes=0-9", 100) == (0, 9)
    assert parse_range("bytes=90-", 100) == (90, 99)
    assert parse_range("bytes=-10", 100) == (90, 99)
    assert parse_range("bytes=-500", 100) == (0, 99)
    assert parse_range("bytes=50-5000", 100) == (50, 99)
    assert parse_range("bytes=0-1,5-6", 100) is None  # several ranges: the whole file
    assert parse_range("items=0-1", 100) is None
    for bad in ("bytes=100-", "bytes=5-2", "bytes=-0"):
        with pytest.raises(HTTPException) as caught:
            parse_range(bad, 100)
        assert caught.value.status_code == 416


def test_download_headers_never_serve_pages() -> None:
    assert safe_type("text/html") == "application/octet-stream"
    assert safe_type("image/svg+xml") == "application/octet-stream"
    assert safe_type("audio/mpeg") == "audio/mpeg"
    header = disposition('évil"\r\nX: y.epub', "application/epub+zip")
    assert header.startswith('attachment; filename="')
    assert "\r" not in header and "\n" not in header and header.count('"') == 2
    assert "filename*=UTF-8''%C3%A9vil%22%0D%0AX%3A%20y.epub" in header
    assert disposition("a.mp3", "audio/mpeg").startswith("inline;")
    assert disposition("a.svg", "image/svg+xml").startswith("attachment;")


def test_isbn13() -> None:
    assert isbn13("0-306-40615-2") == "9780306406157"
    assert isbn13("978-0-306-40615-7") == "9780306406157"
    assert isbn13("nope") is None


def test_opf_round_trip() -> None:
    meta = BookMetadata(
        title="The Left Hand of Darkness",
        sort_title="Left Hand of Darkness, The",
        contributors=[
            Contributor(name="Ursula K. Le Guin", sort_name="Le Guin, Ursula K."),
            Contributor(name="George Guidall", role="narrator"),
        ],
        series="Hainish Cycle",
        series_index=4,
        language="en",
        published="1969",
        identifiers={"isbn": "9780441478125"},
        subjects=["Science Fiction"],
        description="<b>A</b> & <i>B</i>",
    )
    book_id = uuid.uuid4()
    data = opf.render(
        opf.OpfBook(
            id=book_id,
            metadata=meta,
            modified=datetime(2027, 1, 1, tzinfo=UTC),
            files=[opf.OpfFile("Left Hand.epub", "application/epub+zip")],
            cover=opf.OpfFile("cover.jpg", "image/jpeg"),
        )
    )
    root = SafeET.fromstring(data)
    ns = {"opf": opf.OPF_NS, "dc": opf.DC_NS}
    assert root.get("version") == "3.0"
    assert root.findtext("opf:metadata/dc:title", namespaces=ns) == "The Left Hand of Darkness"
    assert root.findtext("opf:metadata/dc:description", namespaces=ns) == "<b>A</b> & <i>B</i>"
    ids = [e.text for e in root.findall("opf:metadata/dc:identifier", ns)]
    assert ids == [f"urn:uuid:{book_id}", "urn:isbn:9780441478125"]
    metas = {m.get("name"): m.get("content") for m in root.findall("opf:metadata/opf:meta", ns)}
    assert metas["calibre:series"] == "Hainish Cycle" and metas["calibre:series_index"] == "4"
    roles = [
        m.text for m in root.findall("opf:metadata/opf:meta", ns) if m.get("property") == "role"
    ]
    assert roles == ["aut", "nrt"]
    assert root.find("opf:guide/opf:reference", ns).get("href") == "cover.jpg"  # type: ignore[union-attr]
