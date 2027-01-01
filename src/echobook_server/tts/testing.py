"""Test double for ``SpeechClient``: no network, records every request."""

from __future__ import annotations

from collections.abc import Callable

from echobook_server.tts.client import SpeechRequest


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
