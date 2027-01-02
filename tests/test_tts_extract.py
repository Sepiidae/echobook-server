"""Chapter detection for audiobook generation: EPUB tables of contents, spine fallback, and the
formats that can't be read aloud."""

from pathlib import Path

import pytest

from echobook_server.tts.extract import UnsupportedBook, detect_chapters, html_text

from . import metadata_builders as b
from . import tts_books


def test_html_text_keeps_paragraphs_and_skips_scripts() -> None:
    parsed = html_text(tts_books.ONE)
    assert parsed.heading == "One"
    text = " ".join(parsed.text.split())
    assert "bright cold day" in text and "& still going" in text
    assert "ignored" not in text and "color" not in text
    assert parsed.text[parsed.ids["middle"] :].lstrip().startswith("Two")


def test_epub_chapters_follow_the_table_of_contents(tmp_path: Path) -> None:
    path = b.write(tmp_path, "book.epub", tts_books.epub())
    found = detect_chapters(path, "epub")
    assert found.method == "toc"
    titles = [c.title for c in found.chapters]
    assert titles == ["Contents", "The Beginning", "The Middle", "The End"]
    contents, beginning, middle, end = found.chapters
    assert contents.include is False  # front matter is suggested out
    assert beginning.include and middle.include and end.include
    # The fragment splits the first document: each chapter gets only its own text.
    assert beginning.text == (
        "One\n\nIt was a bright cold day in April.\n\nThe clocks were striking thirteen."
    )
    assert middle.text == "Two\n\nHalfway there & still going."
    assert middle.href == "OEBPS/text/one.xhtml#middle"
    assert end.text == "Three\n\nAnd so it ended.\n\nQuietly."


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
