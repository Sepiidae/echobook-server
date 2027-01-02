"""Jellyfin reader, against a fake Jellyfin 10.10 (tests/imports/jellyfin_fake.py)."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from echobook_server.imports import (
    AssetKind,
    AuthenticationFailed,
    Capability,
    MediaKind,
    Secret,
    UnsafeURL,
)
from echobook_server.imports.jellyfin import (
    GROUP_PREFIX,
    JellyfinSource,
    authorization,
    device_id,
    sign_in,
)

from .helpers import Sink, collect, make_http
from .jellyfin_fake import (
    ANN,
    BASE,
    BEN,
    LIB,
    PASSWORD,
    TICKS,
    TOKEN,
    TRACK1,
    TRACK2,
    WALDEN,
    WILD,
    items,
    mock_jellyfin,
)


def source(**options: Any) -> JellyfinSource:
    return JellyfinSource(make_http(), BASE, token=Secret(TOKEN), username="ann", **options)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _all(src: JellyfinSource, what: str, **kw: Any) -> list[Any]:
    async with src:
        return await collect(getattr(src, what)(**kw))


def test_the_header_names_the_app_and_a_stable_device() -> None:
    device = device_id(BASE, "ann")
    assert device == device_id(BASE + "/", "ann") != device_id(BASE, "ben")
    header = authorization(device, "tok")
    assert header.startswith('MediaBrowser Client="EchoBook", Device="EchoBook server"')
    assert f'DeviceId="{device}"' in header and header.endswith(', Token="tok"')
    # Nothing can break out of the quotes.
    assert 'Token="a%22%2C b%25%C3%A9"' in authorization(device, 'a", b%é')


@respx.mock
def test_sign_in_exchanges_the_password_for_a_token() -> None:
    seen = mock_jellyfin(respx.mock)
    token = run(sign_in(make_http(), BASE, "ann", Secret(PASSWORD)))
    assert token.reveal() == TOKEN
    (request,) = seen["sign_in"]
    assert request.headers["Authorization"].startswith('MediaBrowser Client="EchoBook"')
    assert "Token=" not in request.headers["Authorization"]
    with pytest.raises(AuthenticationFailed):
        run(sign_in(make_http(), BASE, "ann", Secret("wrong")))


@respx.mock
def test_check_reports_the_server_and_user() -> None:
    mock_jellyfin(respx.mock)

    async def check() -> Any:
        async with source() as src:
            return await src.check()

    info = run(check())
    assert (info.name, info.version, info.user, info.is_admin) == (
        "Home Jellyfin",
        "10.10.3",
        "ann",
        False,
    )
    assert Capability.USERS not in info.capabilities
    request = respx.calls.last.request
    assert f'Token="{TOKEN}"' in request.headers["Authorization"]


@respx.mock
def test_only_books_libraries_are_listed() -> None:
    mock_jellyfin(respx.mock)
    libraries = run(_all(source(), "libraries"))
    assert [(lib.source_id, lib.name, lib.kind) for lib in libraries] == [
        (LIB, "Books", MediaKind.MIXED)
    ]


@respx.mock
def test_books_map_metadata_and_join_an_albums_files() -> None:
    seen = mock_jellyfin(respx.mock)
    books = {book.title: book for book in run(_all(source(page_size=2), "books"))}
    assert set(books) == {"Walden", "The Call of the Wild", "Moby-Dick"}
    # Paged two at a time, oldest first, books libraries only.
    params = seen["items"][0].url.params
    assert params["ParentId"] == LIB and params["IncludeItemTypes"] == "Book,AudioBook"
    assert params["SortBy"] == "DateCreated,SortName" and params["Limit"] == "2"
    assert [r.url.params["StartIndex"] for r in seen["items"]] == ["0", "2"]

    walden = books["Walden"]
    assert walden.source_id == WALDEN and walden.kind is MediaKind.EBOOK
    assert [(c.name, c.role) for c in walden.contributors] == [("Henry David Thoreau", "author")]
    assert [(s.name, s.index) for s in walden.series] == [("American Essays", "2")]
    assert {(i.scheme, i.value) for i in walden.identifiers} == {
        ("isbn", "9780691096124"),
        ("google", "abc123"),
    }
    assert (walden.publisher, walden.published, walden.rating) == ("Ticknor and Fields", "1854", 4)
    assert walden.genres == ("Philosophy",) and walden.tags == ("Classics",)
    (epub,) = walden.assets
    assert (epub.kind, epub.name, epub.media_type, epub.size) == (
        AssetKind.EBOOK,
        "Walden.epub",
        "application/epub+zip",
        1234,
    )
    assert epub.url == f"{BASE}/Items/{WALDEN}/Download"
    assert walden.cover is not None and walden.cover.url == f"{BASE}/Items/{WALDEN}/Images/Primary"
    assert walden.updated_at == datetime(2026, 6, 1, 10, tzinfo=UTC)

    moby = books["Moby-Dick"]
    assert moby.source_id.startswith(GROUP_PREFIX) and moby.kind is MediaKind.AUDIOBOOK
    assert [(a.source_id, a.index, a.duration) for a in moby.assets] == [
        (TRACK1, 0, 600),
        (TRACK2, 1, 900),
    ]
    assert moby.assets[0].url == f"{BASE}/Audio/{TRACK1}/stream?static=true"
    assert moby.assets[0].media_type == "audio/mpeg"
    assert [(c.name, c.role) for c in moby.contributors] == [
        ("Stewart Wills", "narrator"),
        ("Herman Melville", "author"),
    ]
    assert [(c.title, c.start) for c in moby.chapters] == [
        ("Loomings", 0),
        ("The Carpet-Bag", 600),
    ]
    assert moby.duration == 1500

    wild = books["The Call of the Wild"]
    assert wild.source_id == WILD and wild.duration == 3600
    assert [(c.title, c.start) for c in wild.chapters] == [
        ("Into the Primitive", 0),
        ("The Law of Club and Fang", 1800),
    ]
    assert wild.assets[0].media_type == "audio/mp4" and wild.cover is None


@respx.mock
def test_a_resync_only_brings_changed_books_and_whole_albums() -> None:
    mock_jellyfin(respx.mock, listing=lambda: items(walden_saved="2026-12-01T10:00:00.0000000Z"))
    since = datetime(2026, 7, 1, tzinfo=UTC)
    assert [b.title for b in run(_all(source(), "books", since=since))] == ["Walden"]


@respx.mock
def test_the_same_album_in_the_same_folder_stays_one_book_across_syncs() -> None:
    mock_jellyfin(respx.mock)
    first = {b.title: b.source_id for b in run(_all(source(), "books"))}
    second = {b.title: b.source_id for b in run(_all(source(page_size=1), "books"))}
    assert first == second


@respx.mock
def test_progress_in_ticks_per_book_and_across_an_albums_files() -> None:
    mock_jellyfin(respx.mock)
    books = {b.title: b.source_id for b in run(_all(source(), "books"))}
    progress = {p.book_id: p for p in run(_all(source(), "progress"))}
    assert set(progress) == {WALDEN, books["Moby-Dick"]}  # not started: not listed
    walden = progress[WALDEN]
    assert (walden.user_id, walden.fraction, walden.finished, walden.position.seconds) == (
        ANN,
        0.4,
        False,
        None,
    )
    moby = progress[books["Moby-Dick"]]
    # The first file played, two minutes into the second: 600 + 120 seconds of 1500.
    assert moby.position.seconds == 720 and moby.position.asset_id == TRACK2
    assert moby.fraction == pytest.approx(0.48) and moby.finished is False
    assert moby.updated_at == datetime(2026, 5, 2, 10, tzinfo=UTC)


@respx.mock
def test_a_whole_album_played_is_finished() -> None:
    def played() -> list[dict[str, Any]]:
        listed = items()
        for item in listed:
            if item["Id"] == TRACK2:
                item["UserData"] = {"Played": True, "PlaybackPositionTicks": 0}
        return listed

    mock_jellyfin(respx.mock, listing=played)
    (moby,) = [p for p in run(_all(source(), "progress")) if p.book_id.startswith(GROUP_PREFIX)]
    assert moby.finished is True and moby.fraction == 1.0


@respx.mock
def test_an_admin_token_reads_every_users_progress() -> None:
    ben = items(ann_progress=False)
    for item in ben:
        if item["Id"] == WILD:
            item["UserData"] = {"PlaybackPositionTicks": 90 * TICKS, "Played": False}
    mock_jellyfin(respx.mock, admin=True, ben_items=ben)
    users = run(_all(source(), "users"))
    assert [(u.source_id, u.username, u.is_admin) for u in users] == [
        (ANN, "ann", True),
        (BEN, "ben", False),
    ]
    progress = run(_all(source(), "progress"))
    bens = [p for p in progress if p.user_id == BEN]
    assert [(p.book_id, p.position.seconds, p.fraction) for p in bens] == [(WILD, 90, 0.025)]
    assert {p.user_id for p in progress} == {ANN, BEN}


@respx.mock
def test_users_are_empty_for_a_plain_user() -> None:
    mock_jellyfin(respx.mock)
    assert run(_all(source(), "users")) == []


@respx.mock
def test_downloads_stay_on_the_server_and_carry_the_token() -> None:
    seen = mock_jellyfin(respx.mock)

    async def go() -> bytes:
        async with source() as src:
            books = {b.title: b async for b in src.books()}
            sink = Sink()
            await src.download(books["Walden"].assets[0], sink, max_bytes=10_000_000)
            return bytes(sink.data)

    assert run(go()).startswith(b"PK")
    assert f'Token="{TOKEN}"' in seen["download"][0].headers["Authorization"]
    with pytest.raises(UnsafeURL):
        source().http.url("https://elsewhere.example/Items/x/Download")


@respx.mock
def test_ids_that_are_not_guids_never_reach_a_url() -> None:
    def odd() -> list[dict[str, Any]]:
        return [{**items()[1], "Id": "../../System/Restart"}]

    mock_jellyfin(respx.mock, listing=odd)
    assert run(_all(source(), "books")) == []


@respx.mock
def test_a_refused_token_is_an_authentication_failure() -> None:
    respx.get(f"{BASE}/Users/Me").mock(return_value=httpx.Response(401))

    async def check() -> Any:
        async with source() as src:
            return await src.check()

    with pytest.raises(AuthenticationFailed):
        run(check())
