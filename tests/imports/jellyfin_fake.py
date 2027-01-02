"""A small Jellyfin 10.10 server for respx: one books library with an EPUB, a two-file
audiobook (one album in one folder, listed out of order) and a single M4B, and ann's progress.
Shapes follow jellyfin/jellyfin's `BaseItemDto`, `UserItemDataDto` and `UserDto`."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import respx

BASE = "https://jellyfin.example"
TOKEN = "0123456789abcdef0123456789abcdef"
PASSWORD = "ann's jellyfin password"
ANN = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1"
BEN = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb2"
LIB = "11111111111111111111111111111111"
MUSIC = "22222222222222222222222222222222"
FOLDER = "ffffffffffffffffffffffffffffff01"
WALDEN = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeee01"
TRACK1 = "cccccccccccccccccccccccccccccc01"
TRACK2 = "cccccccccccccccccccccccccccccc02"
WILD = "dddddddddddddddddddddddddddddd01"
TICKS = 10_000_000


def items(
    ann_progress: bool = True, *, walden_saved: str = "2026-06-01T10:00:00.0000000Z"
) -> list[dict[str, Any]]:
    walden = {
        "Id": WALDEN,
        "Type": "Book",
        "Name": "Walden",
        "SortName": "walden",
        "Path": "/media/books/Thoreau/Walden.epub",
        "ParentId": "ffffffffffffffffffffffffffffff02",
        "Overview": "Life in the woods.",
        "People": [{"Name": "Henry David Thoreau", "Id": "9" * 32, "Type": "Author"}],
        "ProviderIds": {"Isbn": "9780691096124", "GoogleBooks": "abc123"},
        "Genres": ["Philosophy"],
        "Tags": ["Classics"],
        "Studios": [{"Name": "Ticknor and Fields"}],
        "ProductionYear": 1854,
        "CommunityRating": 8,
        "SeriesName": "American Essays",
        "IndexNumber": 2,
        "ImageTags": {"Primary": "tag1"},
        "MediaSources": [{"Size": 1234}],
        "DateCreated": "2026-01-01T10:00:00.0000000Z",
        "DateLastSaved": walden_saved,
        "UserData": {
            "Played": False,
            "PlayedPercentage": 40.0,
            "PlaybackPositionTicks": 0,
            "LastPlayedDate": "2026-06-02T09:00:00.0000000Z",
        },
    }
    track = {
        "Type": "AudioBook",
        "Album": "Moby-Dick",
        "ParentId": FOLDER,
        "AlbumArtists": [{"Name": "Herman Melville", "Id": "8" * 32}],
        "People": [{"Name": "Stewart Wills", "Type": "Composer"}],
        "ImageTags": {"Primary": "tag2"},
        "DateCreated": "2026-02-01T10:00:00.0000000Z",
        "DateLastSaved": "2026-02-01T10:00:00.0000000Z",
    }
    one = {
        **track,
        "Id": TRACK1,
        "Name": "Loomings",
        "IndexNumber": 1,
        "Path": "/media/books/Melville/Moby-Dick/01 Loomings.mp3",
        "RunTimeTicks": 600 * TICKS,
        "UserData": {"Played": True, "LastPlayedDate": "2026-05-01T10:00:00.0000000Z"},
    }
    two = {
        **track,
        "Id": TRACK2,
        "Name": "The Carpet-Bag",
        "IndexNumber": 2,
        "Path": "/media/books/Melville/Moby-Dick/02 The Carpet-Bag.mp3",
        "RunTimeTicks": 900 * TICKS,
        "UserData": {
            "Played": False,
            "PlaybackPositionTicks": 120 * TICKS,
            "LastPlayedDate": "2026-05-02T10:00:00.0000000Z",
        },
    }
    wild = {
        "Id": WILD,
        "Type": "AudioBook",
        "Name": "The Call of the Wild",
        "Path": "/media/books/London/The Call of the Wild.m4b",
        "ParentId": "ffffffffffffffffffffffffffffff03",
        "RunTimeTicks": 3600 * TICKS,
        "People": [{"Name": "Jack London", "Type": "Author"}],
        "Chapters": [
            {"Name": "Into the Primitive", "StartPositionTicks": 0},
            {"Name": "The Law of Club and Fang", "StartPositionTicks": 1800 * TICKS},
        ],
        "DateCreated": "2026-03-01T10:00:00.0000000Z",
        "UserData": {"Played": False, "PlaybackPositionTicks": 0},
    }
    listed = [two, walden, wild, one]  # one album's files apart, as Jellyfin may list them
    if not ann_progress:
        for item in listed:
            item["UserData"] = {"Played": False, "PlaybackPositionTicks": 0}
    return listed


def moby_mp3(track: int, title: str) -> bytes:
    """A file of the album, tagged as audiobook files usually are (the builders' default tag
    names another book, which would be sent for review)."""
    from .. import metadata_builders as b

    body = b"".join(
        [
            b._text_frame("TIT2", title),
            b._text_frame("TALB", "Moby-Dick"),
            b._text_frame("TPE1", "Herman Melville"),
            b._text_frame("TCOM", "Stewart Wills"),
            b._text_frame("TRCK", str(track)),
        ]
    )
    return b"ID3\x04\x00\x00" + b._syncsafe(len(body)) + body + b.MP3_FRAME * (100 + track)


def _wanted(item: dict[str, Any], params: httpx.QueryParams) -> bool:
    if params.get("ParentId") not in (None, LIB):
        return False
    types = (params.get("IncludeItemTypes") or "Book,AudioBook").split(",")
    if item["Type"] not in types:
        return False
    data = item.get("UserData") or {}
    flt = params.get("Filters")
    if flt == "IsPlayed":
        return data.get("Played") is True
    if flt == "IsResumable":
        return not data.get("Played") and bool(data.get("PlaybackPositionTicks"))
    return True


def mock_jellyfin(
    router: respx.Router,
    *,
    admin: bool = False,
    listing: Callable[[], list[dict[str, Any]]] = items,
    ben_items: list[dict[str, Any]] | None = None,
) -> dict[str, list[httpx.Request]]:
    """Routes for the fake server; returns the requests each kind of route saw."""
    seen: dict[str, list[httpx.Request]] = {"sign_in": [], "items": [], "download": []}

    def sign_in(request: httpx.Request) -> httpx.Response:
        seen["sign_in"].append(request)
        body = json.loads(request.content)
        if body.get("Username") != "ann" or body.get("Pw") != PASSWORD:
            return httpx.Response(401)
        return httpx.Response(200, json={"AccessToken": TOKEN, "User": {"Id": ANN}})

    def listing_for(user: str) -> Callable[[httpx.Request], httpx.Response]:
        def respond(request: httpx.Request) -> httpx.Response:
            seen["items"].append(request)
            params = request.url.params
            pool = listing() if user == ANN else (ben_items or [])
            matched = [i for i in pool if _wanted(i, params)]
            start, limit = int(params.get("StartIndex", 0)), int(params.get("Limit", 100))
            return httpx.Response(
                200,
                json={
                    "Items": matched[start : start + limit],
                    "TotalRecordCount": len(matched),
                    "StartIndex": start,
                },
            )

        return respond

    def download(request: httpx.Request) -> httpx.Response:
        seen["download"].append(request)
        from .. import metadata_builders as b

        path = request.url.path
        if path.endswith(f"{WALDEN}/Download"):
            return httpx.Response(
                200, content=b.epub3(), headers={"Content-Type": "application/epub+zip"}
            )
        if WILD in path:
            return httpx.Response(200, content=b.m4b(), headers={"Content-Type": "audio/mp4"})
        track = (1, "Loomings") if TRACK1 in path else (2, "The Carpet-Bag")
        return httpx.Response(200, content=moby_mp3(*track), headers={"Content-Type": "audio/mpeg"})

    def cover(_request: httpx.Request) -> httpx.Response:
        import io

        from PIL import Image

        out = io.BytesIO()
        Image.new("RGB", (60, 90), (120, 30, 30)).save(out, "JPEG")
        return httpx.Response(200, content=out.getvalue(), headers={"Content-Type": "image/jpeg"})

    router.post(f"{BASE}/Users/AuthenticateByName").mock(side_effect=sign_in)
    router.get(f"{BASE}/System/Info/Public").respond(
        json={"ServerName": "Home Jellyfin", "Version": "10.10.3", "Id": "x"}
    )
    router.get(f"{BASE}/Users/Me").respond(
        json={"Id": ANN, "Name": "ann", "Policy": {"IsAdministrator": admin, "IsDisabled": False}}
    )
    router.get(f"{BASE}/Users/{ANN}/Views").respond(
        json={
            "Items": [
                {"Id": LIB, "Name": "Books", "CollectionType": "books"},
                {"Id": MUSIC, "Name": "Music", "CollectionType": "music"},
            ],
            "TotalRecordCount": 2,
        }
    )
    router.get(f"{BASE}/Users/{ANN}/Items").mock(side_effect=listing_for(ANN))
    router.get(f"{BASE}/Users/{BEN}/Items").mock(side_effect=listing_for(BEN))
    if admin:
        router.get(f"{BASE}/Users").respond(
            json=[
                {"Id": ANN, "Name": "ann", "Policy": {"IsAdministrator": True}},
                {"Id": BEN, "Name": "ben", "Policy": {"IsAdministrator": False}},
            ]
        )
    else:
        router.get(f"{BASE}/Users").respond(403)
    router.get(url__regex=rf"{BASE}/Items/[0-9a-f]+/Download").mock(side_effect=download)
    router.get(url__regex=rf"{BASE}/Audio/[0-9a-f]+/stream").mock(side_effect=download)
    router.get(url__regex=rf"{BASE}/Items/[0-9a-f]+/Images/Primary").mock(side_effect=cover)
    return seen
