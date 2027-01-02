"""Test doubles: ``FakeSpeechClient`` (no network, records every request) and ``FakeFFmpeg``
(no ffmpeg needed)."""

from __future__ import annotations

import hashlib
import wave
from collections.abc import Callable
from pathlib import Path

from echobook_server.tts.client import SpeechRequest
from echobook_server.tts.ffmpeg import FFmpeg


class FakeSpeechClient:
    """Returns ``audio`` (bytes, or a function of the request) for every request."""

    def __init__(
        self,
        audio: bytes | Callable[[SpeechRequest], bytes],
        *,
        voices: list[str] | None = None,
    ) -> None:
        self._audio = audio
        self._voices = voices
        self.requests: list[SpeechRequest] = []

    async def synthesize(self, request: SpeechRequest) -> bytes:
        self.requests.append(request)
        return self._audio(request) if callable(self._audio) else self._audio

    async def list_voices(self) -> list[str] | None:
        return self._voices


class FakeFFmpeg(FFmpeg):
    """Stands in for ffmpeg without running it: every provider response decodes to
    ``seconds_per_kib`` of silence per KiB (at least ``min_seconds``), and encodes copy their
    input. Records every ``run`` call's arguments."""

    seconds_per_kib: float
    min_seconds: float
    runs: list[list[str]]

    def __init__(self, seconds_per_kib: float = 1.0, min_seconds: float = 0.2) -> None:
        super().__init__(ffmpeg="fake-ffmpeg", ffprobe="fake-ffprobe")
        object.__setattr__(self, "seconds_per_kib", seconds_per_kib)
        object.__setattr__(self, "min_seconds", min_seconds)
        object.__setattr__(self, "runs", [])

    async def decode_to_wav(self, audio: bytes, output: Path, *, sample_rate: int) -> None:
        seconds = max(self.min_seconds, len(audio) / 1024 * self.seconds_per_kib)
        with wave.open(str(output), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(sample_rate)
            out.writeframes(b"\x00\x00" * round(seconds * sample_rate))

    async def run(self, *args: str, stdin: bytes | None = None) -> bytes:
        self.runs.append(list(args))
        inputs = [Path(args[i + 1]) for i, a in enumerate(args[:-1]) if a == "-i"]
        data = b"".join(p.read_bytes() for p in inputs if p.is_file())
        Path(args[-1]).write_bytes(b"FAKE" + hashlib.sha256(data).digest() + data[:64])
        return b""
