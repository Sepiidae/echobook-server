"""Chapter detection for audiobook generation: EPUB tables of contents, spine fallback, and the
formats that can't be read aloud."""

from pathlib import Path

import pytest

from echobook_server.readalong.text import spine_text
from echobook_server.tts.extract import PIECE_SEPARATOR, UnsupportedBook, detect_chapters

from . import metadata_builders as b
from . import tts_books


def _doc(body: str) -> bytes:
    return (
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title>'
        '<script>alert("never")</script><style>p{}</style></head>'
        f"<body>{body}</body></html>"
    ).encode()


def test_spine_text_counts_like_the_clients() -> None:
    """The cases of echobook-reader's content.rs tests: the same text and offsets."""
    parsed = spine_text(
        _doc(
            """<h1 id="top">Chapter   One</h1>
               <p id="p1">It was a <em>dark</em> and <b>stormy</b>
                  night.</p>
               <div><p>Nested <a href="ch2.xhtml#x">link</a></p></div>
               <img src="../images/fig.png" alt="A figure"/>
               <p>Line<br/>break</p>
               <script>document.write("no")</script>"""
        )
    )
    assert parsed.title == "T" and parsed.heading == "Chapter One"
    assert parsed.text == (
        "Chapter One\n\nIt was a dark and stormy night.\n\nNested link\n\nLine\nbreak"
    )
    assert parsed.ids == {"top": 0, "p1": 13}
    assert spine_text(_doc("<pre>a  b\n  c</pre><p>  x  </p>")).text == "a  b\n  c\n\nx"
    assert spine_text(_doc("<p>caf&eacute;&#160;au\u00a0lait</p>")).text == "café au lait"


def test_epub_chapters_follow_the_table_of_contents(tmp_path: Path) -> None:
    path = b.write(tmp_path, "book.epub", tts_books.epub())
    found = detect_chapters(path, "epub")
    assert found.method == "toc"
    titles = [c.title for c in found.chapters]
    assert titles == ["Contents", "The Beginning", "The Middle", "The End"]
    contents, beginning, middle, end = found.chapters
    assert contents.include is False  # front matter is suggested out
    assert beginning.include and middle.include and end.include
    # The fragment splits the first document: each chapter gets only its own text, and its
    # pieces say where in each spine item's text it came from.
    one = spine_text(tts_books.ONE).text
    assert beginning.text.strip() == (
        "One\n\nIt was a bright cold day in April.\n\nThe clocks were striking thirteen."
    )
    assert middle.text == "Two\n\nHalfway there & still going."
    assert middle.href == "OEBPS/text/one.xhtml#middle"
    assert end.text == "Three\n\nAnd so it ended.\n\nQuietly."
    for chapter in (beginning, middle, end):
        assert chapter.text == PIECE_SEPARATOR.join(
            spine_text(tts_books.ONE if p.href.endswith("one.xhtml") else tts_books.TWO).text[
                p.start : p.end
            ]
            for p in chapter.pieces
        )
    (piece,) = middle.pieces
    assert (piece.spine, piece.href, piece.end, piece.length) == (
        1,
        "OEBPS/text/one.xhtml",
        len(one),
        len(one),
    )
    assert one[piece.start :].startswith("Two")


def test_epub_without_a_toc_has_a_chapter_per_spine_document(tmp_path: Path) -> None:
    path = b.write(tmp_path, "book.epub", tts_books.epub(with_nav=False))
    found = detect_chapters(path, "epub")
    assert found.method == "spine"
    assert [(c.title, c.include) for c in found.chapters] == [
        ("Contents", False),
        ("One", True),
        ("Three", True),
    ]
    assert found.chapters[1].href == "OEBPS/text/one.xhtml"


def test_formats_without_text_are_refused(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedBook, match="M4B books can't be read aloud"):
        detect_chapters(b.write(tmp_path, "a.m4b", b.m4b()), "m4b")
    with pytest.raises(UnsupportedBook, match="no text"):
        detect_chapters(b.write(tmp_path, "a.pdf", b.pdf(image=False)), "pdf")
    with pytest.raises(UnsupportedBook, match="can't be read"):
        detect_chapters(b.write(tmp_path, "a.epub", b"not a zip"), "epub")
