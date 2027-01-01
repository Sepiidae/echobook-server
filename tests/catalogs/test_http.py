import asyncio
import re

import httpx
import pytest
import respx

from echobook_server.catalogs import (
    USER_AGENT,
    CatalogError,
    MemoryCache,
    RateLimited,
    ResponseTooLarge,
    UnsafeURL,
)
from echobook_server.catalogs.http import _retry_after, check_url

from .helpers import Sleeps, make_http

URL = "https://catalog.example/feed"


def test_user_agent_names_the_project_and_nothing_personal() -> None:
    assert re.fullmatch(
        r"EchoBook/[0-9A-Za-z.+\-]+ \(\+https://github\.com/Sepiidae/echobook\)", USER_AGENT
    )


@respx.mock
def test_requests_carry_the_user_agent() -> None:
    route = respx.get(URL).respond(200, text="ok")

    async def scenario() -> None:
        async with make_http() as http:
            fetched = await http.get(URL)
        assert fetched.body == b"ok"

    asyncio.run(scenario())
    assert route.calls.last.request.headers["User-Agent"] == USER_AGENT


@respx.mock
def test_retries_5xx_with_backoff_then_succeeds() -> None:
    route = respx.get(URL)
    route.side_effect = [httpx.Response(503), httpx.Response(502), httpx.Response(200, text="ok")]
    sleeps = Sleeps()

    async def scenario() -> None:
        async with make_http(sleeps) as http:
            assert (await http.get(URL)).body == b"ok"

    asyncio.run(scenario())
    assert route.call_count == 3
    # 0.5 * 2**(n-1) plus up to 0.5 of jitter
    assert 0.5 <= sleeps.waits[0] <= 1.0
    assert 1.0 <= sleeps.waits[1] <= 1.5


@respx.mock
def test_honours_retry_after_on_429() -> None:
    route = respx.get(URL)
    route.side_effect = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    sleeps = Sleeps()

    async def scenario() -> None:
        async with make_http(sleeps) as http:
            await http.get(URL)

    asyncio.run(scenario())
    assert sleeps.waits == [7.0]


@respx.mock
def test_gives_up_when_rate_limited_for_too_long() -> None:
    route = respx.get(URL).respond(429, headers={"Retry-After": "3600"})

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(RateLimited):
                await http.get(URL)

    asyncio.run(scenario())
    assert route.call_count == 1


@respx.mock
def test_gives_up_after_max_attempts() -> None:
    route = respx.get(URL).respond(500)

    async def scenario() -> None:
        async with make_http(max_attempts=3) as http:
            with pytest.raises(CatalogError, match="500"):
                await http.get(URL)

    asyncio.run(scenario())
    assert route.call_count == 3


@respx.mock
def test_retries_transport_errors() -> None:
    route = respx.get(URL)
    route.side_effect = [httpx.ConnectError("boom"), httpx.Response(200, text="ok")]

    async def scenario() -> None:
        async with make_http() as http:
            assert (await http.get(URL)).body == b"ok"

    asyncio.run(scenario())


@respx.mock
def test_other_statuses_are_errors_not_retries() -> None:
    route = respx.get(URL).respond(403)

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(CatalogError, match="403"):
                await http.get(URL)

    asyncio.run(scenario())
    assert route.call_count == 1


@respx.mock
def test_requests_to_one_host_are_spaced_out() -> None:
    respx.get(URL).respond(200)
    respx.get("https://other.example/").respond(200)
    sleeps = Sleeps()

    async def scenario() -> None:
        async with make_http(sleeps, min_interval=1.0) as http:
            await http.get(URL)
            await http.get(URL)
            await http.get("https://other.example/")

    asyncio.run(scenario())
    assert sleeps.waits == [1.0]


@respx.mock
def test_declared_oversize_response_is_refused() -> None:
    respx.get(URL).respond(200, content=b"x" * 10, headers={"Content-Length": "999999"})

    async def scenario() -> None:
        async with make_http(max_response_bytes=100) as http:
            with pytest.raises(ResponseTooLarge):
                await http.get(URL)

    asyncio.run(scenario())


@respx.mock
def test_undeclared_oversize_response_is_cut_off() -> None:
    respx.get(URL).respond(200, stream=httpx.ByteStream(b"x" * 500))

    async def scenario() -> None:
        async with make_http(max_response_bytes=100) as http:
            with pytest.raises(ResponseTooLarge):
                await http.get(URL)
            await http.get(URL, max_bytes=1000)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "url",
    [
        "ftp://catalog.example/file",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "//catalog.example/feed",
        "https://user:secret@catalog.example/feed",
        "not a url",
    ],
)
def test_only_plain_http_urls_are_followed(url: str) -> None:
    with pytest.raises(UnsafeURL):
        check_url(url)


def test_allowed_hosts_include_subdomains_only() -> None:
    check_url("https://ia800.us.archive.org/x", ["archive.org"])
    with pytest.raises(UnsafeURL):
        check_url("https://notarchive.org/x", ["archive.org"])
    with pytest.raises(UnsafeURL):
        check_url("https://archive.org.evil.example/x", ["archive.org"])


@respx.mock
def test_redirects_are_checked_at_every_hop() -> None:
    respx.get(URL).respond(302, headers={"Location": "file:///etc/passwd"})
    respx.get("https://catalog.example/elsewhere").respond(
        301, headers={"Location": "https://evil.example/"}
    )

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(UnsafeURL):
                await http.get(URL)
            with pytest.raises(UnsafeURL):
                await http.get(
                    "https://catalog.example/elsewhere", allowed_hosts=["catalog.example"]
                )

    asyncio.run(scenario())


@respx.mock
def test_credentials_are_not_sent_to_another_host_after_a_redirect() -> None:
    respx.get(URL).respond(302, headers={"Location": "https://cdn.example/file"})
    cdn = respx.get("https://cdn.example/file").respond(200, text="ok")

    async def scenario() -> None:
        async with make_http() as http:
            await http.get(URL, headers={"Authorization": "Basic c2VjcmV0Og=="})

    asyncio.run(scenario())
    assert "Authorization" not in cdn.calls.last.request.headers


@respx.mock
def test_redirect_loops_stop() -> None:
    respx.get(URL).respond(302, headers={"Location": URL})

    async def scenario() -> None:
        async with make_http() as http:
            with pytest.raises(CatalogError, match="redirect"):
                await http.get(URL)

    asyncio.run(scenario())


@respx.mock
def test_cache_serves_repeat_requests() -> None:
    route = respx.get(URL).respond(200, text="feed", headers={"Content-Type": "application/xml"})

    async def scenario() -> None:
        async with make_http(cache=MemoryCache()) as http:
            first = await http.get(URL, cache_ttl=60)
            second = await http.get(URL, cache_ttl=60)
            assert second.body == first.body == b"feed"
            assert second.content_type == "application/xml"
            await http.get(URL)  # no ttl: not cached

    asyncio.run(scenario())
    assert route.call_count == 2


@respx.mock
def test_cache_keeps_credentialed_pages_apart_without_storing_credentials() -> None:
    respx.get(URL).respond(200, text="feed")
    cache = MemoryCache()

    async def scenario() -> None:
        async with make_http(cache=cache) as http:
            await http.get(URL, cache_ttl=60)
            await http.get(URL, headers={"Authorization": "Basic c2VjcmV0Og=="}, cache_ttl=60)

    asyncio.run(scenario())
    keys = list(cache._entries)
    assert len(keys) == 2
    assert not any("c2VjcmV0" in key for key in keys)


def test_memory_cache_expires_and_evicts() -> None:
    now = [0.0]
    cache = MemoryCache(max_entries=2, clock=lambda: now[0])

    async def scenario() -> None:
        await cache.set("a", b"1", ttl=10)
        await cache.set("b", b"2", ttl=10)
        await cache.set("c", b"3", ttl=10)
        assert await cache.get("a") is None
        assert await cache.get("b") == b"2"
        now[0] = 11
        assert await cache.get("c") is None

    asyncio.run(scenario())


def test_retry_after_accepts_seconds_and_dates() -> None:
    from datetime import UTC, datetime

    now = datetime(2027, 1, 1, tzinfo=UTC)
    assert _retry_after("12") == 12.0
    assert _retry_after("Fri, 01 Jan 2027 00:00:30 GMT", now) == 30.0
    assert _retry_after("soon") is None
    assert _retry_after(None) is None
