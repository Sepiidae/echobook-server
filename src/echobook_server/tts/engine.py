"""The audiobook generator: chapters in, per-chapter MP3s, one M4B and a read-along alignment out.

A queue job drives it one chapter at a time::

    generator = AudiobookGenerator(chapters, book, voice, client=client, ffmpeg=ffmpeg,
                                   work_dir=work_dir)
    for index in generator.pending():          # chapters not finished in an earlier run
        await generator.generate_chapter(index, progress=report)
    result = await generator.assemble(progress=report)

Everything is written under ``work_dir`` (a local scratch directory, because ffmpeg needs real
files); the job copies the results into the repo's storage afterwards. A chapter counts as done
when its ``chapter-NNN.json`` manifest exists and was made from the same text and settings, so a
job that restarts with the same ``work_dir`` carries on after the last finished chapter. Chunk
audio is cached by content, so even a half-finished chapter doesn't pay for its chunks twice.

Audio path: provider MP3 -> mono PCM WAV per chunk (exact sample counts, so alignment times are
exact) -> chapter WAV -> chapter FLAC (loudness normalised) -> chapter MP3 (tags, cover) and,
for the whole book, M4B (AAC, chapter markers, tags, cover).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import uuid
import wave
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from echobook_server.tts.client import SpeechClient, SpeechRequest
from echobook_server.tts.ffmpeg import FFmpeg, FFmpegError
from echobook_server.tts.text import DEFAULT_MAX_CHARS, Chapter, PreparedChapter, prepare_chapter

ALIGNMENT_VERSION = 1
ALIGNMENT_FILE = "alignment.json"
GENERATOR = "echobook-tts"


@dataclass(frozen=True)
class VoiceSettings:
    model: str
    voice: str
    speed: float = 1.0


@dataclass(frozen=True)
class BookMetadata:
    title: str
    author: str = ""
    cover: Path | None = None
    language: str | None = None

    def narrator(self, voice: VoiceSettings) -> str:
        return f"EchoBook TTS: {voice.voice}"


@dataclass(frozen=True)
class GenerationOptions:
    max_chunk_chars: int = DEFAULT_MAX_CHARS
    read_titles: bool = True
    sample_rate: int = 24000
    mp3_bitrate: str = "64k"
    m4b_bitrate: str = "64k"
    normalize_loudness: bool = True
    keep_chunks: bool = False


@dataclass(frozen=True)
class Progress:
    stage: Literal["chapter_started", "chunk_done", "chapter_done", "assembling", "done"]
    chapter_index: int | None
    chapter_count: int
    chunks_done: int = 0
    chunks_total: int = 0
    characters_done: int = 0
    characters_total: int = 0


ProgressCallback = Callable[[Progress], Awaitable[None] | None]


@dataclass(frozen=True)
class Segment:
    """One chunk of text and where it is in the chapter's audio.

    ``char_start``/``char_end`` index ``Chapter.source_text`` (or the title when ``kind`` is
    ``"title"``); ``start_ms``/``end_ms`` are from the start of the chapter's audio."""

    kind: Literal["title", "text"]
    char_start: int
    char_end: int
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class ChapterResult:
    index: int
    title: str
    href: str | None
    text_sha256: str
    text_length: int
    settings_key: str
    mp3: str | None
    flac: str | None
    samples: int
    sample_rate: int
    segments: tuple[Segment, ...] = field(default_factory=tuple)

    @property
    def duration_ms(self) -> int:
        return round(self.samples * 1000 / self.sample_rate) if self.sample_rate else 0

    @property
    def is_empty(self) -> bool:
        return self.mp3 is None

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["version"] = ALIGNMENT_VERSION
        data["duration_ms"] = self.duration_ms
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ChapterResult:
        fields = {k: v for k, v in data.items() if k not in {"version", "duration_ms"}}
        fields["segments"] = tuple(Segment(**s) for s in data["segments"])
        return cls(**fields)


@dataclass(frozen=True)
class BookResult:
    m4b: Path
    alignment: Path
    chapters: tuple[ChapterResult, ...]
    duration_ms: int


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _ffmetadata_escape(value: str) -> str:
    out = value.replace("\r\n", "\n").replace("\r", "\n")
    for char in ("\\", "=", ";", "#", "\n"):
        out = out.replace(char, "\\" + char)
    return out


def _concat_line(path: Path) -> str:
    return "file '" + str(path.resolve()).replace("'", "'\\''") + "'\n"


async def _notify(callback: ProgressCallback | None, progress: Progress) -> None:
    if callback is None:
        return
    result = callback(progress)
    if inspect.isawaitable(result):
        await result


class AudiobookGenerator:
    def __init__(
        self,
        chapters: Sequence[Chapter],
        book: BookMetadata,
        voice: VoiceSettings,
        *,
        client: SpeechClient,
        ffmpeg: FFmpeg,
        work_dir: Path,
        options: GenerationOptions | None = None,
    ) -> None:
        self.book = book
        self.voice = voice
        self.client = client
        self.ffmpeg = ffmpeg
        self.work_dir = work_dir
        self.options = options or GenerationOptions()
        self.plan: list[PreparedChapter] = [
            prepare_chapter(
                i,
                chapter,
                max_chars=self.options.max_chunk_chars,
                read_title=self.options.read_titles,
            )
            for i, chapter in enumerate(chapters)
        ]
        self.characters_total = sum(p.characters for p in self.plan)
        self.settings_key = _sha256(
            json.dumps(
                [
                    asdict(voice),
                    self.options.max_chunk_chars,
                    self.options.read_titles,
                    self.options.sample_rate,
                    self.options.mp3_bitrate,
                    self.options.normalize_loudness,
                ]
            )
        )[:16]
        self._chunk_dir = work_dir / "chunks"

    # -- resume ---------------------------------------------------------------------------

    def _manifest_path(self, index: int) -> Path:
        return self.work_dir / f"chapter-{index + 1:03d}.json"

    def _load_done(self, index: int) -> ChapterResult | None:
        path = self._manifest_path(index)
        if not path.is_file():
            return None
        try:
            result = ChapterResult.from_json(json.loads(path.read_text("utf-8")))
        except (ValueError, KeyError, TypeError):
            return None
        chapter = self.plan[index].chapter
        if (
            result.settings_key != self.settings_key
            or result.text_sha256 != _sha256(chapter.source_text)
            or result.title != chapter.title
            or result.href != chapter.href
        ):
            return None
        for name in (result.mp3, result.flac):
            if name is not None and not (self.work_dir / name).is_file():
                return None
        return result

    def completed(self) -> list[int]:
        return [p.index for p in self.plan if self._load_done(p.index) is not None]

    def pending(self) -> list[int]:
        return [p.index for p in self.plan if self._load_done(p.index) is None]

    def _characters_before(self, index: int) -> int:
        return sum(p.characters for p in self.plan[:index])

    # -- one chapter ----------------------------------------------------------------------

    def _chunk_path(self, kind: str, text: str) -> Path:
        return self._chunk_dir / f"{_sha256(self.settings_key + kind + text)[:32]}.wav"

    async def _synthesize_chunk(self, kind: str, text: str) -> Path:
        path = self._chunk_path(kind, text)
        if path.is_file():
            return path
        audio = await self.client.synthesize(
            SpeechRequest(
                model=self.voice.model,
                voice=self.voice.voice,
                input=text,
                speed=self.voice.speed,
                response_format="mp3",
            )
        )
        tmp = path.with_name(f"{path.stem}.{uuid.uuid4().hex}.tmp.wav")
        await self.ffmpeg.decode_to_wav(audio, tmp, sample_rate=self.options.sample_rate)
        os.replace(tmp, path)
        return path

    async def generate_chapter(
        self, index: int, *, progress: ProgressCallback | None = None
    ) -> ChapterResult:
        """Synthesise and assemble one chapter. Returns the earlier result when the chapter was
        already finished with the same text and settings."""
        done = self._load_done(index)
        if done is not None:
            return done
        prepared = self.plan[index]
        chapter = prepared.chapter
        count = len(self.plan)
        base_chars = self._characters_before(index)
        total = len(prepared.chunks)
        await _notify(
            progress,
            Progress(
                "chapter_started",
                index,
                count,
                0,
                total,
                base_chars,
                self.characters_total,
            ),
        )
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._chunk_dir.mkdir(exist_ok=True)

        # Identical chunks (a repeated refrain, say) are synthesised once.
        unique: dict[tuple[str, str], int] = {}
        for chunk in prepared.chunks:
            key = (chunk.kind, chunk.text)
            unique[key] = unique.get(key, 0) + 1
        counter = {"chunks": 0, "chars": 0}

        async def one(key: tuple[str, str]) -> Path:
            path = await self._synthesize_chunk(*key)
            counter["chunks"] += unique[key]
            counter["chars"] += len(key[1]) * unique[key]
            await _notify(
                progress,
                Progress(
                    "chunk_done",
                    index,
                    count,
                    counter["chunks"],
                    total,
                    base_chars + counter["chars"],
                    self.characters_total,
                ),
            )
            return path

        async with asyncio.TaskGroup() as group:
            tasks = {key: group.create_task(one(key)) for key in unique}
        chunk_files = [tasks[(c.kind, c.text)].result() for c in prepared.chunks]

        stem = f"chapter-{index + 1:03d}"
        result = ChapterResult(
            index=index,
            title=chapter.title,
            href=chapter.href,
            text_sha256=_sha256(chapter.source_text),
            text_length=len(chapter.source_text),
            settings_key=self.settings_key,
            mp3=None,
            flac=None,
            samples=0,
            sample_rate=self.options.sample_rate,
        )
        if chunk_files:
            samples, segments = self._join_wavs(
                prepared, chunk_files, self.work_dir / f"{stem}.wav"
            )
            await self._encode_chapter(index, stem)
            result = ChapterResult(
                **{
                    **asdict(result),
                    "mp3": f"{stem}.mp3",
                    "flac": f"{stem}.flac",
                    "samples": samples,
                    "segments": tuple(segments),
                }
            )
        _write_atomic(
            self._manifest_path(index),
            json.dumps(result.to_json(), ensure_ascii=False, indent=1).encode("utf-8"),
        )
        if not self.options.keep_chunks:
            for path in chunk_files:
                path.unlink(missing_ok=True)
        await _notify(
            progress,
            Progress(
                "chapter_done",
                index,
                count,
                total,
                total,
                base_chars + prepared.characters,
                self.characters_total,
            ),
        )
        return result

    def _join_wavs(
        self, prepared: PreparedChapter, chunk_files: list[Path], output: Path
    ) -> tuple[int, list[Segment]]:
        rate = self.options.sample_rate
        segments: list[Segment] = []
        samples = 0
        with wave.open(str(output), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            for chunk, path in zip(prepared.chunks, chunk_files, strict=True):
                with wave.open(str(path), "rb") as part:
                    if (part.getnchannels(), part.getsampwidth(), part.getframerate()) != (
                        1,
                        2,
                        rate,
                    ):
                        raise FFmpegError(f"unexpected WAV format in {path.name}")
                    frames = part.readframes(part.getnframes())
                n = len(frames) // 2
                out.writeframes(frames)
                segments.append(
                    Segment(
                        kind=chunk.kind,
                        char_start=chunk.start,
                        char_end=chunk.end,
                        start_ms=round(samples * 1000 / rate),
                        end_ms=round((samples + n) * 1000 / rate),
                    )
                )
                samples += n
        return samples, segments

    async def _encode_chapter(self, index: int, stem: str) -> None:
        wav = self.work_dir / f"{stem}.wav"
        flac = self.work_dir / f"{stem}.flac"
        mp3 = self.work_dir / f"{stem}.mp3"
        rate = str(self.options.sample_rate)
        filters = (
            ["-af", "loudnorm=I=-18:TP=-1.5:LRA=11"] if self.options.normalize_loudness else []
        )
        tmp_flac = flac.with_name(flac.stem + ".tmp.flac")
        await self.ffmpeg.run("-i", str(wav), *filters, "-ar", rate, "-ac", "1", str(tmp_flac))
        os.replace(tmp_flac, flac)
        wav.unlink()

        chapter = self.plan[index].chapter
        book = self.book
        tags = {
            "title": chapter.title or f"Chapter {index + 1}",
            "album": book.title,
            "artist": book.author,
            "album_artist": book.author,
            "composer": book.narrator(self.voice),
            "genre": "Audiobook",
            "track": f"{index + 1}/{len(self.plan)}",
        }
        if book.language:
            tags["language"] = book.language
        args = ["-i", str(flac)]
        if book.cover is not None:
            args += ["-i", str(book.cover), "-map", "0:a", "-map", "1:v", "-c:v", "copy"]
            args += ["-disposition:v:0", "attached_pic", "-metadata:s:v", "comment=Cover (front)"]
        args += ["-c:a", "libmp3lame", "-b:a", self.options.mp3_bitrate, "-id3v2_version", "3"]
        for key, value in tags.items():
            if value:
                args += ["-metadata", f"{key}={value}"]
        tmp_mp3 = mp3.with_name(mp3.stem + ".tmp.mp3")
        await self.ffmpeg.run(*args, "-f", "mp3", str(tmp_mp3))
        os.replace(tmp_mp3, mp3)

    async def generate_all(self, *, progress: ProgressCallback | None = None) -> None:
        for index in range(len(self.plan)):
            await self.generate_chapter(index, progress=progress)

    # -- the book -------------------------------------------------------------------------

    async def assemble(
        self, *, progress: ProgressCallback | None = None, m4b_name: str = "book.m4b"
    ) -> BookResult:
        """Build the M4B and ``alignment.json`` from finished chapters. Every chapter must be
        done first."""
        results: list[ChapterResult] = []
        for prepared in self.plan:
            result = self._load_done(prepared.index)
            if result is None:
                raise RuntimeError(f"chapter {prepared.index + 1} has not been generated yet")
            results.append(result)
        audible = [r for r in results if not r.is_empty]
        if not audible:
            raise ValueError("the book has no text to read aloud")
        count = len(self.plan)
        await _notify(
            progress,
            Progress("assembling", None, count, 0, 0, self.characters_total, self.characters_total),
        )

        starts: dict[int, int] = {}
        position = 0
        lines = [";FFMETADATA1\n"]
        book = self.book
        for key, value in (
            ("title", book.title),
            ("album", book.title),
            ("artist", book.author),
            ("album_artist", book.author),
            ("composer", book.narrator(self.voice)),
            ("genre", "Audiobook"),
            ("comment", f"Generated by EchoBook with {self.voice.model}, voice {self.voice.voice}"),
        ):
            if value:
                lines.append(f"{key}={_ffmetadata_escape(value)}\n")
        for r in audible:
            start = round(position * 1000 / r.sample_rate)
            end = round((position + r.samples) * 1000 / r.sample_rate)
            starts[r.index] = start
            title = r.title or f"Chapter {r.index + 1}"
            lines.append(
                f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\n"
                f"title={_ffmetadata_escape(title)}\n"
            )
            position += r.samples
        meta = self.work_dir / "book.ffmetadata"
        meta.write_text("".join(lines), "utf-8")
        concat = self.work_dir / "book.concat"
        concat.write_text(
            "ffconcat version 1.0\n"
            + "".join(_concat_line(self.work_dir / str(r.flac)) for r in audible),
            "utf-8",
        )

        m4b = self.work_dir / m4b_name
        args = ["-f", "concat", "-safe", "0", "-i", str(concat), "-i", str(meta)]
        if book.cover is not None:
            args += ["-i", str(book.cover)]
        args += ["-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        if book.cover is not None:
            args += ["-map", "2:v", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
        args += ["-c:a", "aac", "-b:a", self.options.m4b_bitrate, "-ac", "1"]
        args += ["-movflags", "+faststart"]
        tmp = m4b.with_name(m4b.stem + ".tmp.m4b")
        await self.ffmpeg.run(*args, "-f", "ipod", str(tmp))
        os.replace(tmp, m4b)

        duration_ms = round(position * 1000 / self.options.sample_rate)
        alignment = {
            "version": ALIGNMENT_VERSION,
            "generator": GENERATOR,
            "model": self.voice.model,
            "voice": self.voice.voice,
            "speed": self.voice.speed,
            "narrator": book.narrator(self.voice),
            "m4b": m4b.name,
            "duration_ms": duration_ms,
            "chapters": [
                {
                    "index": r.index,
                    "title": r.title,
                    "href": r.href,
                    "text_sha256": r.text_sha256,
                    "text_length": r.text_length,
                    "mp3": r.mp3,
                    "m4b_start_ms": starts.get(r.index),
                    "duration_ms": r.duration_ms,
                    "segments": [asdict(s) for s in r.segments],
                }
                for r in results
            ],
        }
        alignment_path = self.work_dir / ALIGNMENT_FILE
        _write_atomic(
            alignment_path, json.dumps(alignment, ensure_ascii=False, indent=1).encode("utf-8")
        )
        meta.unlink()
        concat.unlink()
        await _notify(
            progress,
            Progress("done", None, count, 0, 0, self.characters_total, self.characters_total),
        )
        return BookResult(
            m4b=m4b,
            alignment=alignment_path,
            chapters=tuple(results),
            duration_ms=duration_ms,
        )
