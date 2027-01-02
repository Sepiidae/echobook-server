"""Reading and listening through the API: progress, bookmarks, the read-along sync map, and
entries inside EPUBs and comics. Runs on every database (see conftest.py); books arrive through
the real ingest pipeline and the app's own worker runs the jobs."""

import json
import time
from typing import Any

import pytest

from echobook_server.library import entries
from echobook_server.metadata.safety import ExtractionError
from echobook_server.readalong import smil
from echobook_server.readalong.build import FileInfo, Inputs, build

from . import metadata_builders as b
from . import test_ingest
from .test_ingest import World

fast = test_ingest.fast
world = test_ingest.world

CONTAINER = b.CONTAINER

OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:12345678-1234-1234-1234-1234567890ab</dc:identifier>
    <dc:title>Narrated Book</dc:title>
    <dc:creator>Some Author</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml" {mo1}/>
    <item id="c2" href="text/ch2.xhtml" media-type="application/xhtml+xml" {mo2}/>
    <item id="mo1" href="smil/ch1.smil" media-type="application/smil+xml"/>
    <item id="mo2" href="smil/ch2.smil" media-type="application/smil+xml"/>
    <item id="a1" href="audio/ch1.mp3" media-type="audio/mpeg"/>
    <item id="a2" href="audio/ch2.mp3" media-type="audio/mpeg"/>
    <item id="css" href="style.css" media-type="text/css"/>
    <item id="js" href="evil.js" media-type="application/javascript"/>
    <item id="lie" href="text/lie.xhtml" media-type="text/javascript"/>
    <item id="img" href="images/cover.svg" media-type="image/svg+xml"/>
  </manifest>
  <spine><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""

CHAPTER = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><body>
<p id="s1">First sentence.</p><p id="s2">Second sentence.</p>
<script>alert(1)</script></body></html>"""


def smil_doc(chapter: str, clips: list[tuple[str, str, str]]) -> bytes:
    pars = "".join(
        f'<par><text src="../text/{chapter}#{frag}"/>'
        f'<audio src="../audio/{chapter[:3]}.mp3" clipBegin="{begin}" clipEnd="{end}"/></par>'
        for frag, begin, end in clips
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<smil xmlns="http://www.w3.org/ns/SMIL" version="3.0"><body><seq>'
        f"{pars}</seq></body></smil>"
    ).encode()


def overlay_epub(with_overlays: bool = True) -> bytes:
    mo1 = 'media-overlay="mo1"' if with_overlays else ""
    mo2 = 'media-overlay="mo2"' if with_overlays else ""
    return b.zip_bytes(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", OPF.format(mo1=mo1, mo2=mo2).encode()),
            ("OEBPS/nav.xhtml", b.NAV),
            ("OEBPS/text/ch1.xhtml", CHAPTER),
            ("OEBPS/text/ch2.xhtml", CHAPTER),
            ("OEBPS/text/lie.xhtml", CHAPTER),
            (
                "OEBPS/smil/ch1.smil",
                smil_doc("ch1.xhtml", [("s1", "0s", "1.5s"), ("s2", "1.5s", "3s")]),
            ),
            ("OEBPS/smil/ch2.smil", smil_doc("ch2.xhtml", [("s1", "0:00:00", "0:00:02.250")])),
            ("OEBPS/audio/ch1.mp3", b"ID3" + bytes(range(256)) * 40),
            ("OEBPS/audio/ch2.mp3", b"ID3" + b"\x00" * 100),
            ("OEBPS/style.css", b"p { color: red }"),
            ("OEBPS/evil.js", b"alert(1)"),
            ("OEBPS/images/cover.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
        ],
        stored_first=True,
    )


def _jobs(world: World, kind: str, who: str = "ann") -> list[dict[str, Any]]:
    return list(
        world.client.get("/api/v1/jobs", params={"kind": kind}, headers=world.h(who)).json()
    )


def wait_jobs(world: World, kind: str, count: int = 1) -> list[dict[str, Any]]:
    """Wait for `count` jobs of the kind to finish (not just for their effects)."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = _jobs(world, kind)
        if len(found) >= count and all(
            j["status"] in ("done", "failed", "cancelled") for j in found
        ):
            return found
        time.sleep(0.05)
    raise AssertionError(f"{kind} jobs didn't finish: {_jobs(world, kind)}")


def file_of(world: World, book: str, fmt: str) -> str:
    return next(f["id"] for f in world.book(book)["files"] if f["format"] == fmt)


# -- units: SMIL, paths and types --------------------------------------------------------------


def test_clock_values() -> None:
    assert smil.parse_clock("1.5s") == 1500
    assert smil.parse_clock("7500ms") == 7500
    assert smil.parse_clock("00:00:04.250") == 4250
    assert smil.parse_clock("02:03") == 123_000
    assert smil.parse_clock("1.5min") == 90_000
    assert smil.parse_clock("1h") == 3_600_000
    assert smil.parse_clock("4.25") == 4250
    for bad in ("-1s", "abc", "1:2:3:4", "nan", "inf", "1e400", "", None, "9" * 40):
        assert smil.parse_clock(bad) is None
    assert smil.parse_clock("99999999h") is None  # beyond a week


def test_smil_parsing_resolves_paths_and_drops_escapes() -> None:
    doc = (
        b'<smil xmlns="http://www.w3.org/ns/SMIL"><body>'
        b'<par><text src="../t/c.xhtml#a"/><audio src="../a/c.mp3" clipBegin="1s"/></par>'
        b'<par><text src="../t/c.xhtml#b"/><audio src="../a/c.mp3" clipEnd="3s"/></par>'
        b'<par><text src="../../../etc/passwd#x"/><audio src="../a/c.mp3"/></par>'
        b'<par><text src="http://evil.example/x#y"/><audio src="../a/c.mp3"/></par>'
        b'<par><text src="../t/c.xhtml#c"/><audio src="/abs.mp3"/></par>'
        b"</body></smil>"
    )
    clips = smil.parse_smil(doc, "OEBPS/s/c.smil", 100)
    assert [(c.text, c.fragment, c.audio, c.begin_ms, c.end_ms) for c in clips] == [
        ("OEBPS/t/c.xhtml", "a", "OEBPS/a/c.mp3", 1000, 1000),
        ("OEBPS/t/c.xhtml", "b", "OEBPS/a/c.mp3", 1000, 3000),  # begins where the last ended
    ]


@pytest.mark.parametrize(
    "doc",
    [
        # Billion laughs
        b'<?xml version="1.0"?><!DOCTYPE smil [<!ENTITY a "aaaaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]><smil>&b;</smil>',
        # External entity (XXE)
        b'<?xml version="1.0"?><!DOCTYPE smil [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        b"<smil>&x;</smil>",
        # Not XML, and not SMIL
        b"<smil><par>",
        b"<html/>",
    ],
)
def test_malicious_smil_is_refused(doc: bytes) -> None:
    with pytest.raises(ExtractionError):
        smil.parse_smil(doc, "a.smil", 100)


def test_smil_clip_cap() -> None:
    par = b'<par><text src="c.xhtml#a"/><audio src="c.mp3"/></par>'
    with pytest.raises(ExtractionError):
        smil.parse_smil(b"<smil>" + par * 11 + b"</smil>", "a.smil", 10)


@pytest.mark.parametrize(
    "path", ["../x", "/etc/passwd", "a/../../b", "a\\b", "a/../..", "", "C:/x", "a\x00b"]
)
def test_entry_paths_that_leave_are_refused(path: str) -> None:
    with pytest.raises(entries.BadPath):
        entries.clean_path(path)


def test_entry_types_come_from_an_allow_list() -> None:
    assert entries.serve_type("application/xhtml+xml", "a.xhtml") == "application/xhtml+xml"
    assert entries.serve_type("text/html", "a.html") == "application/xhtml+xml"
    assert entries.serve_type("application/javascript", "a.js") == "application/octet-stream"
    assert entries.serve_type("text/javascript", "a.xhtml") == "application/octet-stream"
    assert entries.serve_type(None, "a.js") == "application/octet-stream"
    assert entries.serve_type(None, "a.exe") == "application/octet-stream"
    assert entries.serve_type(None, "x/page.JPG") == "image/jpeg"
    assert entries.serve_type("application/vnd.ms-opentype", "f.otf") == "font/otf"


def _alignment_inputs(alignment: dict[str, Any], audio: list[str]) -> Inputs:
    import io
    import uuid

    from echobook_server.metadata.safety import Budget, Deadline, Limits, SafeZip

    limits = Limits()
    archive = SafeZip(
        io.BytesIO(overlay_epub(with_overlays=False)), limits, Budget(limits), Deadline(10)
    )
    epub = FileInfo(uuid.uuid4(), "book.epub", "epub", 0)
    files = [epub] + [
        FileInfo(uuid.uuid4(), name, name.rsplit(".", 1)[1], n + 1) for n, name in enumerate(audio)
    ]
    return Inputs(files=files, epub=epub, archive=archive, alignment=json.dumps(alignment).encode())


ALIGNMENT = {
    "version": 1,
    "m4b": "book.m4b",
    "chapters": [
        {
            "index": 0,
            "href": "text/ch1.xhtml",
            "text_length": 40,
            "mp3": "chapter-001.mp3",
            "m4b_start_ms": 0,
            "segments": [
                {"kind": "title", "char_start": 0, "char_end": 3, "start_ms": 0, "end_ms": 500},
                {"kind": "text", "char_start": 0, "char_end": 15, "start_ms": 500, "end_ms": 900},
            ],
        },
        {
            "index": 1,
            "href": None,
            "text_length": 20,
            "mp3": "chapter-002.mp3",
            "m4b_start_ms": 1000,
            "segments": [
                {"kind": "text", "char_start": 0, "char_end": 20, "start_ms": 0, "end_ms": 700}
            ],
        },
    ],
}


def test_alignment_with_one_m4b() -> None:
    inputs = _alignment_inputs(ALIGNMENT, ["book.m4b"])
    doc = build(inputs)
    assert doc is not None and doc["source"] == "generated"
    m4b = str(inputs.files[1].id)
    assert [
        (a["audio"]["file_id"], a["audio"]["ms"], a["audio"]["end_ms"]) for a in doc["anchors"]
    ] == [
        (m4b, 500, 900),
        (m4b, 1000, 1700),
    ]
    first, second = doc["anchors"]
    assert first["text"]["href"] == "OEBPS/text/ch1.xhtml" and first["text"]["spine"] == 0
    assert (first["text"]["char"], first["text"]["char_end"]) == (0, 15)
    assert second["text"]["spine"] == 1  # no href: the chapter's index in the linear spine
    assert doc["chapters"][0] == {"spine": 0, "href": "OEBPS/text/ch1.xhtml", "text_length": 40}


def test_alignment_with_chapter_mp3s_matches_by_name() -> None:
    inputs = _alignment_inputs(ALIGNMENT, ["chapter-002.mp3", "chapter-001.mp3"])
    doc = build(inputs)
    assert doc is not None
    by_name = {f.name: str(f.id) for f in inputs.files}
    assert [a["audio"]["file_id"] for a in doc["anchors"]] == [
        by_name["chapter-002.mp3"],  # first in the book's track order
        by_name["chapter-001.mp3"],
    ]
    assert [a["audio"]["ms"] for a in doc["anchors"]] == [0, 500]


def test_junk_alignment_gives_no_map() -> None:
    for junk in ({"version": 9, "chapters": []}, {"chapters": "x"}, [1, 2]):
        assert build(_alignment_inputs(junk, ["book.m4b"])) is None  # type: ignore[arg-type]


# -- progress ----------------------------------------------------------------------------------


def put(world: World, book: str, who: str = "ann", **body: Any) -> Any:
    return world.client.put(f"/api/v1/books/{book}/progress", headers=world.h(who), json=body)


EPUB_LOC = {"type": "epub", "href": "OEBPS/text/ch1.xhtml", "progression": 0.5, "char": 12}


def test_progress_round_trip_and_conflicts(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    epub = file_of(world, book, "epub")
    url = f"/api/v1/books/{book}/progress"
    assert world.client.get(url, headers=world.h("ann")).status_code == 404

    first = put(world, book, file_id=epub, locator=EPUB_LOC, percent=0.1, base_updated_at=None)
    assert first.status_code == 200, first.text
    saved = first.json()
    assert saved["locator"] == EPUB_LOC and saved["percent"] == 0.1
    assert saved["file_id"] == epub and saved["book_id"] == book
    assert world.client.get(url, headers=world.h("ann")).json() == saved

    # A second device that has never synced: 409 with what's saved.
    again = put(world, book, locator=EPUB_LOC, percent=0.2)
    assert again.status_code == 409
    assert again.json()["current"] == saved

    newer = put(world, book, locator=EPUB_LOC, percent=0.3, base_updated_at=saved["updated_at"])
    assert newer.status_code == 200 and newer.json()["updated_at"] > saved["updated_at"]

    # Writing from the old base loses: the newer update stays.
    stale = put(world, book, locator=EPUB_LOC, percent=0.9, base_updated_at=saved["updated_at"])
    assert stale.status_code == 409 and stale.json()["current"]["percent"] == 0.3
    assert world.client.get(url, headers=world.h("ann")).json()["percent"] == 0.3

    base = newer.json()["updated_at"]
    for bad in (
        {"locator": {"type": "nope"}},
        {"locator": {"type": "epub", "href": "x" * 5000}},
        {"percent": 1.5},
        {"percent": -0.1},
    ):
        response = put(world, book, base_updated_at=base, **bad)
        assert response.status_code == 422, bad
    audio = put(
        world,
        book,
        base_updated_at=base,
        locator={"type": "audio", "file_id": epub, "ms": 1234, "extra": {"kept": True}},
        percent=0.31,
        audio_seconds=1.234,
    )
    assert audio.status_code == 200, audio.text
    assert audio.json()["locator"] == {
        "type": "audio",
        "file_id": epub,
        "ms": 1234,
        "extra": {"kept": True},
    }


def test_positions_keep_double_precision(world: World) -> None:
    """Positions round-trip exactly on every database. MariaDB's FLOAT is single precision and
    turned 9000.125 seconds into 9000.12 (#93)."""
    book = world.add_book([("a.epub", overlay_epub())])
    exact = {
        "percent": 0.123456789,
        "audio_seconds": 9000.125,
        "audio_total_seconds": 123456.789,
        "read_fraction": 0.987654321,
        "listen_fraction": 0.0729166,
    }
    saved = put(world, book, locator=EPUB_LOC, base_updated_at=None, **exact)
    assert saved.status_code == 200, saved.text
    got = world.client.get(f"/api/v1/books/{book}/progress", headers=world.h("ann")).json()
    assert {name: got[name] for name in exact} == exact


def test_progress_device_name_comes_from_the_sign_in(world: World) -> None:
    from .helpers import login
    from .test_ingest import PASSWORD

    book = world.add_book([("a.epub", overlay_epub())])
    phone = login(world.client, "ann", PASSWORD, device="Ann's phone")
    response = world.client.put(
        f"/api/v1/books/{book}/progress",
        headers={"Authorization": f"Bearer {phone['access_token']}"},
        json={"locator": EPUB_LOC, "percent": 0.5, "device_name": "ignored"},
    )
    assert response.json()["device_name"] == "Ann's phone"
    refreshed = world.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]}
    )
    assert refreshed.status_code == 200, refreshed.text
    later = world.client.put(
        f"/api/v1/books/{book}/progress",
        headers={"Authorization": f"Bearer {refreshed.json()['access_token']}"},
        json={"percent": 0.6, "base_updated_at": response.json()["updated_at"]},
    )
    assert later.json()["device_name"] == "Ann's phone"


def test_progress_is_personal_and_follows_access(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    url = f"/api/v1/books/{book}/progress"
    assert put(world, book, "bob", percent=0.5).status_code == 404  # can't see the book
    world.share("bob", "read")
    assert put(world, book, "bob", percent=0.5).status_code == 200
    assert put(world, book, "ann", percent=0.2).status_code == 200  # ann's own row
    assert world.client.get(url, headers=world.h("bob")).json()["percent"] == 0.5
    assert world.client.get(url, headers=world.h("ann")).json()["percent"] == 0.2
    assert world.client.get(url, headers=world.h("cat")).status_code == 404

    since = world.client.get("/api/v1/me/progress", headers=world.h("bob"))
    assert [p["book_id"] for p in since.json()] == [book]
    cursor = since.headers["EchoBook-Cursor"]
    cont = world.client.get("/api/v1/me/continue", headers=world.h("bob")).json()
    assert [c["book"]["id"] for c in cont] == [book]
    assert cont[0]["book"]["formats"] == ["epub"] and cont[0]["progress"]["percent"] == 0.5

    # Revoked: the progress stays, but is neither served nor listed.
    (share,) = world.client.get(f"/api/v1/repos/{world.repo}/shares", headers=world.h("ann")).json()
    assert (
        world.client.delete(
            f"/api/v1/repos/{world.repo}/shares/{share['id']}", headers=world.h("ann")
        ).status_code
        == 204
    )
    assert world.client.get(url, headers=world.h("bob")).status_code == 404
    assert put(world, book, "bob", percent=0.9).status_code == 404
    assert world.client.get("/api/v1/me/progress", headers=world.h("bob")).json() == []
    assert world.client.get("/api/v1/me/continue", headers=world.h("bob")).json() == []
    assert (
        world.client.get(
            "/api/v1/me/progress", params={"since": cursor}, headers=world.h("bob")
        ).json()
        == []
    )


def test_progress_since_pages_and_continue_skips_finished(world: World) -> None:
    books = [world.add_book([(f"{n}.epub", b.epub2())], title=f"Book {n}") for n in range(3)]
    for n, book in enumerate(books):
        assert put(world, book, percent=n / 10, finished=(n == 1)).status_code == 200
    everything = world.client.get("/api/v1/me/progress", headers=world.h("ann"))
    assert [p["book_id"] for p in everything.json()] == books  # oldest change first
    first = world.client.get("/api/v1/me/progress", params={"limit": 2}, headers=world.h("ann"))
    assert [p["book_id"] for p in first.json()] == books[:2]
    rest = world.client.get(
        "/api/v1/me/progress",
        params={"limit": 2, "since": first.headers["EchoBook-Cursor"]},
        headers=world.h("ann"),
    )
    assert [p["book_id"] for p in rest.json()] == books[2:]
    cont = world.client.get("/api/v1/me/continue", headers=world.h("ann")).json()
    assert [c["book"]["id"] for c in cont] == [books[2], books[0]]  # newest first, no finished
    bad = world.client.get(
        "/api/v1/me/progress", params={"since": "yesterday"}, headers=world.h("ann")
    )
    assert bad.status_code == 422
    iso = world.client.get(
        "/api/v1/me/progress", params={"since": "2000-01-01T00:00:00Z"}, headers=world.h("ann")
    )
    assert len(iso.json()) == 3


# -- bookmarks ---------------------------------------------------------------------------------


def test_bookmarks_crud_sync_and_tombstones(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    url = f"/api/v1/books/{book}/bookmarks"
    made = world.client.post(
        url,
        headers=world.h("ann"),
        json={
            "kind": "highlight",
            "locator": EPUB_LOC,
            "end_locator": {**EPUB_LOC, "char": 40},
            "text": "First sentence.",
            "note": "Nice",
            "color": "Yellow",
        },
    )
    assert made.status_code == 201, made.text
    mark = made.json()
    assert mark["kind"] == "highlight" and mark["color"] == "yellow" and not mark["deleted"]

    offline = "01900000-0000-7000-8000-000000000001"
    plain = {"id": offline, "locator": {"type": "epub", "href": "OEBPS/text/ch2.xhtml"}}
    assert world.client.post(url, headers=world.h("ann"), json=plain).status_code == 201
    assert world.client.post(url, headers=world.h("ann"), json=plain).status_code == 200  # again
    assert (
        world.client.post(url, headers=world.h("ann"), json={"color": "#12345"}).status_code == 422
    )

    listed = world.client.get(url, headers=world.h("ann"))
    assert [m["id"] for m in listed.json()] == [mark["id"], offline]
    cursor = listed.headers["EchoBook-Cursor"]

    patched = world.client.patch(
        f"{url}/{mark['id']}",
        headers=world.h("ann"),
        json={"note": "Nicer", "base_updated_at": mark["updated_at"]},
    )
    assert patched.status_code == 200 and patched.json()["note"] == "Nicer"
    stale = world.client.patch(
        f"{url}/{mark['id']}",
        headers=world.h("ann"),
        json={"note": "Lost", "base_updated_at": mark["updated_at"]},
    )
    assert stale.status_code == 409 and stale.json()["current"]["note"] == "Nicer"

    assert world.client.delete(f"{url}/{offline}", headers=world.h("ann")).status_code == 204
    assert world.client.delete(f"{url}/{offline}", headers=world.h("ann")).status_code == 204
    assert [m["id"] for m in world.client.get(url, headers=world.h("ann")).json()] == [mark["id"]]
    assert (
        world.client.patch(f"{url}/{offline}", headers=world.h("ann"), json={}).status_code == 404
    )

    changes = world.client.get(
        url, params={"since": "2000-01-01T00:00:00Z"}, headers=world.h("ann")
    )
    tombstone = next(m for m in changes.json() if m["id"] == offline)
    assert tombstone["deleted"] and tombstone["locator"] is None
    # `since` with the earlier cursor picks up the change and the delete.
    later = world.client.get(url, params={"since": cursor}, headers=world.h("ann")).json()
    assert {m["id"] for m in later} == {mark["id"], offline}
    everywhere = world.client.get(
        "/api/v1/me/bookmarks", params={"since": cursor}, headers=world.h("ann")
    ).json()
    assert {m["id"] for m in everywhere} == {mark["id"], offline}


def test_bookmarks_are_personal(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    url = f"/api/v1/books/{book}/bookmarks"
    mark = world.client.post(url, headers=world.h("ann"), json={"locator": EPUB_LOC}).json()
    assert world.client.get(url, headers=world.h("bob")).status_code == 404
    assert world.client.post(url, headers=world.h("bob"), json={}).status_code == 404
    world.share("bob", "write")
    assert world.client.get(url, headers=world.h("bob")).json() == []
    for method in ("patch", "delete"):
        kwargs: dict[str, Any] = {"json": {"note": "x"}} if method == "patch" else {}
        response = getattr(world.client, method)(
            f"{url}/{mark['id']}", headers=world.h("bob"), **kwargs
        )
        assert response.status_code == 404
    # bob can't take ann's id for his own bookmark either.
    taken = world.client.post(url, headers=world.h("bob"), json={"id": mark["id"]})
    assert taken.status_code == 422
    assert world.client.get("/api/v1/me/bookmarks", headers=world.h("bob")).json() == []


# -- the sync map ------------------------------------------------------------------------------


def test_media_overlays_build_a_sync_map(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    (job,) = wait_jobs(world, "sync_map")
    assert job["status"] == "done"
    epub = file_of(world, book, "epub")
    response = world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("ann"))
    assert response.status_code == 200, response.text
    doc = response.json()
    assert doc["source"] == "media_overlay" and doc["text_file_id"] == epub
    assert doc["tracks"] == [
        {"file_id": epub, "entry": "OEBPS/audio/ch1.mp3"},
        {"file_id": epub, "entry": "OEBPS/audio/ch2.mp3"},
    ]
    assert [
        (
            a["audio"]["entry"],
            a["audio"]["ms"],
            a["audio"]["end_ms"],
            a["text"]["href"],
            a["text"]["fragment"],
            a["text"]["spine"],
        )
        for a in doc["anchors"]
    ] == [
        ("OEBPS/audio/ch1.mp3", 0, 1500, "OEBPS/text/ch1.xhtml", "s1", 0),
        ("OEBPS/audio/ch1.mp3", 1500, 3000, "OEBPS/text/ch1.xhtml", "s2", 0),
        ("OEBPS/audio/ch2.mp3", 0, 2250, "OEBPS/text/ch2.xhtml", "s1", 1),
    ]
    assert "char" not in doc["anchors"][0]["text"]  # nulls are left out
    etag = response.headers["etag"]
    cached = world.client.get(
        f"/api/v1/books/{book}/sync", headers={**world.h("ann"), "If-None-Match": etag}
    )
    assert cached.status_code == 304
    folder = world.book(book)["folder"]
    on_disk = json.loads((world.repo_path / folder / "sync.json").read_text())
    assert on_disk["anchors"] == doc["anchors"]
    assert world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("bob")).status_code == 404

    # Rebuilding needs write permission; deleting the book takes the sidecar along.
    world.share("bob", "read")
    rebuild = f"/api/v1/books/{book}/sync"
    assert world.client.post(rebuild, headers=world.h("bob")).status_code == 403
    assert world.client.post(rebuild, headers=world.h("ann")).status_code == 202
    wait_jobs(world, "sync_map", 2)
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("ann")).status_code == 204
    assert world.files_on_disk() == set()


def test_no_source_no_map(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub(with_overlays=False))])
    assert world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("ann")).status_code == 404
    assert (
        world.client.post(f"/api/v1/books/{book}/sync", headers=world.h("ann")).status_code == 409
    )
    assert _jobs(world, "sync_map") == []


def test_generated_alignment_builds_a_sync_map(world: World) -> None:
    book = world.add_book(
        [("Book/a.epub", overlay_epub(with_overlays=False)), ("Book/book.m4b", b.m4b())]
    )
    folder = world.book(book)["folder"]
    (world.repo_path / folder / "alignment.json").write_text(json.dumps(ALIGNMENT))
    assert (
        world.client.post(f"/api/v1/books/{book}/sync", headers=world.h("ann")).status_code == 202
    )
    (job,) = wait_jobs(world, "sync_map")
    assert job["status"] == "done"
    doc = world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("ann")).json()
    m4b = file_of(world, book, "m4b")
    assert doc["source"] == "generated" and doc["tracks"] == [{"file_id": m4b}]
    assert [
        (a["audio"]["ms"], a["text"]["char"], a["text"]["char_end"]) for a in doc["anchors"]
    ] == [
        (500, 0, 15),
        (1000, 0, 20),
    ]
    # Moving the book carries alignment.json and sync.json along.
    moved = world.client.patch(
        f"/api/v1/books/{book}", headers=world.h("ann"), json={"title": "Renamed"}
    )
    assert moved.status_code == 200, moved.text
    world.wait_job(moved.json()["move_job_id"])
    new_folder = world.book(book)["folder"]
    assert new_folder != folder
    assert {p.rsplit("/", 1)[1] for p in world.files_on_disk()} >= {
        "alignment.json",
        "sync.json",
        "metadata.opf",
    }
    assert all(p.startswith(new_folder + "/") for p in world.files_on_disk())


# -- entries -----------------------------------------------------------------------------------


def test_entries_are_served_safely(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    epub = file_of(world, book, "epub")
    base = f"/api/v1/books/{book}/files/{epub}/entries/"

    def get(path: str, who: str = "ann", **headers: str) -> Any:
        return world.client.get(base + path, headers={**world.h(who), **headers})

    chapter = get("OEBPS/text/ch1.xhtml")
    assert chapter.status_code == 200 and chapter.content == CHAPTER
    assert chapter.headers["content-type"] == "application/xhtml+xml"
    assert chapter.headers["x-content-type-options"] == "nosniff"
    csp = chapter.headers["content-security-policy"]
    assert "sandbox" in csp and "script-src" not in csp and "default-src 'none'" in csp
    assert chapter.headers["content-disposition"].startswith("inline")

    assert get("OEBPS/style.css").headers["content-type"] == "text/css"
    assert get("oebps/TEXT/ch1.xhtml").status_code == 200  # wrong case still found
    assert get("META-INF/container.xml").headers["content-type"] == "application/xml"
    assert get("OEBPS/images/cover.svg").headers["content-security-policy"].endswith("sandbox")
    for script in ("OEBPS/evil.js", "OEBPS/text/lie.xhtml"):
        served = get(script)
        assert served.status_code == 200
        assert served.headers["content-type"] == "application/octet-stream"
        assert served.headers["content-disposition"].startswith("attachment")

    audio = get("OEBPS/audio/ch1.mp3", Range="bytes=3-12")
    assert audio.status_code == 206 and audio.content == bytes(range(10))
    assert audio.headers["content-type"] == "audio/mpeg"
    assert audio.headers["content-range"].startswith("bytes 3-12/")
    assert get("OEBPS/audio/ch1.mp3", **{"If-None-Match": audio.headers["etag"]}).status_code == 304

    for attack in (
        "%2e%2e/%2e%2e/etc/passwd",
        "..%2f..%2fetc%2fpasswd",
        "OEBPS/../../x",
        "%2fetc%2fpasswd",
        "OEBPS%5c..%5c..%5cx",
    ):
        assert get(attack).status_code in (400, 404), attack
    assert get("OEBPS/nothing.xhtml").status_code == 404
    assert get("OEBPS/text/ch1.xhtml", who="bob").status_code == 404

    m4b = world.add_book([("b.m4b", b.m4b())])
    audio_file = file_of(world, m4b, "m4b")
    wrong = world.client.get(
        f"/api/v1/books/{m4b}/files/{audio_file}/entries/x", headers=world.h("ann")
    )
    assert wrong.status_code == 415


def test_zip_bombs_and_damaged_entries_are_refused(world: World) -> None:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip")
        archive.writestr("META-INF/container.xml", CONTAINER)
        archive.writestr("OEBPS/content.opf", OPF.format(mo1="", mo2="").encode())
        archive.writestr("OEBPS/text/ch1.xhtml", CHAPTER)
        archive.writestr("OEBPS/bomb.css", b"\x00" * (4 * 1024 * 1024))
    book = world.add_book([("a.epub", buffer.getvalue())])
    epub = file_of(world, book, "epub")
    bomb = world.client.get(
        f"/api/v1/books/{book}/files/{epub}/entries/OEBPS/bomb.css", headers=world.h("ann")
    )
    assert bomb.status_code == 422


def test_comic_pages(world: World) -> None:
    book = world.add_book([("c.cbz", b.cbz())])
    cbz = file_of(world, book, "cbz")
    pages = world.client.get(f"/api/v1/books/{book}/files/{cbz}/pages", headers=world.h("ann"))
    assert pages.status_code == 200, pages.text
    assert [(p["index"], p["path"], p["media_type"]) for p in pages.json()] == [
        (1, "page1.jpg", "image/jpeg"),
        (2, "page2.jpg", "image/jpeg"),
        (3, "page10.jpg", "image/jpeg"),
    ]
    image = world.client.get(
        f"/api/v1/books/{book}/files/{cbz}/entries/page10.jpg", headers=world.h("ann")
    )
    assert image.status_code == 200 and image.content == b.JPEG + b"10"
    assert image.headers["content-type"] == "image/jpeg"
    assert (
        world.client.get(
            f"/api/v1/books/{book}/files/{cbz}/pages", headers=world.h("cat")
        ).status_code
        == 404
    )


# -- review fixes: clocks, cursors, compression, sizes -----------------------------------------


def _restamp(world: World, book: str, seconds_ago: float) -> None:
    """Set ann's progress on the book to have been stamped `seconds_ago` (as a write that
    commits late would look)."""
    import uuid
    from datetime import timedelta

    from sqlalchemy import update

    from echobook_server.models import ReadingProgress
    from echobook_server.services.reading import server_now

    async def run() -> None:
        async with world.client.app.state.sessionmaker() as session:  # type: ignore[attr-defined]
            now = await server_now(session)
            await session.execute(
                update(ReadingProgress)
                .where(ReadingProgress.book_id == uuid.UUID(book))
                .values(updated_at=now - timedelta(seconds=seconds_ago))
            )
            await session.commit()

    world.client.portal.call(run)  # type: ignore[union-attr]


def test_a_base_from_the_future_is_refused(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    saved = put(world, book, percent=0.1).json()
    for future in ("2999-01-01T00:00:00Z", "9999-12-31T23:59:59.999999Z"):
        response = put(world, book, percent=0.5, base_updated_at=future)
        assert response.status_code == 422, response.text
    # Nothing changed, and the real base still works.
    assert put(world, book, percent=0.2, base_updated_at=saved["updated_at"]).status_code == 200
    url = f"/api/v1/books/{book}/bookmarks"
    mark = world.client.post(url, headers=world.h("ann"), json={"note": "a"}).json()
    for future in ("2999-01-01T00:00:00Z", "9999-12-31T23:59:59.999999Z"):
        response = world.client.patch(
            f"{url}/{mark['id']}",
            headers=world.h("ann"),
            json={"note": "b", "base_updated_at": future},
        )
        assert response.status_code == 422, response.text
    far = world.client.get(
        "/api/v1/me/progress",
        params={"since": "9999-12-31T23:59:59.999999Z"},
        headers=world.h("ann"),
    )
    assert far.status_code == 200 and far.json() == []


def test_full_pages_never_skip_a_late_commit(world: World) -> None:
    books = [world.add_book([(f"{n}.epub", b.epub2())], title=f"Book {n}") for n in range(4)]
    for book in books:
        assert put(world, book, percent=0.1).status_code == 200
    _restamp(world, books[0], 120)
    _restamp(world, books[1], 110)
    _restamp(world, books[3], 1000)  # "not there yet": moved into place below
    # books[2] was stamped just now, books[3] long ago.

    def page(since: str | None, limit: int) -> tuple[list[str], str]:
        params: dict[str, Any] = {"limit": limit}
        if since:
            params["since"] = since
        response = world.client.get("/api/v1/me/progress", params=params, headers=world.h("ann"))
        assert response.status_code == 200, response.text
        return [p["book_id"] for p in response.json()], response.headers["EchoBook-Cursor"]

    first, cursor = page(None, 10)
    assert first == [books[3], books[0], books[1], books[2]]
    # A full page is cut back to rows older than the settle line.
    first, cursor = page(None, 3)
    assert first == [books[3], books[0], books[1]]
    # A write stamped after books[1] but committed only now is still delivered.
    _restamp(world, books[3], 100)
    rest, cursor = page(cursor, 3)
    assert rest == [books[3], books[2]]
    # The partial page ends at the settle line, so the newest row comes again (harmless).
    again, _ = page(cursor, 3)
    assert books[2] in again and books[0] not in again


def test_the_page_cursor_always_moves_on() -> None:
    from dataclasses import dataclass
    from datetime import UTC, datetime, timedelta

    from echobook_server.services.reading import Cursor, _page

    @dataclass
    class Row:
        updated_at: datetime
        id: Any

    import uuid

    now = datetime(2027, 1, 1, tzinfo=UTC)
    fresh = [Row(now - timedelta(seconds=1), uuid.uuid4()) for _ in range(3)]
    rows, cursor = _page(fresh, None, 3, now)
    assert len(rows) == 3 and cursor == Cursor(fresh[-1].updated_at, fresh[-1].id)
    rows, cursor = _page(fresh[:1], None, 3, now)
    assert cursor.at == now - timedelta(seconds=10)


def _method(data: bytes, name: bytes, method: int) -> bytes:
    """Rewrite the compression method of one entry, in its local and central headers."""
    import struct

    out = bytearray(data)
    start = 0
    while (at := out.find(name, start)) != -1:
        start = at + 1
        if out[at - 30 : at - 26] == b"PK\x03\x04":
            out[at - 22 : at - 20] = struct.pack("<H", method)
        elif out[at - 46 : at - 42] == b"PK\x01\x02":
            out[at - 36 : at - 34] = struct.pack("<H", method)
    return bytes(out)


def test_unsupported_compression_and_bombs_get_422(world: World) -> None:
    epub = overlay_epub()
    epub = _method(epub, b"OEBPS/style.css", 99)
    book = world.add_book([("a.epub", epub)])
    file_id = file_of(world, book, "epub")
    base = f"/api/v1/books/{book}/files/{file_id}/entries/"
    assert world.client.get(base + "OEBPS/style.css", headers=world.h("ann")).status_code == 422
    assert (
        world.client.get(base + "OEBPS/text/ch1.xhtml", headers=world.h("ann")).status_code == 200
    )


def test_entry_limits_apply_to_every_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("small-bomb.css", b" " * (200 * 1024))  # 200 KiB of spaces
        archive.writestr("big.txt", bytes(range(256)) * 4096)  # 1 MiB, barely compressible
        archive.writestr(zipfile.ZipInfo("stored.mp3"), bytes(range(256)) * 4096)
    with zipfile.ZipFile(io.BytesIO(buffer.getvalue())) as archive:
        with pytest.raises(entries.Unreadable):
            entries._find(archive, "small-bomb.css")
        monkeypatch.setattr(entries, "MAX_COMPRESSED_BYTES", 512 * 1024)
        with pytest.raises(entries.Unreadable):
            entries._find(archive, "big.txt")
        assert entries._find(archive, "stored.mp3").file_size == 1024 * 1024


def test_a_damaged_entry_ends_the_stream_quietly(tmp_path: Any, caplog: Any) -> None:
    import asyncio
    import io
    import zipfile

    import opendal

    payload = bytes(range(256)) * 64
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("a.bin"), payload)  # stored
    data = bytearray(buffer.getvalue())
    at = data.find(payload)
    data[at + 100] ^= 0xFF  # the CRC no longer matches
    (tmp_path / "book.cbz").write_bytes(bytes(data))
    op = opendal.AsyncOperator("fs", root=str(tmp_path))

    async def run() -> bytes:
        entry = await entries.locate(op, "book.cbz", "a.bin", False)
        return b"".join(
            [chunk async for chunk in entries.stream(op, "book.cbz", entry, 0, entry.size)]
        )

    got = asyncio.run(run())
    assert len(got) <= len(payload)
    assert "stopped serving entry" in caplog.text


def test_a_map_too_large_to_store_fails_the_job_clearly(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from echobook_server.readalong import jobs as readalong_jobs

    monkeypatch.setattr(readalong_jobs, "MAX_STORED_BYTES", 200)
    book = world.add_book([("a.epub", overlay_epub())])
    (job,) = wait_jobs(world, "sync_map")
    assert job["status"] == "failed"
    assert "too large to store" in job["message"]
    assert world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("ann")).status_code == 404


# -- the Continue shelf: hiding, and a bar each for reading and listening ----------------------


def hide(world: World, book: str, who: str = "ann") -> Any:
    return world.client.delete(f"/api/v1/me/continue/{book}", headers=world.h(who))


def shelf(world: World, who: str = "ann") -> list[str]:
    items = world.client.get("/api/v1/me/continue", headers=world.h(who)).json()
    return [i["book"]["id"] for i in items]


def test_hiding_from_continue_until_the_next_save(world: World) -> None:
    book = world.add_book([("a.epub", overlay_epub())])
    other = world.add_book([("b.epub", b.epub2())], title="Other")
    assert hide(world, book).status_code == 404  # nothing to hide yet
    saved = put(world, book, locator=EPUB_LOC, percent=0.4).json()
    put(world, other, locator=EPUB_LOC, percent=0.1)
    assert shelf(world) == [other, book]

    since = world.client.get("/api/v1/me/progress", headers=world.h("ann"))
    cursor = since.headers["EchoBook-Cursor"]
    assert hide(world, book).status_code == 204
    assert hide(world, book).status_code == 204  # again: no change
    assert shelf(world) == [other]
    row = world.client.get(f"/api/v1/books/{book}/progress", headers=world.h("ann")).json()
    assert row["hidden_at"] == row["updated_at"] and row["updated_at"] > saved["updated_at"]
    assert row["percent"] == 0.4  # the place itself is kept
    # Other devices learn of it.
    changes = world.client.get(
        "/api/v1/me/progress", params={"since": cursor}, headers=world.h("ann")
    ).json()
    assert any(c["book_id"] == book and c["hidden_at"] for c in changes)

    # A device still on the old base is told about the hide, then its save brings it back.
    stale = put(world, book, locator=EPUB_LOC, percent=0.5, base_updated_at=saved["updated_at"])
    assert stale.status_code == 409 and stale.json()["current"]["hidden_at"]
    back = put(
        world,
        book,
        locator={"type": "audio", "ms": 5},
        percent=0.5,
        base_updated_at=row["updated_at"],
    )
    assert back.status_code == 200 and back.json()["hidden_at"] is None
    assert shelf(world) == [book, other]

    # Personal, and only for books you can read.
    assert hide(world, book, "bob").status_code == 404
    world.share("bob", "read")
    assert hide(world, book, "bob").status_code == 404  # bob has no progress of his own
    assert shelf(world) == [book, other]


def test_continue_has_a_bar_for_reading_and_one_for_listening(world: World) -> None:
    book = world.add_book([("Book/a.epub", overlay_epub()), ("Book/book.m4b", b.m4b())])
    length = (
        sum(f["duration_ms"] or 0 for f in world.book(book)["files"] if f["format"] == "m4b") / 1000
    )
    assert length > 0
    first = put(world, book, locator=EPUB_LOC, percent=0.25).json()
    assert (first["read_fraction"], first["listen_fraction"]) == (0.25, None)
    # Listening moves the listening bar and leaves the reading one where it was.
    second = put(
        world,
        book,
        locator={"type": "audio", "ms": 1000},
        percent=0.9,
        audio_total_seconds=length / 2,
        base_updated_at=first["updated_at"],
    ).json()
    assert second["read_fraction"] == 0.25
    assert abs(second["listen_fraction"] - 0.5) < 1e-6
    # Reading again keeps the listening bar.
    third = put(
        world, book, locator=EPUB_LOC, percent=0.3, base_updated_at=second["updated_at"]
    ).json()
    assert third["read_fraction"] == 0.3 and abs(third["listen_fraction"] - 0.5) < 1e-6
    # A client may say outright; out of range is refused.
    fourth = put(
        world,
        book,
        percent=0.3,
        read_fraction=0.31,
        listen_fraction=0.6,
        base_updated_at=third["updated_at"],
    ).json()
    assert (fourth["read_fraction"], fourth["listen_fraction"]) == (0.31, 0.6)
    bad = put(world, book, listen_fraction=1.5, base_updated_at=fourth["updated_at"])
    assert bad.status_code == 422
    (item,) = world.client.get("/api/v1/me/continue", headers=world.h("ann")).json()
    assert item["progress"]["read_fraction"] == 0.31
    assert item["progress"]["listen_fraction"] == 0.6
    assert item["book"]["formats"] == ["epub", "m4b"]
