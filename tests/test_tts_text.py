"""Text preparation for text to speech: normalisation, chunking, offsets, estimates."""

from decimal import Decimal

import pytest

from echobook_server.tts import Chapter, estimate, normalize, prepare_chapter, split_into_chunks
from echobook_server.tts.text import Chunk


def _check_offsets(source: str, chunks: list[Chunk], limit: int) -> None:
    """Every chunk fits, is what its offsets point at (normalised), and chunks don't overlap."""
    previous_end = 0
    for chunk in chunks:
        assert 0 < len(chunk.text) <= limit
        assert chunk.start >= previous_end
        assert normalize(source[chunk.start : chunk.end]) == chunk.text
        previous_end = chunk.end
    # Nothing but whitespace is lost between chunks.
    joined = "".join(source[c.start : c.end] for c in chunks)
    assert "".join(joined.split()) == "".join(source.split())


def test_normalize_collapses_whitespace_and_keeps_paragraphs() -> None:
    text = "  One\ttwo\n three.\n\n\n  Four   five.  \r\n \r\nSix.\u00a0 "
    assert normalize(text) == "One two three.\n\nFour five.\n\nSix."


def test_short_text_is_one_chunk() -> None:
    text = "Hello there. How are you?\n\nFine."
    chunks = split_into_chunks(text, 100)
    assert [c.text for c in chunks] == ["Hello there. How are you?\n\nFine."]
    assert (chunks[0].start, chunks[0].end) == (0, len(text))


def test_splits_at_sentence_boundaries() -> None:
    text = "First sentence here. Second one is here! Third? Fourth sentence."
    chunks = split_into_chunks(text, 45)
    assert [c.text for c in chunks] == [
        "First sentence here. Second one is here!",
        "Third? Fourth sentence.",
    ]
    _check_offsets(text, chunks, 45)


def test_prefers_sentence_end_over_abbreviation_like_dots_inside_words() -> None:
    text = "Version 1.2 is out. It is good."
    assert [c.text for c in split_into_chunks(text, 20)] == ["Version 1.2 is out.", "It is good."]


def test_very_long_sentence_splits_at_clauses_then_words() -> None:
    clause = "and then the long road went on and on past the hills"
    text = ", ".join([clause] * 30) + "."
    chunks = split_into_chunks(text, 120)
    assert len(chunks) > 1
    _check_offsets(text, chunks, 120)
    # A run of words with no punctuation at all still splits at spaces.
    words = " ".join(["word"] * 500)
    chunks = split_into_chunks(words, 50)
    assert all(not c.text.startswith(" ") and not c.text.endswith(" ") for c in chunks)
    _check_offsets(words, chunks, 50)


def test_a_single_huge_word_is_cut_by_length() -> None:
    text = "x" * 250
    chunks = split_into_chunks(text, 100)
    assert [len(c.text) for c in chunks] == [100, 100, 50]
    _check_offsets(text, chunks, 100)


def test_cjk_text_splits_at_full_stops_without_spaces() -> None:
    sentence = "今日は良い天気です。"
    text = sentence * 20 + "\n\n" + "这是一个测试\uff01" * 10
    chunks = split_into_chunks(text, 50)
    _check_offsets(text, chunks, 50)
    assert all(c.text.endswith(("。", "\uff01")) for c in chunks)


def test_cjk_without_punctuation_is_cut_by_length() -> None:
    text = "漢" * 130
    chunks = split_into_chunks(text, 60)
    assert [len(c.text) for c in chunks] == [60, 60, 10]


def test_combining_marks_stay_with_their_letter() -> None:
    text = "e\u0301" * 10  # é as e + combining acute
    for chunk in split_into_chunks(text, 5):
        assert chunk.text[0] != "\u0301"


def test_empty_and_whitespace_chapters_have_no_chunks() -> None:
    assert split_into_chunks("") == []
    assert split_into_chunks(" \n\n\t ") == []
    prepared = prepare_chapter(0, Chapter(title="", text="  \n "))
    assert prepared.is_empty and prepared.characters == 0


def test_title_is_its_own_chunk() -> None:
    prepared = prepare_chapter(0, Chapter(title="Chapter  One", text="It began."))
    assert [(c.kind, c.text) for c in prepared.chunks] == [
        ("title", "Chapter One"),
        ("text", "It began."),
    ]
    prepared = prepare_chapter(0, Chapter(title="Chapter One", text="x"), read_title=False)
    assert [c.kind for c in prepared.chunks] == ["text"]


def test_paragraph_input_offsets_point_into_joined_text() -> None:
    chapter = Chapter(paragraphs=["First  paragraph.", "Second paragraph."])
    assert chapter.source_text == "First  paragraph.\n\nSecond paragraph."
    chunks = split_into_chunks(chapter.source_text, 20)
    assert [c.text for c in chunks] == ["First paragraph.", "Second paragraph."]
    assert chapter.source_text[chunks[1].start : chunks[1].end] == "Second paragraph."


def test_text_and_paragraphs_are_exclusive() -> None:
    with pytest.raises(ValueError):
        Chapter(text="a", paragraphs=["b"])


def test_default_limit_is_4096() -> None:
    text = ("A sentence of moderate length goes here. " * 400).strip()
    chunks = split_into_chunks(text)
    assert all(len(c.text) <= 4096 for c in chunks)
    assert len(chunks) == 5


def test_estimate_counts_characters_and_requests() -> None:
    chapters = [
        Chapter(title="One", text="Hello world. " * 100),
        Chapter(title="", text=""),
        Chapter(title="Two", text="Bye."),
    ]
    result = estimate(chapters, max_chunk_chars=500, price_per_million_chars=Decimal("15"))
    # Three 500-character chunks: the spaces between them aren't sent.
    body = len(normalize("Hello world. " * 100)) - 2
    assert result.characters == 3 + body + 3 + 4
    assert result.chapters == 3 and result.empty_chapters == 1
    assert result.requests == 1 + 3 + 1 + 1
    assert result.cost == (Decimal(15) * result.characters / 1_000_000).quantize(Decimal("0.0001"))
    assert result.duration_seconds == round(result.characters / 15)
    assert result.mp3_bytes == result.duration_seconds * 8000
    assert estimate(chapters).cost is None
