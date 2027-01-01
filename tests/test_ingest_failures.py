"""Ingest when things go wrong: organise jobs that fail (for now or for good), rejected and
abandoned items, races with deletes, archives bigger than the quota, hostile metadata and
oversized covers. Nothing may be left behind: no stuck books, no orphan files, no quota drift."""

import hashlib
import io
import struct
import time
import uuid
import zipfile
import zlib
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as SafeET
import pytest

from echobook_server.ingest import jobs as ingest_jobs
from echobook_server.ingest.jobs import schedule_cleanup
from echobook_server.jobs import JobFailed
from echobook_server.library import covers
from echobook_server.library.metadata import BookMetadata, Contributor
from echobook_server.models import Book, Repo
from echobook_server.services import library

from . import metadata_builders as b
from . import test_ingest
from .test_ingest import World

fast = test_ingest.fast
world = test_ingest.world

OPF = "{http://www.idpf.org/2007/opf}"
DC = "{http://purl.org/dc/elements/1.1/}"


def _books(world: World) -> int:
    response = world.client.get(f"/api/v1/repos/{world.repo}/books", headers=world.h("ann"))
    return int(response.json()["total"])


def _cleanup(world: World) -> dict[str, Any]:
    job = world.client.portal.call(schedule_cleanup, world.client.app.state.sessionmaker)  # type: ignore[attr-defined]
    assert job is not None
    done = world.wait_job(str(job.id), who="admin")
    assert done["status"] == "done", done
    return dict(done["result"])


def _staged(world: World, item: str) -> Path:
    return world.settings.resolved_staging_dir() / uuid.UUID(item).hex


def _fail_sidecar(monkeypatch: pytest.MonkeyPatch, times: int = 10**6) -> None:
    real = library.write_sidecar
    calls = {"n": 0}

    async def flaky(*args: Any) -> None:
        calls["n"] += 1
        if calls["n"] <= times:
            raise RuntimeError("power cut")
        await real(*args)

    monkeypatch.setattr(library, "write_sidecar", flaky)


def _approved_and_failed(world: World, files: list[tuple[str, bytes]]) -> dict[str, Any]:
    item = world.upload(files)
    world.wait(item, "needs_review")
    assert world.approve(item).status_code == 200
    failed = world.wait(item, "failed")
    # The item turns "failed" just before the job gives back what it staged or half-added, so
    # wait for the job itself to finish before looking at storage or quota.
    world.wait_job(failed["job_id"])
    return world.item(item)


# -- 1. a half-made book is never stuck -------------------------------------------------------


def test_rejecting_a_failed_item_removes_its_half_made_book(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_sidecar(monkeypatch)
    failed = _approved_and_failed(world, [("a.mp3", b.mp3())])
    assert failed["error"] == "something went wrong while handling this book"
    assert world.used()[0] > 0 and world.files_on_disk()  # the copy happened
    assert _staged(world, failed["id"]).exists()  # kept for a retry
    rejected = world.client.post(f"/api/v1/ingest/{failed['id']}/reject", headers=world.h("ann"))
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    assert world.files_on_disk() == set()
    assert world.used() == (0, 0)
    assert (
        world.client.get(f"/api/v1/books/{failed['book_id']}", headers=world.h("ann")).status_code
        == 404
    )
    assert not _staged(world, failed["id"]).exists()
    # Its job can't be retried any more: job and item agree.
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    job = world.wait_job(failed["job_id"])
    assert job["status"] == "failed" and "rejected" in job["message"]
    assert world.item(failed["id"])["status"] == "rejected"


def test_a_half_made_book_can_be_deleted_once_its_organise_has_stopped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_sidecar(monkeypatch)
    failed = _approved_and_failed(world, [("a.mp3", b.mp3())])
    book = failed["book_id"]
    assert world.client.delete(f"/api/v1/books/{book}", headers=world.h("ann")).status_code == 204
    assert world.files_on_disk() == set() and world.used() == (0, 0)
    # A retry now finds the book gone and fails for good, taking nothing else with it.
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    assert world.wait_job(failed["job_id"])["status"] == "failed"
    after = world.item(failed["id"])
    assert after["status"] == "failed" and "deleted" in after["error"]
    assert not _staged(world, failed["id"]).exists()


def test_an_organise_that_fails_for_good_takes_back_what_it_added(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = library.copy_in
    calls = {"n": 0}

    async def second_fails(
        op: Any, source: Any, target: str, total: int = 0, task: Any = None
    ) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise JobFailed("the second track can't be copied")
        await real(op, source, target, total, task)

    monkeypatch.setattr(library, "copy_in", second_fails)
    failed = _approved_and_failed(world, [("x/01.mp3", b.mp3()), ("x/02.mp3", b.mp3(50))])
    assert failed["error"] == "the second track can't be copied"
    assert world.files_on_disk() == set() and world.used() == (0, 0)
    assert not _staged(world, failed["id"]).exists()
    assert _books(world) == 0
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    job = world.wait_job(failed["job_id"])
    assert job["status"] == "failed" and "can't be retried" in job["message"]


def test_a_rejected_attachment_leaves_the_book_as_it_was(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    before_disk, before_used = world.files_on_disk(), world.used()
    _fail_sidecar(monkeypatch, times=1)  # the organise fails; the rewrite on reject works
    item = world.upload([("a.m4b", b.m4b())])
    world.wait(item, "needs_review")
    world.approve(item, book_id=book)
    failed = world.wait(item, "failed")
    assert len(world.book(book)["files"]) == 2  # the audio got in before the failure
    world.client.post(f"/api/v1/ingest/{item}/reject", headers=world.h("ann"))
    assert [f["format"] for f in world.book(book)["files"]] == ["epub"]
    assert world.used() == before_used
    assert world.files_on_disk() == before_disk
    assert failed["book_id"] == book


def test_cleanup_removes_books_whose_uploader_is_gone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_sidecar(monkeypatch)
    world.share("cat", "write")
    item = world.upload([("a.mp3", b.mp3())], who="cat")
    world.wait(item, "needs_review", who="cat")
    world.approve(item, who="cat")
    failed = world.wait(item, "failed", who="cat")
    world.client.delete(f"/api/v1/users/{world.ids['cat']}", headers=world.h("admin"))
    monkeypatch.setattr(ingest_jobs, "ORPHAN_AGE_SECONDS", 0)
    result = _cleanup(world)
    assert result["orphan_books_removed"] == 1
    assert world.files_on_disk() == set() and world.used() == (0, 0)
    assert (
        world.client.get(f"/api/v1/books/{failed['book_id']}", headers=world.h("ann")).status_code
        == 404
    )


# -- 2. retryable failures keep their staging ---------------------------------------------------


def test_cleanup_keeps_what_a_retry_needs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _fail_sidecar(monkeypatch, times=1)
    failed = _approved_and_failed(world, [("a.mp3", b.mp3())])
    monkeypatch.setattr(ingest_jobs, "ORPHAN_AGE_SECONDS", 0)
    result = _cleanup(world)
    assert result["staging_removed"] == 0 and result["orphan_books_removed"] == 0
    assert _staged(world, failed["id"]).exists()
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    assert world.wait(failed["id"], "done")["book_id"] == failed["book_id"]


def test_failed_items_are_given_up_after_the_retention(
    world: World, fast: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fail_sidecar(monkeypatch)
    failed = _approved_and_failed(world, [("a.mp3", b.mp3())])
    fast.failed_retention_hours = 0.5 / 3600
    time.sleep(1)
    result = _cleanup(world)
    assert result["failed_given_up"] == 1
    assert world.item(failed["id"])["status"] == "rejected"
    assert not _staged(world, failed["id"]).exists()
    assert world.files_on_disk() == set() and world.used() == (0, 0)


# -- 3. an archive can't unpack past the quota --------------------------------------------------


def test_a_zip_unpacks_no_further_than_the_space_left(world: World) -> None:
    world.client.patch(
        f"/api/v1/storage/{world.location}/grants/{world.grant}",
        headers=world.h("admin"),
        json={"quota_bytes": 50_000},
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for n in range(5):
            archive.writestr(f"{n:02d}.mp3", b.mp3() + b"\0" * 2_000_000)
    item = world.upload([("a.zip", buffer.getvalue())])
    failed = world.wait(item, "failed")
    assert "space left" in failed["error"]
    # The item is marked failed before the job releases its staging: wait for the job to end.
    assert world.wait_job(failed["job_id"])["status"] == "failed"
    assert not _staged(world, item).exists()  # removed at once, not at the next cleanup
    # A failure for good counts nothing against the quota, and can't be retried.
    assert world.start([("b.epub", b"x" * 40_000)]).status_code == 201
    world.client.post(f"/api/v1/jobs/{failed['job_id']}/retry", headers=world.h("ann"))
    assert world.wait_job(failed["job_id"])["status"] == "failed"


def test_identify_failures_remove_staging_at_once(world: World) -> None:
    item = world.upload([("book.epub", b"not a book at all")])
    failed = world.wait(item, "failed")
    # The item turns "failed" just before the job removes its staging: wait for the job.
    world.wait_job(failed["job_id"])
    assert not _staged(world, item).exists()


# -- 4. control characters -----------------------------------------------------------------------


def test_control_characters_never_reach_the_sidecar(world: World) -> None:
    item = world.upload([("a.epub", b.epub3())])
    body = world.wait(item, "needs_review")
    proposal = {
        **body["proposed"],
        "title": "Bad\x00Ti\x1ftle\x0b",
        "contributors": [{"name": "Ann\x07 Author", "role": "author"}],
        "description": "line one\nline\x08 two\ttab",
        "subjects": ["sub\x0cject"],
        "identifiers": {"isbn\x01": "97803064\x1b06157"},
    }
    assert world.approve(item, proposed=proposal).status_code == 200
    book = world.book(world.wait(item, "done")["book_id"])
    assert book["title"] == "BadTitle"
    assert book["description"] == "line one\nline two\ttab"
    assert book["contributors"][0]["name"] == "Ann Author"
    opf = SafeET.fromstring((world.repo_path / book["folder"] / "metadata.opf").read_bytes())
    assert opf.find(f"{OPF}metadata").findtext(f"{DC}title") == "BadTitle"  # type: ignore[union-attr]


def test_metadata_drops_control_characters() -> None:
    meta = BookMetadata(
        title="a\x00b",
        contributors=[Contributor(name="c\x1fd", sort_name="d\x00, c")],
        identifiers={"x\x02": "y\x03"},
        subjects=["\x7fs"],
        series="s\x0e",
    )
    assert (meta.title, meta.series, meta.subjects) == ("ab", "s", ["s"])
    assert meta.contributors[0].name == "cd" and meta.contributors[0].sort_name == "d, c"
    assert meta.identifiers == {"x": "y"}


def test_the_opf_writer_escapes_whatever_it_is_given() -> None:
    from datetime import UTC, datetime

    from echobook_server.library import opf

    # Built without validation, as if a row held a control character.
    meta = BookMetadata.model_construct(
        title="t\x01<&>",
        subtitle=None,
        sort_title=None,
        contributors=[],
        series="s\x02",
        series_index=None,
        language=None,
        publisher="p\x00",
        published=None,
        description=None,
        identifiers={"isbn": "1\x04"},
        subjects=[],
    )
    data = opf.render(opf.OpfBook(uuid.uuid4(), meta, datetime(2027, 1, 1, tzinfo=UTC)))
    root = SafeET.fromstring(data)
    assert root.find(f"{OPF}metadata").findtext(f"{DC}title") == "t<&>"  # type: ignore[union-attr]


# -- 5. two items joining one book at once -------------------------------------------------------


def test_two_items_joining_one_book_at_once_keep_their_own_bytes(world: World) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    first, second = b.mp3(100), b.mp3(160)
    items = [world.upload([("x.mp3", data)]) for data in (first, second)]
    for item in items:
        world.wait(item, "needs_review")
    for item in items:
        assert world.approve(item, book_id=book).status_code == 200
    for item in items:
        world.wait(item, "done")
    files = world.book(book)["files"]
    assert sorted(f["position"] for f in files) == [0, 1, 2]
    names = [f["name"] for f in files]
    assert len(set(names)) == 3
    for f in files:
        on_disk = (world.repo_path / world.book(book)["folder"] / f["name"]).read_bytes()
        assert hashlib.sha256(on_disk).hexdigest() == f["sha256"]
    assert {f["sha256"] for f in files if f["format"] == "mp3"} == {
        hashlib.sha256(first).hexdigest(),
        hashlib.sha256(second).hexdigest(),
    }


# -- 6. deleting while organise adds to the book -------------------------------------------------


def test_deleting_a_book_while_files_join_it_leaves_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = world.add_book([("a.epub", b.epub3())])
    real = library.copy_in
    maker = world.client.app.state.sessionmaker
    box = world.client.app.state.box

    async def delete_meanwhile(
        op: Any, source: Any, target: str, total: int = 0, task: Any = None
    ) -> None:
        await real(op, source, target, total, task)
        async with maker() as session:  # the owner deletes the book just after the copy
            assert await library.mark_deleting(session, uuid.UUID(book))
            await session.commit()
            row = await session.get(Book, uuid.UUID(book))
            assert row is not None
            repo = await session.get(Repo, row.repo_id)
            assert repo is not None
            await library.purge(session, await library.place(session, box, repo), row.id)

    monkeypatch.setattr(library, "copy_in", delete_meanwhile)
    item = world.upload([("a.m4b", b.m4b())])
    world.wait(item, "needs_review")
    world.approve(item, book_id=book)
    failed = world.wait(item, "failed")
    assert "deleted" in failed["error"]
    world.wait_job(failed["job_id"])
    assert world.files_on_disk() == set()
    assert world.used() == (0, 0)


# -- 7. covers that are too big ------------------------------------------------------------------


def _png_header(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\0" * 64))
        + chunk(b"IEND", b"")
    )


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_oversized_covers_are_refused_before_decoding() -> None:
    # 100 M pixels: above our limit, below the point where Pillow would raise by itself.
    big = _png_header(10_000, 10_000)
    assert covers.size_of(big) is None
    assert covers.thumbnail(big) is None
    assert covers.size_of(_png_header(100, 50)) == (100, 50)


# -- following jobs one started ------------------------------------------------------------------


def test_the_approver_and_the_editor_can_follow_their_jobs(world: World) -> None:
    world.share("cat", "write")
    item = world.upload([("a.epub", b.epub3())])  # ann uploads
    world.wait(item, "needs_review")
    approved = world.approve(item, who="cat")  # cat approves
    assert approved.status_code == 200, approved.text
    done = world.wait(item, "done")  # the uploader follows the item
    assert world.wait_job(done["job_id"], who="cat")["status"] == "done"  # the approver the job
    book = done["book_id"]
    edited = world.client.patch(
        f"/api/v1/books/{book}", headers=world.h("cat"), json={"title": "Another Title"}
    )
    assert edited.status_code == 200, edited.text
    move = edited.json()["move_job_id"]
    assert move and world.wait_job(move, who="cat")["status"] == "done"


def test_a_cut_off_epub_says_it_is_damaged(world: World) -> None:
    whole = b.epub3()
    item = world.upload([("book.epub", whole[: len(whole) * 2 // 3])])
    failed = world.wait(item, "failed")
    assert "damaged or incomplete" in failed["error"]


def test_a_refused_file_says_what_it_is(world: World) -> None:
    world.settings.ingest_formats = ["epub"]
    pdf = world.upload([("book.epub", b.pdf())])
    assert "this file is a PDF, which isn't a format" in world.wait(pdf, "failed")["error"]
    unknown = world.upload([("book.epub", b"<html></html>")])
    assert "isn't a format EchoBook accepts" in world.wait(unknown, "failed")["error"]


def test_an_empty_chunk_is_refused_while_bytes_are_left(world: World) -> None:
    """A client that sends no bytes would otherwise get the same offset back and loop forever."""
    data = b.epub3()
    item = world.start([("book.epub", data)]).json()["id"]
    empty = world.chunk(item, 0, 0, b"")
    assert empty.status_code == 400
    assert f"{len(data)} bytes to send" in empty.json()["detail"]
    assert world.item(item)["files"][0]["received"] == 0
    assert world.chunk(item, 0, 5, b"").status_code == 409  # the wrong offset still says where
    assert world.chunk(item, 0, 0, data).json()["received"] == len(data)
    # Once the file is whole, an empty chunk changes nothing and is harmless.
    done = world.chunk(item, 0, len(data), b"")
    assert done.status_code == 200 and done.json()["received"] == len(data)
