"""The OpenAI-compatible speech client against a fake server (respx)."""

import asyncio
import json
import logging

import httpx
import pytest
import respx

from echobook_server.tts import OpenAISpeechClient, SpeechRequest, TTSRequestError

BASE = "http://tts.test/v1"
KEY = "sk-test-secret-key"
REQUEST = SpeechRequest(model="tts-1", voice="alloy", input="Hello.", speed=1.25)


def _client(**kwargs: object) -> tuple[OpenAISpeechClient, list[float]]:
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    return OpenAISpeechClient(BASE, KEY, sleep=sleep, **kwargs), sleeps  # type: ignore[arg-type]


def _audio() -> httpx.Response:
    return httpx.Response(200, content=b"ID3fake", headers={"content-type": "audio/mpeg"})


@respx.mock
def test_sends_openai_request_with_key() -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(return_value=_audio())
    client, _ = _client()
    assert asyncio.run(client.synthesize(REQUEST)) == b"ID3fake"
    sent = route.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(sent.content) == {
        "model": "tts-1",
        "voice": "alloy",
        "input": "Hello.",
        "response_format": "mp3",
        "speed": 1.25,
    }
    assert KEY not in repr(client)


@respx.mock
def test_no_key_sends_no_authorization() -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(return_value=_audio())
    asyncio.run(OpenAISpeechClient(BASE + "/").synthesize(REQUEST))
    assert "authorization" not in route.calls.last.request.headers


@respx.mock
def test_retries_429_and_5xx_with_backoff(caplog: pytest.LogCaptureFixture) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "7"}),
            httpx.Response(503),
            httpx.ConnectError("refused"),
            _audio(),
        ]
    )
    client, sleeps = _client(backoff_base=1.0)
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(client.synthesize(REQUEST)) == b"ID3fake"
    assert route.call_count == 4
    assert sleeps[0] == 7.0  # Retry-After wins
    assert 1.0 <= sleeps[1] <= 2.0 and 2.0 <= sleeps[2] <= 4.0  # exponential with jitter
    assert KEY not in caplog.text


@respx.mock
def test_gives_up_after_max_retries() -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(500, text="boom"))
    client, sleeps = _client(max_retries=2)
    with pytest.raises(TTSRequestError) as info:
        asyncio.run(client.synthesize(REQUEST))
    assert route.call_count == 3 and len(sleeps) == 2
    assert info.value.status == 500 and "boom" in str(info.value)
    assert KEY not in str(info.value)


@respx.mock
def test_client_errors_are_not_retried() -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(400, json={"error": {"message": "bad voice"}})
    )
    client, _ = _client()
    with pytest.raises(TTSRequestError, match="bad voice"):
        asyncio.run(client.synthesize(REQUEST))
    assert route.call_count == 1


@respx.mock
def test_json_instead_of_audio_is_an_error() -> None:
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, json={"ok": True}))
    client, _ = _client()
    with pytest.raises(TTSRequestError, match="no audio"):
        asyncio.run(client.synthesize(REQUEST))


@respx.mock
def test_concurrency_limit() -> None:
    active = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return _audio()

    respx.post(f"{BASE}/audio/speech").mock(side_effect=handler)
    client, _ = _client(max_concurrency=2)

    async def many() -> None:
        await asyncio.gather(*(client.synthesize(REQUEST) for _ in range(8)))

    asyncio.run(many())
    assert peak == 2


@respx.mock
def test_list_voices_when_offered() -> None:
    respx.get(f"{BASE}/audio/voices").mock(
        return_value=httpx.Response(200, json={"voices": ["af_bella", {"id": "am_adam"}]})
    )
    client, _ = _client()
    assert asyncio.run(client.list_voices()) == ["af_bella", "am_adam"]


@respx.mock
def test_list_voices_when_not_offered() -> None:
    respx.get(f"{BASE}/audio/voices").mock(return_value=httpx.Response(404))
    client, _ = _client()
    assert asyncio.run(client.list_voices()) is None
