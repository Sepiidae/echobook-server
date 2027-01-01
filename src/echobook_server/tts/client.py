"""Client for OpenAI-compatible speech endpoints (``POST {base_url}/audio/speech``).

Works with hosted services and self-hosted servers such as Kokoro-FastAPI or OpenedAI-Speech.
``base_url`` includes the API version, as in OpenAI's SDKs: ``https://api.openai.com/v1``.

The API key is optional and handed in already decrypted. It is sent only in the
``Authorization`` header and is never logged, put in an exception or shown in ``repr``.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import SecretStr

logger = logging.getLogger(__name__)

RETRY_STATUSES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})


class TTSError(Exception):
    """Synthesis failed."""


class TTSRequestError(TTSError):
    """The provider answered with an error that retrying won't fix, or retries ran out."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SpeechRequest:
    model: str
    voice: str
    input: str
    speed: float = 1.0
    response_format: str = "mp3"


class SpeechClient(Protocol):
    """What the engine needs from a provider. ``OpenAISpeechClient`` talks HTTP; tests can use
    ``echobook_server.tts.testing.FakeSpeechClient``."""

    async def synthesize(self, request: SpeechRequest) -> bytes: ...

    async def list_voices(self) -> list[str] | None: ...


def _short(text: str, limit: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


class OpenAISpeechClient:
    """HTTP client with a concurrency limit, timeouts and retries with exponential backoff (and
    ``Retry-After``) on 429, 5xx and network errors."""

    def __init__(
        self,
        base_url: str,
        api_key: str | SecretStr | None = None,
        *,
        timeout: float = 120.0,
        max_retries: int = 5,
        backoff_base: float = 1.0,
        backoff_max: float = 60.0,
        max_concurrency: int = 2,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self.base_url = base_url.rstrip("/")
        self._api_key = (
            api_key if isinstance(api_key, SecretStr) or api_key is None else (SecretStr(api_key))
        )
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))
        self._sleep = sleep

    def __repr__(self) -> str:
        key = "set" if self._api_key else "none"
        return f"OpenAISpeechClient(base_url={self.base_url!r}, api_key=<{key}>)"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def __aenter__(self) -> OpenAISpeechClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _headers(self) -> dict[str, str]:
        if self._api_key and self._api_key.get_secret_value():
            return {"Authorization": f"Bearer {self._api_key.get_secret_value()}"}
        return {}

    def _delay(self, attempt: int, response: httpx.Response | None) -> float:
        if response is not None:
            retry_after = response.headers.get("retry-after", "")
            try:
                return min(max(float(retry_after), 0.0), self.backoff_max)
            except ValueError:
                pass
        delay = self.backoff_base * (2**attempt)
        return min(delay * (0.5 + random.random() / 2), self.backoff_max)

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            response: httpx.Response | None = None
            try:
                async with self._semaphore:
                    response = await self._http.request(
                        method, url, headers=self._headers(), **kwargs
                    )
                if response.status_code not in RETRY_STATUSES:
                    return response
                problem = f"HTTP {response.status_code}"
            except httpx.TransportError as exc:
                problem = type(exc).__name__
            if attempt >= self.max_retries:
                status = response.status_code if response is not None else None
                detail = _short(response.text) if response is not None else ""
                raise TTSRequestError(
                    f"{method} {path} failed after {attempt + 1} attempts: "
                    f"{problem} {detail}".strip(),
                    status=status,
                )
            delay = self._delay(attempt, response)
            logger.warning("%s %s: %s; retrying in %.1fs", method, path, problem, delay)
            await self._sleep(delay)
            attempt += 1

    async def synthesize(self, request: SpeechRequest) -> bytes:
        body = {
            "model": request.model,
            "voice": request.voice,
            "input": request.input,
            "response_format": request.response_format,
            "speed": request.speed,
        }
        response = await self._send("POST", "/audio/speech", json=body)
        if response.status_code != 200:
            raise TTSRequestError(
                f"speech request failed: HTTP {response.status_code} {_short(response.text)}",
                status=response.status_code,
            )
        content_type = response.headers.get("content-type", "")
        if content_type.startswith(("application/json", "text/")) or not response.content:
            raise TTSRequestError(
                f"speech request returned no audio ({content_type or 'empty'}): "
                f"{_short(response.text)}",
                status=response.status_code,
            )
        return response.content

    async def list_voices(self) -> list[str] | None:
        """Voices the provider offers, or ``None`` when it has no voice list (OpenAI itself
        doesn't; Kokoro-FastAPI serves ``GET /audio/voices``)."""
        try:
            response = await self._send("GET", "/audio/voices")
        except TTSRequestError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return _parse_voices(data)


def _parse_voices(data: object) -> list[str] | None:
    if isinstance(data, dict):
        data = data.get("voices", data.get("data"))
    if not isinstance(data, list):
        return None
    voices: list[str] = []
    for item in data:
        if isinstance(item, str):
            voices.append(item)
        elif isinstance(item, dict):
            name = item.get("id") or item.get("voice_id") or item.get("name")
            if isinstance(name, str):
                voices.append(name)
    return voices
