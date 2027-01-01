import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from echobook_server.imports import (
    AssetKind,
    Book,
    MediaKind,
    ResponseTooLarge,
    SourceUnavailable,
    UnsafePath,
)
from echobook_server.imports.calibre_library import CalibreLibrarySource
from echobook_server.imports.models import Asset

from .calibre_schema import CalibreDb
from .helpers import Sink, collect, run


def _file(path: Path, data: bytes = b"data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def library(tmp_path: Path) -> Path:
    root = tmp_path / "Calibre Library"
    db = CalibreDb(root)
    dune = db.add_book(
        "Dune",
        path="Frank Herbert/Dune (1)",
        authors=(("Frank Herbert", "Herbert, Frank"),),
        series=("Dune", 1.0),
        tags=("Science Fiction", "Classics"),
        languages=("eng",),
        identifiers={"isbn": "9780441013593", "GOODREADS": "234225"},
        publisher="Ace",
        rating=8,
        comments="<p>Desert planet.</p>",
        formats={"EPUB": "Dune - Frank Herbert", "M4B": "Dune - Frank Herbert"},
        has_cover=True,
        pubdate="1965-08-01 00:00:00+00:00",
        uuid="6f1c2b0e-1111-4aaa-8bbb-222233334444",
    )
    _file(root / "Frank Herbert/Dune (1)/Dune - Frank Herbert.epub", b"epub-bytes")
    _file(root / "Frank Herbert/Dune (1)/Dune - Frank Herbert.m4b", b"audio")
    _file(root / "Frank Herbert/Dune (1)/cover.jpg", b"\xff\xd8jpeg")
    messiah = db.add_book(
        "Dune Messiah",
        path="Frank Herbert/Dune Messiah (2)",
        authors=(("Frank Herbert", "Herbert, Frank"), ("Brian Herbert", "Herbert, Brian")),
        series=("Dune", 2.5),
        formats={"PDF": "Dune Messiah", "EPUB": "missing"},
        last_modified="2025-06-01 00:00:00+00:00",
    )
    _file(root / "Frank Herbert/Dune Messiah (2)/Dune Messiah.pdf")
    comic = db.add_book("Saga 1", path="BKV/Saga 1 (3)", formats={"CBZ": "Saga 1"})
    _file(root / "BKV/Saga 1 (3)/Saga 1.cbz")

    shelf = db.add_custom_column("shelf", "Shelf", "text", normalized=True, is_multiple=True)
    db.set_custom(shelf, dune, "Favourites")
    db.set_custom(shelf, dune, "Re-read")
    read = db.add_custom_column("read", "Read", "bool", normalized=False)
    db.set_custom(read, dune, 1)
    reading = db.add_custom_column("order", "Reading order", "series", normalized=True)
    db.set_custom(reading, messiah, "Chronological", 4.0)
    db.add_custom_column("combo", "Combined", "composite", normalized=False)
    db.conn.execute("DROP TABLE custom_column_4")  # composite columns have no value table

    db.conn.executemany(
        "INSERT INTO last_read_positions (book, format, user, device, cfi, epoch, pos_frac)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (dune, "EPUB", "_", "_", "epubcfi(/6/4!/4/2)", 1700000000.0, 0.25),
            (dune, "EPUB", "_", "phone", "epubcfi(/6/8!/4/2)", 1700000500.0, 0.5),
            (comic, "CBZ", "alice", "web", "epubcfi(/6/2)", 1700000100.0, 1.5),
        ],
    )
    db.conn.executemany(
        "INSERT INTO annotations (book, format, user_type, user, timestamp, annot_id,"
        " annot_type, annot_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                dune,
                "EPUB",
                "local",
                "viewer",
                1700000000.0,
                "b1",
                "bookmark",
                '{"type": "bookmark", "title": "Litany", "pos": "epubcfi(/6/10)",'
                ' "pos_type": "epubcfi", "timestamp": "2023-11-14T22:13:20.000Z"}',
            ),
            (dune, "EPUB", "local", "viewer", 1.0, "b2", "bookmark", '{"removed": true}'),
            (dune, "EPUB", "local", "viewer", 1.0, "b3", "bookmark", "not json"),
            (dune, "EPUB", "local", "viewer", 1.0, "h1", "highlight", '{"highlighted_text": "x"}'),
        ],
    )
    db.close()
    return root


def _books(root: Path, **kwargs: object) -> list[Book]:
    async def scenario() -> list[Book]:
        async with CalibreLibrarySource(root, batch_size=2) as source:
            return await collect(source.books(**kwargs))  # type: ignore[arg-type]

    return run(scenario)


def test_reads_books_with_metadata_files_and_custom_columns(library: Path) -> None:
    books = _books(library)
    assert [b.title for b in books] == ["Dune", "Dune Messiah", "Saga 1"]
    dune = books[0]
    assert dune.library_id == "0b5e8c3a-9c1e-4d55-9a57-1a0d2c3b4e5f"
    assert dune.kind is MediaKind.MIXED
    assert [(c.name, c.sort_name, c.role) for c in dune.contributors] == [
        ("Frank Herbert", "Herbert, Frank", "author")
    ]
    assert [(s.name, s.index) for s in dune.series] == [("Dune", "1")]
    assert dune.tags == ("Science Fiction", "Classics")
    assert dune.language == "eng"
    assert dune.publisher == "Ace"
    assert dune.rating == 4.0
    assert dune.description == "<p>Desert planet.</p>"
    assert dune.published == "1965-08-01"
    assert {(i.scheme, i.value) for i in dune.identifiers} == {
        ("isbn", "9780441013593"),
        ("goodreads", "234225"),
        ("uuid", "6f1c2b0e-1111-4aaa-8bbb-222233334444"),
    }
    assert dune.added_at == datetime(2024, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    kinds = {a.kind: a for a in dune.assets}
    assert kinds[AssetKind.EBOOK].name == "Dune - Frank Herbert.epub"
    assert kinds[AssetKind.EBOOK].media_type == "application/epub+zip"
    assert kinds[AssetKind.EBOOK].size == len(b"epub-bytes")
    assert kinds[AssetKind.AUDIO].source_id == "1:M4B"
    assert dune.cover is not None and dune.cover.kind is AssetKind.COVER
    assert dict(dune.extra) == {"Shelf": "Favourites, Re-read", "Read": "true"}

    messiah = books[1]
    assert messiah.published is None  # Calibre's undefined date
    assert [c.name for c in messiah.contributors] == ["Frank Herbert", "Brian Herbert"]
    assert messiah.series[0].index == "2.5"
    assert [a.name for a in messiah.assets] == ["Dune Messiah.pdf"]  # the missing EPUB is dropped
    assert messiah.kind is MediaKind.EBOOK
    assert dict(messiah.extra) == {"Reading order": "Chronological [4]"}
    assert books[2].kind is MediaKind.COMIC


def test_since_returns_only_changed_books(library: Path) -> None:
    books = _books(library, since=datetime(2025, 1, 1, tzinfo=UTC))
    assert [b.title for b in books] == ["Dune Messiah"]


def test_other_library_id_yields_nothing(library: Path) -> None:
    assert _books(library, library_id="elsewhere") == []


def test_libraries_authors_series(library: Path) -> None:
    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            info = await source.check()
            assert info.name == "Calibre library"
            [lib] = await collect(source.libraries())
            assert lib.name == "Calibre Library"
            authors = await collect(source.authors())
            assert [(a.name, a.sort_name) for a in authors] == [
                ("Frank Herbert", "Herbert, Frank"),
                ("Brian Herbert", "Herbert, Brian"),
            ]
            [series] = await collect(source.series())
            assert (series.name, series.book_count) == ("Dune", 2)

    run(scenario)


def test_progress_keeps_the_latest_position_per_user_and_book(library: Path) -> None:
    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            progress = sorted(await collect(source.progress()), key=lambda p: p.user_id)
        assert [(p.user_id, p.book_id) for p in progress] == [("_", "1"), ("alice", "3")]
        assert progress[0].position.locator == "epubcfi(/6/8!/4/2)"
        assert progress[0].position.asset_id == "1:EPUB"
        assert progress[0].fraction == 0.5
        assert progress[0].updated_at == datetime.fromtimestamp(1700000500, UTC)
        assert progress[1].fraction == 1.0  # clamped

    run(scenario)


def test_bookmarks_skip_removed_broken_and_highlights(library: Path) -> None:
    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            [mark] = await collect(source.bookmarks())
        assert mark.title == "Litany"
        assert mark.position.locator == "epubcfi(/6/10)"
        assert mark.user_id == "viewer"
        assert mark.source_id == "b1"
        assert mark.created_at == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)

    run(scenario)


def test_download_streams_the_file(library: Path) -> None:
    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            [book, *_] = await collect(source.books())
            epub = next(a for a in book.assets if a.kind is AssetKind.EBOOK)
            sink = Sink()
            result = await source.download(epub, sink, max_bytes=1024)
        assert bytes(sink.data) == b"epub-bytes"
        assert result.sha256 == hashlib.sha256(b"epub-bytes").hexdigest()
        assert result.extension == ".epub"

    run(scenario)


def test_download_stops_past_max_bytes(library: Path) -> None:
    big = _file(library / "Frank Herbert/Dune (1)/Dune - Frank Herbert.m4b", b"x" * 600_000)

    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            asset = Asset(kind=AssetKind.AUDIO, name="big.m4b", path=big)
            with pytest.raises(ResponseTooLarge):
                await source.download(asset, Sink(), max_bytes=100_000)

    run(scenario)


def test_download_refuses_a_path_outside_the_library(library: Path, tmp_path: Path) -> None:
    outside = _file(tmp_path / "secret.txt", b"secret")

    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            asset = Asset(kind=AssetKind.EBOOK, name="x", path=outside)
            with pytest.raises(UnsafePath):
                await source.download(asset, Sink(), max_bytes=1024)

    run(scenario)


def test_database_is_never_modified(library: Path) -> None:
    db = library / "metadata.db"
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    _books(library)

    async def scenario() -> None:
        async with CalibreLibrarySource(library) as source:
            await collect(source.progress())
            await collect(source.bookmarks())

    run(scenario)
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    assert sorted(p.name for p in library.iterdir() if p.name.startswith("metadata")) == [
        "metadata.db"
    ]


def test_missing_database_is_reported(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with CalibreLibrarySource(tmp_path) as source:
            with pytest.raises(SourceUnavailable):
                await source.check()

    run(scenario)


# -- hostile libraries ---------------------------------------------------------------------


@pytest.fixture
def hostile(tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    outside = tmp_path / "outside"
    _file(outside / "secret.epub", b"secret")
    _file(outside / "book" / "evil.epub", b"secret")
    db = CalibreDb(root)
    db.add_book("Climb", path="../outside", formats={"EPUB": "secret"})
    db.add_book("Absolute", path=str(outside), formats={"EPUB": "secret"})
    db.add_book("Name climb", path="A/B", formats={"EPUB": "../../../outside/secret"})
    db.add_book("Format climb", path="A/B", formats={"../X": "ok"})
    db.add_book("Linked file", path="A/Linked", formats={"EPUB": "link"}, has_cover=True)
    db.add_book("Linked folder", path="A/Folder", formats={"EPUB": "evil"})
    db.add_book("Good", path="A/B", formats={"EPUB": "ok"})
    db.close()
    _file(root / "A/B/ok.epub")
    (root / "A/Linked").mkdir(parents=True)
    os.symlink(outside / "secret.epub", root / "A/Linked/link.epub")
    os.symlink(outside / "secret.epub", root / "A/Linked/cover.jpg")
    os.symlink(outside / "book", root / "A/Folder")
    return root


def test_paths_leaving_the_library_are_dropped(hostile: Path) -> None:
    books = {b.title: b for b in _books(hostile)}
    # Every book is still listed, but only the file inside the library is offered.
    assert set(books) == {
        "Climb",
        "Absolute",
        "Name climb",
        "Format climb",
        "Linked file",
        "Linked folder",
        "Good",
    }
    for title, book in books.items():
        if title == "Good":
            assert [a.name for a in book.assets] == ["ok.epub"]
        else:
            assert book.assets == (), title
            assert book.cover is None
    root = hostile.resolve()
    for book in books.values():
        for asset in book.assets:
            assert asset.path is not None and asset.path.is_relative_to(root)


def test_symlinked_database_outside_the_library_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    CalibreDb(real).close()
    root = tmp_path / "lib"
    root.mkdir()
    os.symlink(real / "metadata.db", root / "metadata.db")

    async def scenario() -> None:
        async with CalibreLibrarySource(root) as source:
            with pytest.raises(UnsafePath):
                await source.check()

    run(scenario)


def test_not_a_database(tmp_path: Path) -> None:
    (tmp_path / "metadata.db").write_bytes(b"not sqlite at all" * 100)

    async def scenario() -> None:
        async with CalibreLibrarySource(tmp_path) as source:
            with pytest.raises(Exception, match="not a readable Calibre database"):
                await source.check()

    run(scenario)
