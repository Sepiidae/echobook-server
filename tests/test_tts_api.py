"""Audiobook generation through the API: providers (sealed keys), preferences, chapter review,
estimates and the job, with a fake speech provider and a fake ffmpeg (no network, no ffmpeg).
Runs on every database (see conftest.py)."""

import asyncio
import itertools
import json
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from echobook_server import migrate
from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker, utcnow
from echobook_server.models import Job, TtsProvider, User
from echobook_server.readalong.text import spine_text
from echobook_server.security.crypto import SecretBox, load_master_key
from echobook_server.services import tts as service
from echobook_server.tts import FFmpeg, SpeechRequest, TTSRequestError
from echobook_server.tts import jobs as tts_jobs
from echobook_server.tts.testing import FakeFFmpeg, FakeSpeechClient

from . import metadata_builders as b
from . import tts_books
from .test_ingest import World

KEY = "sk-test-not-a-real-key-123"
BASE = "http://tts.test/v1"
PROVIDER = {
    "name": "Local speech",
    "base_url": BASE,
    "model": "tts-1",
    "voices": ["alloy", "nova"],
    "default_voice": "alloy",
    "api_key": KEY,
    "price_per_million_chars": "15",
}


class Fakes:
    def __init__(self) -> None:
        self.client = FakeSpeechClient(b"\xff" * 512, voices=["alloy", "nova"])
        self.ffmpeg = FakeFFmpeg()
        self.fail: str | None = None

    async def synthesize(self, request: SpeechRequest) -> bytes:
        if self.fail is not None:
            raise TTSRequestError(self.fail, status=401)
        return await self.client.synthesize(request)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    found = Fakes()

    def client_for(provider: TtsProvider, box: SecretBox) -> Any:
        assert service.api_key(box, provider) in (KEY, None)  # the key opens
        client = FakeSpeechClient(b"")
        client.synthesize = found.synthesize  # type: ignore[method-assign]
        client.list_voices = found.client.list_voices  # type: ignore[method-assign]
        return client

    monkeypatch.setattr(service, "client_for", client_for)
    monkeypatch.setattr(service, "locate_ffmpeg", lambda settings: found.ffmpeg)
    return found


@pytest.fixture
def world(tmp_path: Path, database_url: str) -> Iterator[World]:
    settings = Settings(  # type: ignore[call-arg]
        data_dir=tmp_path, database_url=database_url, job_poll_seconds=0.05, _env_file=None
    )
    with TestClient(create_app(settings)) as client:
        yield World(client, settings)


def _provider(world: World, **changes: Any) -> dict[str, Any]:
    response = world.client.post(
        "/api/v1/tts/providers", headers=world.h("admin"), json={**PROVIDER, **changes}
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def _sealed(world: World, provider_id: str) -> str | None:
    async def read() -> str | None:
        engine = make_engine(world.settings.resolved_database_url())
        try:
            async with make_sessionmaker(engine)() as session:
                row = await session.scalar(
                    select(TtsProvider).where(TtsProvider.id == uuid.UUID(provider_id))
                )
                assert row is not None
                return row.api_key_sealed
        finally:
            await engine.dispose()

    return asyncio.run(read())


# -- providers ---------------------------------------------------------------------------------


def test_admins_manage_providers_and_keys_never_come_back(world: World) -> None:
    created = _provider(world)
    assert created["has_api_key"] is True and created["base_url"] == BASE
    assert KEY not in json.dumps(created)
    sealed = _sealed(world, created["id"])
    assert sealed and KEY not in sealed
    box = SecretBox(load_master_key(None, world.settings.data_dir))
    assert box.open(sealed, service.API_KEY_PURPOSE).decode() == KEY

    assert (
        world.client.post(
            "/api/v1/tts/providers", headers=world.h("ann"), json=PROVIDER
        ).status_code
        == 403
    )
    again = world.client.post("/api/v1/tts/providers", headers=world.h("admin"), json=PROVIDER)
    assert again.status_code == 409
    for bad in (
        {"base_url": "ftp://x"},
        {"base_url": "http://user:pw@tts.test/v1"},
        {"price_per_million_chars": "lots"},
        {"default_voice": "echo"},
    ):
        response = world.client.post(
            "/api/v1/tts/providers",
            headers=world.h("admin"),
            json={**PROVIDER, "name": "Other", **bad},
        )
        assert response.status_code == 422, bad

    # Users see enabled providers without their address; disabled ones disappear for them.
    (seen,) = world.client.get("/api/v1/tts/providers", headers=world.h("ann")).json()
    assert seen["base_url"] is None and seen["voices"] == ["alloy", "nova"]
    url = f"/api/v1/tts/providers/{created['id']}"
    patched = world.client.patch(
        url, headers=world.h("admin"), json={"enabled": False, "clear_api_key": True}
    ).json()
    assert patched["enabled"] is False and patched["has_api_key"] is False
    assert _sealed(world, created["id"]) is None
    assert world.client.get("/api/v1/tts/providers", headers=world.h("ann")).json() == []
    assert world.client.get(url, headers=world.h("ann")).status_code == 404
    assert world.client.patch(url, headers=world.h("ann"), json={}).status_code == 403
    assert world.client.delete(url, headers=world.h("admin")).status_code == 204
    assert world.client.get(url, headers=world.h("admin")).status_code == 404


def test_check_sends_the_key_and_hides_it_in_errors(world: World) -> None:
    created = _provider(world)
    url = f"/api/v1/tts/providers/{created['id']}/check"
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{BASE}/audio/voices").respond(json={"voices": ["alloy", "nova", "onyx"]})
        speech = mock.post(f"{BASE}/audio/speech").respond(
            content=b"ID3audio", headers={"content-type": "audio/mpeg"}
        )
        ok = world.client.post(url, headers=world.h("admin"), json={})
        assert ok.status_code == 200, ok.text
        assert ok.json() == {
            "ok": True,
            "error": None,
            "voices": ["alloy", "nova", "onyx"],
            "audio_bytes": 8,
        }
        assert speech.calls.last.request.headers["authorization"] == f"Bearer {KEY}"
        speech.respond(401, json={"error": f"Incorrect API key provided: {KEY}"})
        bad = world.client.post(url, headers=world.h("admin")).json()
    assert bad["ok"] is False and KEY not in bad["error"] and "***" in bad["error"]
    assert world.client.post(url, headers=world.h("ann")).status_code == 403


def test_sample_and_preferences(world: World, fakes: Fakes) -> None:
    created = _provider(world)
    assert world.client.get("/api/v1/tts/preferences", headers=world.h("ann")).json() == {
        "provider_id": None,
        "voice": "",
        "speed": 1.0,
        "read_titles": True,
    }
    prefs = {"provider_id": created["id"], "voice": "nova", "speed": 1.5, "read_titles": False}
    saved = world.client.put("/api/v1/tts/preferences", headers=world.h("ann"), json=prefs)
    assert saved.status_code == 200 and saved.json() == prefs
    assert world.client.get("/api/v1/tts/preferences", headers=world.h("ann")).json() == prefs
    for bad in ({"voice": "echo"}, {"speed": 9.0}):
        response = world.client.put(
            "/api/v1/tts/preferences", headers=world.h("ann"), json={**prefs, **bad}
        )
        assert response.status_code == 422, bad

    sample = world.client.post(
        f"/api/v1/tts/providers/{created['id']}/sample",
        headers=world.h("ann"),
        json={"text": "Hello there."},
    )
    assert sample.status_code == 200 and sample.headers["content-type"] == "audio/mpeg"
    request = fakes.client.requests[-1]
    assert (request.voice, request.speed, request.input) == ("nova", 1.0, "Hello there.")


# -- generating --------------------------------------------------------------------------------


def _wait_job(world: World, job: str) -> dict[str, Any]:
    body = world.wait_job(job)
    body["tasks"] = world.client.get(f"/api/v1/jobs/{job}", headers=world.h("ann")).json()["tasks"]
    return body


def test_review_estimate_and_generate_an_audiobook(world: World, fakes: Fakes) -> None:
    book = world.add_book([("Spoken.epub", tts_books.epub())])
    assert (
        world.client.post(
            f"/api/v1/books/{book}/audiobook/estimate", headers=world.h("ann"), json={}
        )
        .json()["detail"]
        .startswith("no text-to-speech provider")
    )
    provider = _provider(world)

    found = world.client.get(f"/api/v1/books/{book}/audiobook/chapters", headers=world.h("ann"))
    assert found.status_code == 200, found.text
    body = found.json()
    assert body["format"] == "epub" and body["method"] == "toc"
    assert [(c["title"], c["include"]) for c in body["chapters"]] == [
        ("Contents", False),
        ("The Beginning", True),
        ("The Middle", True),
        ("The End", True),
    ]
    assert body["chapters"][1]["preview"].startswith("One")

    choice = {
        "voice": "nova",
        "chapters": [{"index": 2, "include": False}, {"index": 3, "title": "Finale"}],
    }
    estimate = world.client.post(
        f"/api/v1/books/{book}/audiobook/estimate", headers=world.h("ann"), json=choice
    )
    assert estimate.status_code == 200, estimate.text
    guess = estimate.json()
    assert guess["chapters"] == 2 and guess["voice"] == "nova"
    assert guess["provider_id"] == provider["id"] and guess["fits"] is True
    assert guess["characters"] > 0 and guess["cost"] is not None

    # Readers can't generate; unknown voices are refused.
    world.share("bob", "read")
    assert (
        world.client.get(
            f"/api/v1/books/{book}/audiobook/chapters", headers=world.h("bob")
        ).status_code
        == 403
    )
    wrong = world.client.post(
        f"/api/v1/books/{book}/audiobook", headers=world.h("ann"), json={"voice": "echo"}
    )
    assert wrong.status_code == 422

    used_before = world.used()
    started = world.client.post(
        f"/api/v1/books/{book}/audiobook", headers=world.h("ann"), json=choice
    )
    assert started.status_code == 202, started.text
    job = _wait_job(world, started.json()["job_id"])
    assert job["status"] == "done", job
    assert [t["key"] for t in job["tasks"]] == [
        "text",
        "chapter:0",
        "chapter:1",
        "assemble",
        "store",
    ]
    assert {r.voice for r in fakes.client.requests} == {"nova"}
    spoken = [r.input for r in fakes.client.requests]
    assert "Finale" in spoken and "The Middle" not in spoken

    detail = world.book(book)
    m4b = next(f for f in detail["files"] if f["format"] == "m4b")
    assert m4b["name"] == "The Spoken Word.m4b" and m4b["media_type"] == "audio/mp4"
    assert m4b["duration_ms"] > 0
    assert [c["title"] for c in m4b["chapters"]] == ["The Beginning", "Finale"]
    assert sorted(detail["formats"]) == ["epub", "m4b"]
    folder = world.repo_path / detail["folder"]
    alignment = json.loads((folder / "alignment.json").read_text())
    assert alignment["m4b"] == "The Spoken Word.m4b" and alignment["voice"] == "nova"
    assert [c["href"] for c in alignment["chapters"]] == [
        "OEBPS/text/one.xhtml",
        "OEBPS/text/two.xhtml",
    ]
    assert (folder / "The Spoken Word.m4b").stat().st_size == m4b["size"]
    location, grant = world.used()
    assert location - used_before[0] == m4b["size"] and grant - used_before[1] == m4b["size"]
    assert "The Spoken Word.m4b" in (folder / "metadata.opf").read_text()
    # The scratch space is gone.
    work = world.settings.resolved_tts_work_dir()
    assert not work.exists() or not any(work.iterdir())


def test_provider_failures_fail_the_job_without_the_key(world: World, fakes: Fakes) -> None:
    book = world.add_book([("Spoken.epub", tts_books.epub())])
    _provider(world)
    fakes.fail = f"speech request failed: HTTP 401 bad key {KEY}"
    started = world.client.post(f"/api/v1/books/{book}/audiobook", headers=world.h("ann"), json={})
    assert started.status_code == 202, started.text
    job = _wait_job(world, started.json()["job_id"])
    assert job["status"] == "failed"
    assert "text-to-speech provider failed" in job["message"]
    assert KEY not in job["message"] and "***" in job["message"]
    assert all(f["format"] != "m4b" for f in world.book(book)["files"])


def test_a_book_without_readable_text_is_refused(world: World, fakes: Fakes) -> None:
    book = world.add_book([("Tale.m4b", b.m4b())])
    _provider(world)
    response = world.client.post(
        f"/api/v1/books/{book}/audiobook/estimate", headers=world.h("ann"), json={}
    )
    assert response.status_code == 422 and "EPUB or PDF" in response.json()["detail"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_generation_with_real_ffmpeg(world: World, fakes: Fakes) -> None:
    """The same job, with ffmpeg really decoding and encoding (CI installs it)."""
    silent = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "anullsrc=r=24000:cl=mono", "-t", "0.5", "-c:a", "libmp3lame", "-b:a", "32k",
         "-f", "mp3", "pipe:1"],
        check=True,
        capture_output=True,
    ).stdout  # fmt: skip
    fakes.client = FakeSpeechClient(silent)
    fakes.ffmpeg = FFmpeg.locate()
    book = world.add_book([("Spoken.epub", tts_books.epub())])
    _provider(world)
    started = world.client.post(f"/api/v1/books/{book}/audiobook", headers=world.h("ann"), json={})
    assert started.status_code == 202, started.text
    job = world.wait_job(started.json()["job_id"])
    assert job["status"] == "done", job
    m4b = next(f for f in world.book(book)["files"] if f["format"] == "m4b")
    path = world.repo_path / world.book(book)["folder"] / m4b["name"]
    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_chapters", str(path)],
            check=True,
            capture_output=True,
        ).stdout
    )
    assert [c["tags"]["title"] for c in probe["chapters"]] == [
        "The Beginning",
        "The Middle",
        "The End",
    ]


def test_samples_are_rate_limited_per_user_and_cached(world: World, fakes: Fakes) -> None:
    created = _provider(world)
    world.client.app.state.tts_samples = service.SampleDesk(2)  # type: ignore[attr-defined]
    url = f"/api/v1/tts/providers/{created['id']}/sample"

    def ask(who: str, text: str, voice: str = "alloy") -> Any:
        return world.client.post(url, headers=world.h(who), json={"text": text, "voice": voice})

    assert ask("ann", "One.").status_code == 200
    assert ask("ann", "Two.").status_code == 200
    made = len(fakes.client.requests)
    # Samples already made come from the cache, for anyone, and don't count.
    for who in ("ann", "bob"):
        again = ask(who, "One.")
        assert again.status_code == 200 and again.content == b"\xff" * 512
    assert len(fakes.client.requests) == made
    refused = ask("ann", "Three.")
    assert refused.status_code == 429 and int(refused.headers["Retry-After"]) > 0
    assert ask("ann", "One.", voice="nova").status_code == 429  # another voice is a new sample
    assert ask("bob", "Three.").status_code == 200  # limits are per user
    assert len(fakes.client.requests) == made + 1
    # Changing the provider makes its samples new again.
    world.client.patch(
        f"/api/v1/tts/providers/{created['id']}", headers=world.h("admin"), json={"model": "tts-2"}
    )
    assert ask("bob", "One.").status_code == 200
    assert fakes.client.requests[-1].model == "tts-2"


def test_the_sample_window_slides() -> None:
    now = [0.0]
    desk = service.SampleDesk(2, window=60, clock=lambda: now[0])
    user = uuid.uuid4()
    assert desk.claim(user) is None and desk.claim(user) is None
    assert desk.claim(user) == 60
    now[0] = 30
    assert desk.claim(user) == 30
    now[0] = 60.5  # both have left the window; refusals weren't counted
    assert desk.claim(user) is None and desk.claim(user) is None
    assert desk.claim(user) == 60


def test_the_sweep_removes_work_no_job_will_resume(settings: Settings) -> None:
    async def run() -> tuple[list[str], dict[str, uuid.UUID]]:
        engine = make_engine(settings.resolved_database_url())
        await migrate.upgrade(engine)
        maker = make_sessionmaker(engine)
        ids: dict[str, uuid.UUID] = {}
        try:
            async with maker() as session:
                user = User(username="sweeper")
                session.add(user)
                await session.flush()
                old = utcnow() - timedelta(hours=settings.failed_retention_hours + 1)
                for name, status, finished in (
                    ("running", "running", None),
                    ("queued", "queued", None),
                    ("paused", "paused", None),
                    ("done", "done", utcnow()),
                    ("cancelled", "cancelled", utcnow()),
                    ("failed_recently", "failed", utcnow()),
                    ("failed_long_ago", "failed", old),
                ):
                    job = Job(
                        kind=service.JOB_KIND,
                        owner_user_id=user.id,
                        status=status,
                        finished_at=finished,
                    )
                    session.add(job)
                    await session.flush()
                    ids[name] = job.id
                await session.commit()
            ids["deleted"] = uuid.uuid4()
            root = settings.resolved_tts_work_dir()
            for job_id in ids.values():
                (root / str(job_id) / "audio").mkdir(parents=True)
            (root / "not-a-job").mkdir()
            return await tts_jobs.sweep(maker, settings), ids
        finally:
            await engine.dispose()

    removed, ids = asyncio.run(run())
    gone = {name for name, job_id in ids.items() if str(job_id) in removed}
    assert gone == {"done", "cancelled", "failed_long_ago", "deleted"}
    left = {p.name for p in settings.resolved_tts_work_dir().iterdir()}
    assert left == {
        "not-a-job",
        *(str(ids[n]) for n in ("running", "queued", "paused", "failed_recently")),
    }


def test_generated_alignment_builds_a_sync_map_pointing_at_the_text(
    world: World, fakes: Fakes
) -> None:
    """Generate with the fakes; the store step queues the read-along build, whose anchors must
    point at the words each stretch of audio speaks, in each spine item's own text, including a
    chapter that runs across two spine items."""
    data = tts_books.epub(nav=tts_books.NAV_NO_END)
    assert tts_books.NAV_NO_END != tts_books.NAV
    book = world.add_book([("Spoken.epub", data)])
    _provider(world)
    started = world.client.post(f"/api/v1/books/{book}/audiobook", headers=world.h("ann"), json={})
    assert started.status_code == 202, started.text
    job = world.wait_job(started.json()["job_id"])
    assert job["status"] == "done", job
    sync_job = job["result"]["sync_job_id"]
    assert sync_job and world.wait_job(sync_job)["status"] == "done"

    doc = world.client.get(f"/api/v1/books/{book}/sync", headers=world.h("ann")).json()
    assert doc["source"] == "generated"
    files = {f["format"]: f["id"] for f in world.book(book)["files"]}
    assert doc["tracks"] == [{"file_id": files["m4b"]}]
    texts = {
        name: spine_text(body).text
        for name, body in (
            ("OEBPS/text/one.xhtml", tts_books.ONE),
            ("OEBPS/text/two.xhtml", tts_books.TWO),
        )
    }
    spoken = [
        (a["text"]["href"], texts[a["text"]["href"]][a["text"]["char"] : a["text"]["char_end"]])
        for a in doc["anchors"]
    ]
    assert spoken == [
        (
            "OEBPS/text/one.xhtml",
            "One\n\nIt was a bright cold day in April.\n\nThe clocks were striking thirteen.",
        ),
        ("OEBPS/text/one.xhtml", "Two\n\nHalfway there & still going."),
        ("OEBPS/text/two.xhtml", "Three\n\nAnd so it ended.\n\nQuietly."),
    ]
    assert [a["text"]["spine"] for a in doc["anchors"]] == [1, 1, 2]
    times = [(a["audio"]["ms"], a["audio"]["end_ms"]) for a in doc["anchors"]]
    assert all(start < end for start, end in times)
    assert times[1][1] == times[2][0]  # the split segment shares its time, with no gap
    assert all(a[1] <= b[0] for a, b in itertools.pairwise(times))
    assert doc["chapters"] == [
        {
            "spine": 1,
            "href": "OEBPS/text/one.xhtml",
            "text_length": len(texts["OEBPS/text/one.xhtml"]),
        },
        {
            "spine": 2,
            "href": "OEBPS/text/two.xhtml",
            "text_length": len(texts["OEBPS/text/two.xhtml"]),
        },
    ]
