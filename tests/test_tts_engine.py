"""The audiobook generator end to end, against a fake TTS server that returns silent MP3s.

These need ffmpeg and are skipped when it isn't installed (CI installs it)."""

import asyncio
import itertools
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import respx

from echobook_server.tts import (
    AudiobookGenerator,
    BookMetadata,
    Chapter,
    FFmpeg,
    FFmpegNotFoundError,
    GenerationOptions,
    OpenAISpeechClient,
    Progress,
    TTSRequestError,
    VoiceSettings,
)
from echobook_server.tts.testing import FakeSpeechClient

BASE = "http://tts.test/v1"
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
# CI installs ffmpeg and sets ECHOBOOK_TEST_REQUIRE_FFMPEG, so these can't be skipped silently.
if os.environ.get("ECHOBOOK_TEST_REQUIRE_FFMPEG") and not HAVE_FFMPEG:
    raise RuntimeError("ECHOBOOK_TEST_REQUIRE_FFMPEG is set but ffmpeg is not installed")
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")

VOICE = VoiceSettings(model="tts-1", voice="alloy")
CHAPTERS = [
    Chapter(title="Chapter One", text="It was a dark night. " * 12, href="ch1.xhtml"),
    Chapter(title="", text="   "),
    Chapter(title="Chapter Three", paragraphs=["Short.", "Another paragraph here."]),
]


@pytest.fixture(scope="module")
def silent_mp3() -> Callable[[float], bytes]:
    """Silent MP3 of a given length, made with ffmpeg (cached)."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    cache: dict[int, bytes] = {}

    def make(seconds: float) -> bytes:
        key = round(seconds * 100)
        if key not in cache:
            cache[key] = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=24000:cl=mono",
                    "-t",
                    f"{key / 100:.2f}",
                    "-c:a",
                    "libmp3lame",
                    "-b:a",
                    "32k",
                    "-f",
                    "mp3",
                    "pipe:1",
                ],
                check=True,
                capture_output=True,
            ).stdout
        return cache[key]

    return make


@pytest.fixture(scope="module")
def cover(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg is not installed")
    path = tmp_path_factory.mktemp("cover") / "cover.jpg"
    subprocess.run(
        [
            *("ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=64x64"),
            *("-frames:v", "1", str(path)),
        ],
        check=True,
    )
    return path


def _fake_server(silent_mp3: Callable[[float], bytes]) -> respx.Route:
    """A fake provider: audio length grows with the input (20 ms a character, 0.2 s minimum)."""

    def handler(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["input"]
        audio = silent_mp3(max(0.2, len(text) * 0.02))
        return httpx.Response(200, content=audio, headers={"content-type": "audio/mpeg"})

    return respx.post(f"{BASE}/audio/speech").mock(side_effect=handler)


def _generator(
    work_dir: Path,
    cover: Path | None = None,
    client: object = None,
    chapters: list[Chapter] = CHAPTERS,
) -> AudiobookGenerator:
    return AudiobookGenerator(
        chapters,
        BookMetadata(title="A Test Book", author="Ann Author", cover=cover),
        VOICE,
        client=client or OpenAISpeechClient(BASE, "sk-secret", max_concurrency=3),  # type: ignore[arg-type]
        ffmpeg=FFmpeg.locate(),
        work_dir=work_dir,
        options=GenerationOptions(max_chunk_chars=100),
    )


def _probe(path: Path) -> dict[str, object]:
    out = subprocess.run(
        [
            *("ffprobe", "-v", "error", "-print_format", "json", "-show_format"),
            *("-show_streams", "-show_chapters", str(path)),
        ],
        check=True,
        capture_output=True,
    ).stdout
    result: dict[str, object] = json.loads(out)
    return result


@needs_ffmpeg
@respx.mock
def test_generates_chapters_m4b_and_alignment(
    tmp_path: Path, silent_mp3: Callable[[float], bytes], cover: Path
) -> None:
    route = _fake_server(silent_mp3)
    generator = _generator(tmp_path, cover)
    events: list[Progress] = []

    async def run() -> None:
        for index in generator.pending():
            await generator.generate_chapter(index, progress=events.append)
        await generator.assemble(progress=events.append)

    asyncio.run(run())
    # One request per distinct chunk: chapter 1 repeats itself, so some chunks are shared.
    distinct = sum(len({(c.kind, c.text) for c in p.chunks}) for p in generator.plan)
    assert route.call_count == distinct < sum(len(p.chunks) for p in generator.plan)

    # Progress: characters only go up and end at the total.
    chars = [e.characters_done for e in events]
    assert chars == sorted(chars) and chars[-1] == generator.characters_total
    assert events[-1].stage == "done"
    assert [e.chapter_index for e in events if e.stage == "chapter_done"] == [0, 1, 2]

    # One MP3 per chapter with text, tagged, with the cover.
    assert sorted(p.name for p in tmp_path.glob("*.mp3")) == ["chapter-001.mp3", "chapter-003.mp3"]
    mp3 = _probe(tmp_path / "chapter-001.mp3")
    tags = mp3["format"]["tags"]  # type: ignore[index]
    assert tags["title"] == "Chapter One" and tags["album"] == "A Test Book"
    assert tags["artist"] == "Ann Author" and tags["composer"] == "EchoBook TTS: alloy"
    assert any(s["codec_type"] == "video" for s in mp3["streams"])  # type: ignore[attr-defined]

    # The M4B: chapter markers for chapters with text, tags and cover.
    alignment = json.loads((tmp_path / "alignment.json").read_text())
    m4b = _probe(tmp_path / alignment["m4b"])
    chapters = m4b["chapters"]
    assert [c["tags"]["title"] for c in chapters] == ["Chapter One", "Chapter Three"]  # type: ignore[attr-defined]
    m4b_tags = m4b["format"]["tags"]  # type: ignore[index]
    assert m4b_tags["title"] == "A Test Book" and m4b_tags["composer"] == "EchoBook TTS: alloy"
    assert any(s["codec_type"] == "video" for s in m4b["streams"])  # type: ignore[attr-defined]
    duration_ms = float(m4b["format"]["duration"]) * 1000  # type: ignore[index]
    assert abs(duration_ms - alignment["duration_ms"]) < 150

    # The alignment: monotonic, contiguous, and consistent with the chapter markers.
    assert alignment["narrator"] == "EchoBook TTS: alloy" and alignment["version"] == 1
    assert [c["index"] for c in alignment["chapters"]] == [0, 1, 2]
    assert alignment["chapters"][1]["mp3"] is None and alignment["chapters"][1]["segments"] == []
    for chapter, marker in zip(
        [c for c in alignment["chapters"] if c["mp3"]], chapters, strict=True
    ):
        assert abs(float(marker["start_time"]) * 1000 - chapter["m4b_start_ms"]) < 2  # type: ignore[index]
        # Loudness normalisation doesn't change the length the timings were measured on.
        flac = _probe(tmp_path / chapter["mp3"].replace(".mp3", ".flac"))
        assert abs(float(flac["format"]["duration"]) * 1000 - chapter["duration_ms"]) <= 1  # type: ignore[index]
        segments = chapter["segments"]
        assert segments[0]["start_ms"] == 0
        assert segments[-1]["end_ms"] == chapter["duration_ms"]
        text_chars = [s for s in segments if s["kind"] == "text"]
        for before, after in itertools.pairwise(segments):
            assert before["end_ms"] == after["start_ms"]
            assert after["end_ms"] > after["start_ms"]
        for before, after in itertools.pairwise(text_chars):
            assert after["char_start"] >= before["char_end"]
        # Measured, not guessed: each segment is about as long as the fake audio we served.
        assert all(s["end_ms"] - s["start_ms"] >= 190 for s in segments)
    first = alignment["chapters"][0]
    source = CHAPTERS[0].source_text
    seg = first["segments"][1]
    assert source[seg["char_start"] : seg["char_end"]].startswith("It was a dark night.")
    assert first["href"] == "ch1.xhtml"
    # Chunk scratch files are gone.
    assert not list((tmp_path / "chunks").glob("*.wav"))


@needs_ffmpeg
def test_resumes_after_the_last_finished_chapter(
    tmp_path: Path, silent_mp3: Callable[[float], bytes]
) -> None:
    calls = 0

    def audio(request: object) -> bytes:
        nonlocal calls
        calls += 1
        return silent_mp3(0.2)

    fake = FakeSpeechClient(audio)
    first = _generator(tmp_path, client=fake)
    asyncio.run(first.generate_chapter(0))
    assert first.completed() == [0] and first.pending() == [1, 2]
    used = calls

    # A new run (the job restarted) skips chapter 1 and makes no requests for it.
    second = _generator(tmp_path, client=fake)
    assert second.pending() == [1, 2]
    asyncio.run(second.generate_chapter(0))
    assert calls == used
    asyncio.run(second.generate_all())
    assert calls == used + len({c.text for c in second.plan[2].chunks})
    assert second.pending() == []

    # Changed text or voice settings make the chapter pending again.
    changed = [Chapter(title="Chapter One", text="Different text."), *CHAPTERS[1:]]
    assert _generator(tmp_path, client=fake, chapters=changed).pending() == [0]


@needs_ffmpeg
@respx.mock
def test_chapter_fails_cleanly_when_provider_keeps_failing(tmp_path: Path) -> None:
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(503))

    async def no_sleep(_: float) -> None:
        return None

    client = OpenAISpeechClient(BASE, max_retries=1, sleep=no_sleep)
    generator = _generator(tmp_path, client=client)
    with pytest.raises(ExceptionGroup) as info:
        asyncio.run(generator.generate_chapter(0))
    assert info.group_contains(TTSRequestError)
    assert generator.pending() == [0, 1, 2]


@needs_ffmpeg
def test_assemble_needs_every_chapter(tmp_path: Path, silent_mp3: Callable[[float], bytes]) -> None:
    generator = _generator(tmp_path, client=FakeSpeechClient(silent_mp3(0.2)))
    asyncio.run(generator.generate_chapter(0))
    with pytest.raises(RuntimeError, match="chapter 2"):
        asyncio.run(generator.assemble())


def test_missing_ffmpeg_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FFmpegNotFoundError, match="ffmpeg"):
        FFmpeg.locate(ffmpeg_path=tmp_path / "no-such-ffmpeg")
