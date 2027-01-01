"""Metadata extraction: each format from generated fixtures, filename guesses, and hostile files."""

import asyncio
import json
import os
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

import pytest

from echobook_server.metadata import Extracted, Format, Limits, extract, extract_sync
from echobook_server.metadata import text as meta_text
from echobook_server.metadata.archive_tool import find_tool
from echobook_server.metadata.safety import Deadline, safe_member_name

from . import metadata_builders as b


def run(path: Path, **kwargs: object) -> Extracted:
    return asyncio.run(extract(path, **kwargs))  # type: ignore[arg-type]


# --- EPUB ---------------------------------------------------------------------------------------


def test_epub3(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "book.epub", b.epub3()))
    assert result.format == Format.EPUB
    assert result.media_type == "application/epub+zip"
    assert result.title == "The Left Hand of Darkness"
    assert result.subtitle == "A Novel"
    assert [(a.name, a.sort_name) for a in result.authors] == [
        ("Ursula K. Le Guin", "Le Guin, Ursula K.")
    ]
    assert [n.name for n in result.narrators] == ["George Guidall"]
    assert (result.series, result.series_index) == ("Hainish Cycle", 4.0)
    assert result.language == "en-US"
    assert result.publisher == "Ace Books"
    assert (result.date, result.year) == ("1969-03-01", 1969)
    assert result.identifiers["isbn"] == "9780306406157"
    assert result.identifiers["uuid"] == "12345678-1234-1234-1234-123456789abc"
    assert result.description == "A classic."
    assert result.subjects == ["Science Fiction", "Gender"]
    assert [(t.title, t.level, t.href) for t in result.toc] == [
        ("One", 0, "OEBPS/text/ch1.xhtml"),
        ("One, part two", 1, "OEBPS/text/ch1.xhtml#s2"),
        ("Two", 0, None),
    ]
    assert result.cover is not None
    assert result.cover.data == b.JPEG
    assert result.cover.media_type == "image/jpeg"
    assert result.media_overlays is True
    assert result.sources["title"].source == "opf"
    assert result.sources["toc"].source == "nav"
    assert result.warnings == []


def test_epub2_with_ncx_calibre_series_and_meta_cover(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "book.epub", b.epub2()))
    assert result.title == "Leviathan Wakes"
    assert result.authors[0].sort_name == "Corey, James S. A."
    assert (result.series, result.series_index) == ("The Expanse", 1.0)
    assert result.identifiers == {"isbn": "0306406152", "asin": "B00ABCDEFG"}
    assert result.year == 2011
    assert [(t.title, t.level) for t in result.toc] == [("Prologue", 0), ("Holden", 1)]
    assert result.sources["toc"].source == "ncx"
    assert result.cover is not None and result.cover.media_type == "image/png"
    assert result.cover.source == "opf:meta-cover"


def test_format_comes_from_content_not_extension(tmp_path: Path) -> None:
    assert run(b.write(tmp_path, "book.mp3", b.epub3())).format == Format.EPUB
    assert run(b.write(tmp_path, "doc.epub", b.pdf())).format == Format.PDF
    assert run(b.write(tmp_path, "song.pdf", b.mp3())).format == Format.MP3


# --- Comics -------------------------------------------------------------------------------------


def test_cbz_with_comicinfo(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "issue.cbz", b.cbz()))
    assert result.format == Format.CBZ
    assert result.title == "The Judas Contract"
    assert (result.series, result.series_index) == ("Teen Titans", 44.0)
    assert [a.name for a in result.authors] == ["Marv Wolfman"]
    assert [(c.name, c.role) for c in result.contributors] == [("George Perez", "art")]
    assert result.publisher == "DC Comics"
    assert (result.date, result.year) == ("1984-07", 1984)
    assert result.subjects == ["Superhero", "Action"]
    assert result.identifiers["isbn"] == "9780306406157"
    assert result.page_count == 3  # the __MACOSX entry is not a page
    assert [(t.title, t.page) for t in result.toc] == [("Cover", 2), ("Chapter 1", 3)]
    # FrontCover is image 1 in natural order: page1, page2, page10.
    assert result.cover is not None and result.cover.data == b.JPEG + b"2"


def test_cbz_without_comicinfo_uses_first_page_and_filename(tmp_path: Path) -> None:
    result = run(
        b.write(tmp_path, "upload.cbz", b.cbz(comicinfo=None)),
        original_name="Alan Moore/Watchmen/01 - At Midnight, All the Agents.cbz",
    )
    assert result.format == Format.CBZ
    assert result.page_count == 3
    assert result.cover is not None and result.cover.data == b.JPEG + b"1"
    assert result.title == "At Midnight, All the Agents"
    assert (result.series, result.series_index) == ("Watchmen", 1.0)
    assert [a.name for a in result.authors] == ["Alan Moore"]
    assert result.sources["title"].source == "filename"
    assert result.sources["title"].confidence < 0.5


def _tool_can_read_rar() -> bool:
    return find_tool() is not None


@pytest.mark.skipif(not _tool_can_read_rar(), reason="no bsdtar or 7-Zip installed")
def test_cbr_through_external_tool(tmp_path: Path) -> None:
    data = b.rar4(
        [("p02.jpg", b.JPEG + b"2"), ("p01.jpg", b.JPEG + b"1"), ("ComicInfo.xml", b.COMICINFO)]
    )
    result = run(b.write(tmp_path, "issue.cbr", data))
    assert result.format == Format.CBR
    assert result.series == "Teen Titans"
    assert result.page_count == 2
    assert result.cover is not None and result.cover.data == b.JPEG + b"2"  # FrontCover = 1


def _make_7z(tmp_path: Path) -> Path | None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "p1.jpg").write_bytes(b.JPEG)
    (source / "ComicInfo.xml").write_bytes(b.COMICINFO)
    target = tmp_path / "issue.cb7"
    for tool in ("7zz", "7z", "7za"):
        if shutil.which(tool):
            subprocess.run(
                [tool, "a", "-bd", str(target), "."], cwd=source, check=True, capture_output=True
            )
            return target
    if shutil.which("bsdtar"):
        made = subprocess.run(
            ["bsdtar", "--format", "7zip", "-cf", str(target), "p1.jpg", "ComicInfo.xml"],
            cwd=source,
            capture_output=True,
        )
        if made.returncode == 0:
            return target
    return None


def test_cb7_through_external_tool(tmp_path: Path) -> None:
    path = _make_7z(tmp_path)
    if path is None or find_tool() is None:
        pytest.skip("no tool to write and read 7z archives")
    result = run(path)
    assert result.format == Format.CB7
    assert result.title == "The Judas Contract"
    assert result.page_count == 1


def test_cbr_without_a_tool_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ECHOBOOK_ARCHIVE_TOOL", "none")
    result = run(b.write(tmp_path, "Some Comic 003.cbr", b.rar4([("p.jpg", b.JPEG)])))
    assert result.format == Format.CBR
    assert any("bsdtar" in w for w in result.warnings)
    assert result.title == "Some Comic 003"


# --- PDF ----------------------------------------------------------------------------------------


def test_pdf_with_xmp(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "sicp.pdf", b.pdf(xmp=b.XMP)))
    assert result.format == Format.PDF
    assert result.title == "Structure and Interpretation"
    assert result.sources["title"].source == "pdf-xmp"
    assert [a.name for a in result.authors] == ["Harold Abelson", "Gerald Jay Sussman"]
    assert result.publisher == "MIT Press"
    assert result.language == "en"
    assert (result.date, result.year) == ("1985-07-01", 1985)
    assert result.identifiers["isbn"] == "9780306406157"
    assert result.page_count == 3
    assert [(t.title, t.level, t.page) for t in result.toc] == [
        ("Part One", 0, 1),
        ("Chapter 1", 1, 2),
        ("Part Two", 0, 3),
    ]
    assert result.cover is not None and result.cover.data == b.JPEG


def test_pdf_info_dictionary(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "x.pdf", b.pdf(image=False)))
    assert result.title == "Info Title"
    assert result.sources["title"].source == "pdf-info"
    assert [a.name for a in result.authors] == ["Jane Doe", "John Roe"]
    assert result.year == 2020
    assert result.cover is None


# --- Audio --------------------------------------------------------------------------------------


def test_mp3_id3_chapters(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "hobbit.mp3", b.mp3()))
    assert result.format == Format.MP3
    assert result.title == "The Hobbit"
    assert result.subtitle == "There and Back Again"
    assert [a.name for a in result.authors] == ["J. R. R. Tolkien"]
    assert [n.name for n in result.narrators] == ["Andy Serkis"]
    assert result.sources["narrators"].source == "id3:composer"
    assert (result.series, result.series_index) == ("Middle-earth", 1.0)
    assert result.identifiers["asin"] == "B08HJ6GXLC"
    assert result.duration == pytest.approx(2.612, abs=0.01)
    assert [(c.title, c.start, c.end) for c in result.chapters] == [
        ("An Unexpected Party", 0.0, 1.0),
        ("Roast Mutton", 1.0, 2.612),
    ]
    assert [t.start for t in result.toc] == [0.0, 1.0]
    assert result.cover is not None and result.cover.media_type == "image/jpeg"


def test_m4b_chapter_track(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "dune.m4b", b.m4b()))
    assert result.format == Format.M4B
    assert result.media_type == "audio/mp4"
    assert result.title == "Dune"
    assert [a.name for a in result.authors] == ["Frank Herbert"]
    assert [n.name for n in result.narrators] == ["Scott Brick", "Orlagh Cassidy"]
    assert result.sources["narrators"].source == "mp4"
    assert result.identifiers["asin"] == "B002V1OF70"
    assert result.duration == 60.0
    assert [(c.title, c.start, c.end) for c in result.chapters] == [
        ("Opening Credits", 0.0, 20.0),
        ("Chapitre \u00e9", 20.0, 60.0),
    ]
    assert result.cover is not None and result.cover.data == b.JPEG


def test_m4b_nero_chapters(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "dune.m4b", b.m4b(text_track=False, nero=True)))
    assert [(c.title, c.start, c.end) for c in result.chapters] == [
        ("Intro", 0.0, 30.0),
        ("Body", 30.0, 60.0),
    ]


@pytest.mark.parametrize(
    ("name", "builder", "fmt"), [("a.flac", b.flac, Format.FLAC), ("a.opus", b.opus, Format.OPUS)]
)
def test_vorbis_comment_audio(tmp_path: Path, name: str, builder: object, fmt: Format) -> None:
    result = run(b.write(tmp_path, name, builder()))  # type: ignore[operator]
    assert result.format == fmt
    assert result.title == "Pride and Prejudice"
    assert [n.name for n in result.narrators] == ["Rosamund Pike"]
    assert result.sources["narrators"].confidence >= 0.9
    assert result.duration == pytest.approx(10.0, abs=0.1)
    assert [(c.title, c.start) for c in result.chapters] == [
        ("Chapter One", 0.0),
        ("Chapter Two", 5.5),
    ]


# --- Filename heuristics and helpers -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "title", "author", "series", "index"),
    [
        (
            "Brandon Sanderson/Mistborn/02 - The Well of Ascension.epub",
            "The Well of Ascension",
            "Brandon Sanderson",
            "Mistborn",
            2.0,
        ),
        ("Terry Pratchett - Mort.epub", "Mort", "Terry Pratchett", None, None),
        (
            "Iain M. Banks - Culture 3 - Use of Weapons.mobi",
            "Use of Weapons",
            "Iain M. Banks",
            "Culture",
            3.0,
        ),
        ("Leviathan Wakes (The Expanse #1).epub", "Leviathan Wakes", None, "The Expanse", 1.0),
        ("Neil Gaiman/American Gods.m4b", "American Gods", "Neil Gaiman", None, None),
        ("The_Time_Machine.pdf", "The Time Machine", None, None, None),
    ],
)
def test_filename_guesses(
    tmp_path: Path,
    name: str,
    title: str,
    author: str | None,
    series: str | None,
    index: float | None,
) -> None:
    result = run(b.write(tmp_path, "upload.bin", b"just some text"), original_name=name)
    assert result.format == Format.UNKNOWN
    assert result.title == title
    assert [a.name for a in result.authors] == ([author] if author else [])
    assert result.series == series
    assert result.series_index == index


def test_filename_identifiers_and_folders_not_trusted_without_original_name(
    tmp_path: Path,
) -> None:
    result = run(b.write(tmp_path / "Someone Else", "Dune [9780306406157].epub", b"x"))
    assert result.identifiers == {"isbn": "9780306406157"}
    assert result.title == "Dune"
    assert result.authors == []  # the staging folder is not an author


def test_embedded_metadata_beats_filename(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "x.epub", b.epub2()), original_name="Wrong Person - Wrong.epub")
    assert result.title == "Leviathan Wakes"
    assert result.authors[0].name == "James S. A. Corey"


def test_text_helpers() -> None:
    assert meta_text.sort_name("Martin Luther King Jr.") == "King, Martin Luther, Jr."
    assert meta_text.sort_name("Ludwig van Beethoven") == "van Beethoven, Ludwig"
    assert meta_text.sort_name("Plato") == "Plato"
    assert meta_text.isbn("0-306-40615-2") == "0306406152"
    assert meta_text.isbn("978-0-306-40615-8") is None  # bad check digit
    assert meta_text.date("D:20201231235959Z") == ("2020-12-31", 2020)
    assert meta_text.date("March 1999") == ("1999", 1999)
    assert meta_text.split_people("Scott Brick, Orlagh Cassidy") == [
        "Scott Brick",
        "Orlagh Cassidy",
    ]
    assert meta_text.split_people("Tolkien, J. R. R.") == ["J. R. R. Tolkien"]
    assert meta_text.series("The Expanse, Book 3") == ("The Expanse", 3.0)


def test_result_serialises_to_json(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "book.epub", b.epub3()))
    data = json.loads(result.model_dump_json())
    assert data["format"] == "epub"
    assert isinstance(data["cover"]["data"], str)  # base64
    assert Extracted.model_validate_json(result.model_dump_json()).cover == result.cover


# --- Hostile and broken files -------------------------------------------------------------------


def test_zip_bomb_entry_is_refused(tmp_path: Path) -> None:
    bomb = b.zip_bytes(
        [("page1.jpg", b.JPEG), ("ComicInfo.xml", b"<ComicInfo>" + b" " * (50 * 1024 * 1024))]
    )
    assert len(bomb) < 1024 * 1024
    result = run(b.write(tmp_path, "bomb.cbz", bomb))
    assert result.format == Format.CBZ
    assert any("zip bomb" in w or "too large" in w for w in result.warnings)
    assert result.page_count == 1  # the rest of the archive is still read


def test_total_decompressed_budget(tmp_path: Path) -> None:
    pages = [(f"p{i}.jpg", os.urandom(300_000)) for i in range(5)]
    limits = Limits(max_total_bytes=200_000)
    result = run(b.write(tmp_path, "c.cbz", b.zip_bytes(pages)), limits=limits)
    assert any("too much decompressed data" in w for w in result.warnings)


def test_too_many_entries(tmp_path: Path) -> None:
    entries = [(f"p{i}.jpg", b.JPEG) for i in range(50)]
    result = run(b.write(tmp_path, "c.cbz", b.zip_bytes(entries)), limits=Limits(max_entries=10))
    assert any("too many entries" in w for w in result.warnings)
    assert result.page_count is None


def test_traversal_names_are_ignored(tmp_path: Path) -> None:
    extra = [("../../evil.jpg", b.JPEG), ("/abs/evil.jpg", b.JPEG), ("C:\\evil.jpg", b.JPEG)]
    result = run(b.write(tmp_path, "c.cbz", b.cbz(comicinfo=None, extra=extra)))
    assert result.page_count == 3
    assert any("unsafe names" in w for w in result.warnings)
    assert not (tmp_path.parent / "evil.jpg").exists()
    assert sorted(tmp_path.iterdir()) == [tmp_path / "c.cbz"]  # nothing extracted to disk


def test_safe_member_name() -> None:
    assert safe_member_name("a/./b/../c.jpg") == "a/c.jpg"
    assert safe_member_name("../x") is None
    assert safe_member_name("a/../../x") is None
    assert safe_member_name("/etc/passwd") is None
    assert safe_member_name("C:/x") is None


def test_epub_container_escaping_root(tmp_path: Path) -> None:
    container = b.CONTAINER.replace(b"OEBPS/content.opf", b"../../content.opf")
    data = b.zip_bytes(
        [("mimetype", b"application/epub+zip"), ("META-INF/container.xml", container)],
        stored_first=True,
    )
    result = run(b.write(tmp_path, "x.epub", data))
    assert result.format == Format.EPUB
    assert any("no package document" in w for w in result.warnings)


XXE_OPF = """<?xml version="1.0"?>
<!DOCTYPE package [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>&xxe;</dc:title></metadata>
  <manifest/><spine/>
</package>"""

LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>
<ComicInfo><Title>&lol3;</Title></ComicInfo>"""


def test_xxe_in_opf_is_refused(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "The Real Title.epub", b.epub2(XXE_OPF)))
    assert result.format == Format.EPUB
    assert any("unsafe XML" in w for w in result.warnings)
    assert result.title == "The Real Title"  # from the file name
    assert "root:" not in result.model_dump_json()


def test_billion_laughs_in_comicinfo(tmp_path: Path) -> None:
    result = run(b.write(tmp_path, "c.cbz", b.cbz(comicinfo=LAUGHS)))
    assert any("unsafe XML" in w for w in result.warnings)
    assert result.page_count == 3


def test_xxe_in_pdf_xmp(tmp_path: Path) -> None:
    xmp = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>'
    result = run(b.write(tmp_path, "x.pdf", b.pdf(xmp=xmp)))
    assert any("unsafe XML" in w for w in result.warnings)
    assert result.page_count == 3


@pytest.mark.parametrize("builder", [b.epub3, b.epub2, b.cbz, b.pdf, b.mp3, b.m4b, b.flac, b.opus])
@pytest.mark.parametrize("fraction", [0.1, 0.5, 0.9])
def test_truncated_files_do_not_crash(tmp_path: Path, builder: object, fraction: float) -> None:
    data: bytes = builder()  # type: ignore[operator]
    result = run(b.write(tmp_path, "Author - Title.bin", data[: int(len(data) * fraction)]))
    assert isinstance(result, Extracted)
    assert result.title  # at least the file name
    assert json.loads(result.model_dump_json())


@pytest.mark.parametrize(
    "data",
    [
        b"",
        os.urandom(4096),
        b"PK\x03\x04" + os.urandom(500),
        b"%PDF-1.7\n" + os.urandom(500),
        b"ID3\x04\x00\x00\x7f\x7f\x7f\x7f" + os.urandom(100),
        b"\x00\x00\x00\x20ftypM4B " + b"\xff" * 100,
        b"OggS" + os.urandom(100),
        b"fLaC" + os.urandom(100),
        b"Rar!\x1a\x07\x00" + os.urandom(100),
    ],
)
def test_garbage_does_not_crash(tmp_path: Path, data: bytes) -> None:
    result = run(b.write(tmp_path, "x.bin", data))
    assert isinstance(result, Extracted)


def test_mp4_with_huge_chapter_count(tmp_path: Path) -> None:
    data = b.m4b().replace(
        b"stts\x00\x00\x00\x00\x00\x00\x00\x02", b"stts\x00\x00\x00\x00\xff\xff\xff\xff"
    )
    result = run(b.write(tmp_path, "x.m4b", data))
    assert result.format == Format.M4B
    assert result.title == "Dune"


def test_missing_file_gives_warning(tmp_path: Path) -> None:
    result = run(tmp_path / "nope.epub")
    assert result.format == Format.UNKNOWN
    assert any("could not be read" in w for w in result.warnings)


def test_deadline_stops_parsing(tmp_path: Path) -> None:
    deadline = Deadline(0)
    time.sleep(0.01)
    result = extract_sync(b.write(tmp_path, "x.epub", b.epub3()), deadline=deadline)
    assert any("timed out" in w for w in result.warnings)


def test_async_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import echobook_server.metadata as metadata

    def slow(*args: object, **kwargs: object) -> Extracted:
        time.sleep(1.5)
        return Extracted()

    monkeypatch.setattr(metadata, "extract_sync", slow)
    path = b.write(tmp_path, "A Title.epub", b"x")

    async def timed() -> tuple[Extracted, float]:
        started = time.monotonic()
        found = await extract(path, limits=Limits(timeout=0.05))
        return found, time.monotonic() - started

    result, elapsed = asyncio.run(timed())
    assert elapsed < 1.4
    assert result.warnings == ["extraction timed out"]
    assert result.title == "A Title"


def test_archive_tool_output_is_capped(tmp_path: Path) -> None:
    if find_tool() is None:
        pytest.skip("no archive tool")
    data = b.rar4([("p1.jpg", b.JPEG + b"\x00" * 50_000)])
    result = run(b.write(tmp_path, "c.cbr", data), limits=Limits(max_entry_bytes=10_000))
    assert result.page_count == 1
    assert result.cover is None
    assert any("too large" in w for w in result.warnings)


def test_zipfile_module_is_not_tricked_by_sizes(tmp_path: Path) -> None:
    # An entry whose header claims a small size: zipfile stops at the claimed size, and the CRC
    # check then fails, which must become a warning.
    path = b.write(tmp_path, "c.cbz", b.zip_bytes([("p1.jpg", b.JPEG), ("p2.jpg", b.JPEG)]))
    raw = bytearray(path.read_bytes())
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo("p1.jpg")
    raw[info.header_offset + 22 : info.header_offset + 26] = (5).to_bytes(4, "little")
    path.write_bytes(bytes(raw))
    result = run(path)
    assert isinstance(result, Extracted)
