"""Saved import connections: settings checks, sealing, opening every kind, and the mapping
from a source's records to ingest proposals."""

from pathlib import Path

import pytest

from echobook_server.imports import (
    Asset,
    AssetKind,
    AudiobookshelfSource,
    Book,
    BookloreSource,
    CalibreLibrarySource,
    CalibreServerSource,
    Contributor,
    Identifier,
    KavitaSource,
    KomgaSource,
    SeriesRef,
    StorytellerSource,
)
from echobook_server.imports import connections as c
from echobook_server.imports.mapping import (
    asset_key,
    book_assets,
    file_names,
    fingerprint,
    merge,
    proposal,
)
from echobook_server.library.metadata import BookMetadata
from echobook_server.security.crypto import SecretBox

from .helpers import make_http

URL = "https://library.example"


@pytest.mark.parametrize(
    ("kind", "secrets", "config", "expected"),
    [
        ("audiobookshelf", {"token": "t"}, {}, AudiobookshelfSource),
        ("calibre-server", {}, {}, CalibreServerSource),
        ("calibre-server", {"password": "p"}, {"username": "u"}, CalibreServerSource),
        ("kavita", {"api_key": "k"}, {}, KavitaSource),
        ("komga", {"api_key": "k"}, {}, KomgaSource),
        ("komga", {"password": "p"}, {"username": "u"}, KomgaSource),
        ("booklore", {"token": "t"}, {}, BookloreSource),
        ("booklore", {"password": "p"}, {"username": "u"}, BookloreSource),
        ("storyteller", {"token": "t"}, {}, StorytellerSource),
        ("storyteller", {"password": "p"}, {"username": "u"}, StorytellerSource),
    ],
)
def test_every_network_kind_opens(
    kind: str, secrets: dict[str, str], config: dict[str, str], expected: type
) -> None:
    spec = c.kind_of(kind)
    clean = c.clean_config(spec, {"url": URL + "/", **config}, [], is_admin=False)
    assert clean["url"] == URL
    c.check_secrets(spec, secrets, clean)
    source = c.open_source(make_http(), kind, clean, secrets, [])
    assert isinstance(source, expected)
    assert "t" not in repr(source).replace(URL, "").replace(type(source).__name__, "")


def test_required_and_unknown_credentials() -> None:
    with pytest.raises(c.SettingsError, match="needs api_key or password"):
        c.check_secrets(c.kind_of("komga"), {}, {})
    with pytest.raises(c.SettingsError, match="password needs a username"):
        c.check_secrets(c.kind_of("komga"), {"password": "p"}, {})
    with pytest.raises(c.SettingsError, match="doesn't take"):
        c.check_secrets(c.kind_of("kavita"), {"api_key": "k", "token": "t"}, {})
    with pytest.raises(c.SettingsError, match="unknown settings"):
        c.clean_config(c.kind_of("kavita"), {"url": URL, "bogus": 1}, [], False)
    with pytest.raises(c.SettingsError, match="unknown kind"):
        c.kind_of("goodreads")


def test_secrets_are_sealed_for_their_purpose() -> None:
    box = SecretBox(b"k" * 40)
    sealed = c.seal(box, {"token": "hidden-value"})
    assert sealed is not None and "hidden-value" not in sealed
    assert c.unseal(box, sealed) == {"token": "hidden-value"}
    assert c.seal(box, {}) is None and c.unseal(box, None) == {}
    with pytest.raises(Exception):  # noqa: B017 - any failure: another purpose can't open it
        box.open(sealed, "storage-secrets")


def test_folders_are_confined_to_the_allowed_roots(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    library = root / "Calibre Library"
    library.mkdir(parents=True)
    outside = tmp_path / "other"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    assert c.confine(str(library), [root]) == library.resolve()
    for bad in (str(outside), str(root / "link"), "relative/path", str(root / "nope")):
        with pytest.raises(c.SettingsError):
            c.confine(bad, [root])
    with pytest.raises(c.SettingsError, match="ECHOBOOK_IMPORT_ROOTS"):
        c.confine(str(library), [])
    # Checked again when opened: a root taken away closes the connection.
    config = {"path": str(library)}
    assert isinstance(
        c.open_source(make_http(), "calibre-library", config, {}, [root]), CalibreLibrarySource
    )
    with pytest.raises(c.SettingsError):
        c.open_source(make_http(), "calibre-library", config, {}, [outside])


BOOK = Book(
    source_id="42",
    title="  Wizards   First Rule ",
    contributors=(
        Contributor("Terry Goodkind", sort_name="Goodkind, Terry"),
        Contributor("Sam Tsoutsouvas", role="narrator"),
        Contributor("Someone", role="colorist"),
        Contributor("Nobody", role="cook"),
    ),
    series=(SeriesRef("Sword of Truth", "1.5"),),
    published="2008",
    language="en",
    identifiers=(Identifier("ISBN", "9781423306993"), Identifier("asin", "B002V0QK4C")),
    tags=("Favourites",),
    genres=("Fantasy",),
    assets=(
        Asset(AssetKind.AUDIO, "02.mp3", source_id="b", index=2, url="https://x/2"),
        Asset(AssetKind.AUDIO, "01.mp3", source_id="a", index=1, url="https://x/1"),
        Asset(AssetKind.EBOOK, "book.epub", source_id="e", url="https://x/e"),
        Asset(AssetKind.SUPPLEMENT, "booklet.pdf", url="https://x/s"),
        Asset(AssetKind.EBOOK, "nowhere.epub"),
    ),
)


def test_proposal_maps_the_source_metadata() -> None:
    meta = proposal(BOOK)
    assert meta.title == "Wizards First Rule"
    assert [(p.name, p.role) for p in meta.contributors] == [
        ("Terry Goodkind", "author"),
        ("Sam Tsoutsouvas", "narrator"),
        ("Someone", "illustrator"),
    ]
    assert meta.series == "Sword of Truth" and meta.series_index == 1.5
    assert meta.identifiers == {"isbn": "9781423306993", "asin": "B002V0QK4C"}
    assert meta.subjects == ["Fantasy", "Favourites"]
    # A value that doesn't fit is dropped, not the whole proposal.
    odd = proposal(Book(source_id="1", title="T", published="not a date", language="x" * 50))
    assert odd.title == "T" and odd.published is None


def test_merge_prefers_the_source_and_keeps_what_files_add() -> None:
    found = BookMetadata(
        title="wizards_first_rule", description="From the file", identifiers={"uuid": "u"}
    )
    merged = merge(found, proposal(BOOK))
    assert merged.title == "Wizards First Rule"
    assert merged.description == "From the file"
    assert merged.identifiers["uuid"] == "u" and merged.identifiers["isbn"]


def test_assets_fingerprint_and_names() -> None:
    assets = book_assets(BOOK)
    assert [a.name for a in assets] == ["01.mp3", "02.mp3", "book.epub"]
    assert fingerprint(assets) == fingerprint(list(reversed(assets)))
    assert fingerprint(assets) != fingerprint(assets[:2])
    assert asset_key(assets[0]) == "audio:a"
    cover = Asset(AssetKind.COVER, "c", media_type="image/png")
    same = [Asset(AssetKind.EBOOK, "../x.epub"), Asset(AssetKind.EBOOK, "x.epub")]
    assert file_names(same, cover) == ["x.epub", "x (2).epub", "cover.png"]


def test_downloads_check_for_a_cancel_between_chunks() -> None:
    import asyncio

    from echobook_server.imports import sync
    from echobook_server.jobs import Cancelled

    class Ctx:
        checks = 0

        async def checkpoint(self) -> None:
            self.checks += 1
            if self.checks == 2:
                raise Cancelled()

    ctx = Ctx()
    written: list[bytes] = []
    write = sync._writer(ctx, written.append)  # type: ignore[arg-type]
    chunk = b"x" * (sync.CHECK_EVERY // 2)

    async def go() -> None:
        for _ in range(10):
            await write(chunk)

    with pytest.raises(Cancelled):
        asyncio.run(go())
    assert ctx.checks == 2 and len(written) == 4
