"""ffmpeg and ffprobe, run as external programs.

EchoBook doesn't bundle ffmpeg or link to it: the admin installs it (the Docker image and the
packages don't include it yet) and the engine finds it on ``PATH`` or at a configured path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


class FFmpegNotFoundError(RuntimeError):
    """ffmpeg or ffprobe isn't installed where we looked."""


class FFmpegError(RuntimeError):
    """ffmpeg ran but failed."""


def _find(name: str, configured: str | Path | None) -> str:
    if configured:
        path = Path(configured)
        found = shutil.which(str(path)) if not path.is_file() else str(path)
        if found:
            return found
        raise FFmpegNotFoundError(
            f"{name} was not found at the configured path {str(configured)!r}. Install ffmpeg "
            f"(it includes {name}) or correct ECHOBOOK_{name.upper()}_PATH."
        )
    found = shutil.which(name)
    if found:
        return found
    raise FFmpegNotFoundError(
        f"{name} is needed to make audiobooks but is not installed (not found on PATH). Install "
        f"ffmpeg (for example `apt install ffmpeg`, `brew install ffmpeg` or `winget install "
        f"ffmpeg`), or set ECHOBOOK_{name.upper()}_PATH to where it is."
    )


@dataclass(frozen=True)
class FFmpeg:
    ffmpeg: str
    ffprobe: str

    @classmethod
    def locate(
        cls, ffmpeg_path: str | Path | None = None, ffprobe_path: str | Path | None = None
    ) -> FFmpeg:
        """Find both programs, or raise ``FFmpegNotFoundError`` saying how to install them.
        Without an explicit ffprobe path, look next to ffmpeg first."""
        ffmpeg = _find("ffmpeg", ffmpeg_path)
        if not ffprobe_path:
            sibling = Path(ffmpeg).with_name(Path(ffmpeg).name.replace("ffmpeg", "ffprobe"))
            if sibling.is_file():
                ffprobe_path = sibling
        return cls(ffmpeg=ffmpeg, ffprobe=_find("ffprobe", ffprobe_path))

    async def _run(self, program: str, args: Sequence[str], stdin: bytes | None = None) -> bytes:
        process = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await process.communicate(stdin)
        if process.returncode != 0:
            tail = err.decode("utf-8", "replace").strip().splitlines()[-5:]
            raise FFmpegError(
                f"{Path(program).name} exited with {process.returncode}: " + " | ".join(tail)
            )
        return out

    async def run(self, *args: str, stdin: bytes | None = None) -> bytes:
        return await self._run(
            self.ffmpeg, ["-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args], stdin
        )

    async def probe(self, path: Path) -> dict[str, object]:
        out = await self._run(
            self.ffprobe,
            [
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                "-show_chapters",
                str(path),
            ],
        )
        data: dict[str, object] = json.loads(out)
        return data

    async def duration_ms(self, path: Path) -> int:
        info = await self.probe(path)
        fmt = info.get("format")
        if not isinstance(fmt, dict) or "duration" not in fmt:
            raise FFmpegError(f"ffprobe found no duration in {path.name}")
        return round(float(fmt["duration"]) * 1000)

    async def decode_to_wav(self, audio: bytes, output: Path, *, sample_rate: int) -> None:
        """Decode any audio (MP3 from the provider) to mono 16-bit PCM WAV."""
        await self.run(
            "-i",
            "pipe:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-c:a",
            "pcm_s16le",
            "-f",
            "wav",
            str(output),
            stdin=audio,
        )
