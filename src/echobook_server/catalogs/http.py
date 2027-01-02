"""The HTTP client every catalog shares.

It is polite and defensive: a descriptive User-Agent with no personal data, one request at a time
per host with a minimum gap between them, retries with exponential backoff on 429 and 5xx
(honouring `Retry-After`), a cap on response sizes, and only http(s) URLs, checked again on every
redirect. Responses to GET requests can be kept in a caller-supplied cache.
"""

import asyncio
import email.utils
import hashlib
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx

from .. import __version__
from ..netguard import BlockedAddress, guarded_client
from .models import CatalogError, RateLimited, ResponseTooLarge, UnsafeURL

USER_AGENT = f"EchoBook/{__version__} (+https://github.com/Sepiidae/echobook)"
DEFAULT_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_DEADLINE = 300.0  # a whole API request or page
DEFAULT_DOWNLOAD_DEADLINE = 4 * 3600.0  # a whole file
MAX_REDIRECTS = 5
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class ResponseCache(Protocol):
    """Where fetched catalog pages are kept. Implement it over Redis, the database or files."""

    async def get(self, key: str) -> bytes | None: ...

    async def set(self, key: str, value: bytes, ttl: float) -> None: ...


class MemoryCache:
    """A small in-process cache: time-limited entries, oldest dropped first when full."""

    def __init__(self, max_entries: int = 256, clock: Callable[[], float] = time.monotonic) -> None:
        self._entries: dict[str, tuple[float, bytes]] = {}
        self._max_entries = max_entries
        self._clock = clock

    async def get(self, key: str) -> bytes | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires, value = entry
        if self._clock() >= expires:
            del self._entries[key]
            return None
        return value

    async def set(self, key: str, value: bytes, ttl: float) -> None:
        self._entries.pop(key, None)
        while len(self._entries) >= self._max_entries:
            del self._entries[next(iter(self._entries))]
        self._entries[key] = (self._clock() + ttl, value)


@dataclass(frozen=True, slots=True)
class Fetched:
    url: str
    """The final URL, after redirects."""
    status: int
    content_type: str
    body: bytes


def check_url(
    url: str | httpx.URL, allowed_hosts: Iterable[str] | None = None, *, exact: bool = False
) -> httpx.URL:
    """Accept only absolute http(s) URLs without credentials, optionally on listed hosts.

    A listed host also allows its subdomains (`archive.org` allows `ia800.us.archive.org`),
    unless `exact`: then only the host itself (an import source's own server).
    """
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError) as exc:
        raise UnsafeURL(f"not a valid URL: {url!r}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise UnsafeURL(f"only http(s) URLs are followed: {url!r}")
    if parsed.userinfo:
        raise UnsafeURL("URLs with embedded credentials are refused")
    if allowed_hosts is not None:
        host = parsed.host.lower()
        if not any(host == h or (not exact and host.endswith("." + h)) for h in allowed_hosts):
            raise UnsafeURL(f"host {host!r} is not one this catalog downloads from")
    return parsed


def _retry_after(value: str | None, now: datetime | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


class CatalogHttp:
    """Shared by all catalogs of one server process (so per-host limits hold across them)."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        cache: ResponseCache | None = None,
        min_interval: float = 1.0,
        host_intervals: Mapping[str, float] | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        max_attempts: int = 4,
        backoff: float = 1.0,
        max_retry_after: float = 60.0,
        timeout: float = 30.0,
        deadline: float = DEFAULT_DEADLINE,
        download_deadline: float = DEFAULT_DOWNLOAD_DEADLINE,
        allow_private: bool = True,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Connections only to addresses the policy allows (netguard), checked at connect time.
        self._client = client or guarded_client(allow_private, timeout=timeout)
        # Whole-request limits, retries and reading included, so a server that drips bytes
        # can't hold a worker: `timeout` alone only bounds each read.
        self.deadline = deadline
        self.download_deadline = download_deadline
        self._owns_client = client is None
        self.cache = cache
        self._min_interval = min_interval
        self._host_intervals = dict(host_intervals or {})
        self.max_response_bytes = max_response_bytes
        self._max_attempts = max(1, max_attempts)
        self._backoff = backoff
        self._max_retry_after = max_retry_after
        self._sleep = sleep
        self._clock = clock
        self._next_slot: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "CatalogHttp":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def _wait_turn(self, host: str) -> None:
        interval = self._host_intervals.get(host, self._min_interval)
        if interval <= 0:
            return
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = self._clock()
            wait = self._next_slot.get(host, 0.0) - now
            if wait > 0:
                await self._sleep(wait)
                now += wait
            self._next_slot[host] = now + interval

    @asynccontextmanager
    async def stream(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
        allowed_hosts: Iterable[str] | None = None,
        timeout: float | None = None,
        method: str = "GET",
        json: Any = None,
        data: Mapping[str, str] | None = None,
        private_headers: Iterable[str] = (),
        deadline: float | None = None,
        exact_hosts: bool = False,
    ) -> AsyncIterator[httpx.Response]:
        """Send a request (GET by default), following redirects and retrying; yield the open final
        response.

        `Authorization`, and any header named in `private_headers` (API keys), is sent only to the
        first request's host. A request other than GET is never redirected: it raises instead.
        Everything, including what the caller reads from the response, must finish within
        `deadline` seconds (default `self.deadline`), else CatalogError. With `exact_hosts`,
        redirects may not go to subdomains of the allowed hosts.
        """
        limit = self.deadline if deadline is None else deadline
        try:
            async with asyncio.timeout(limit):
                async with self._stream(
                    url,
                    params=params,
                    headers=headers,
                    allowed_hosts=allowed_hosts,
                    timeout=timeout,
                    method=method,
                    json=json,
                    data=data,
                    private_headers=private_headers,
                    exact_hosts=exact_hosts,
                ) as response:
                    yield response
        except TimeoutError:
            raise CatalogError(
                f"{httpx.URL(url).host}: took longer than {limit:g} seconds"
            ) from None

    @asynccontextmanager
    async def _stream(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None,
        headers: Mapping[str, str] | None,
        allowed_hosts: Iterable[str] | None,
        timeout: float | None,
        method: str,
        json: Any,
        data: Mapping[str, str] | None,
        private_headers: Iterable[str],
        exact_hosts: bool,
    ) -> AsyncIterator[httpx.Response]:
        hosts = None if allowed_hosts is None else tuple(h.lower() for h in allowed_hosts)
        target = check_url(url, hosts, exact=exact_hosts)
        if params:
            target = target.copy_merge_params(dict(params))
        first_host = target.host
        base_headers = {"User-Agent": USER_AGENT, **(headers or {})}
        private = {"authorization", *(name.lower() for name in private_headers)}
        redirects = 0
        attempt = 0
        while True:
            send_headers = dict(base_headers)
            if target.host != first_host:
                send_headers = {k: v for k, v in send_headers.items() if k.lower() not in private}
            await self._wait_turn(target.host)
            request = self._client.build_request(
                method,
                target,
                headers=send_headers,
                json=json,
                data=dict(data) if data is not None else None,
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
            try:
                response = await self._client.send(request, stream=True, follow_redirects=False)
            except BlockedAddress as exc:
                raise UnsafeURL(str(exc)) from None
            except httpx.TransportError as exc:
                attempt += 1
                if attempt >= self._max_attempts:
                    raise CatalogError(f"{target.host}: {type(exc).__name__}") from exc
                await self._sleep(self._delay(attempt, None))
                continue
            if response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                await response.aclose()
                if method != "GET":
                    raise CatalogError(f"{target.host}: a {method} request was redirected")
                redirects += 1
                if not location or redirects > MAX_REDIRECTS:
                    raise CatalogError(f"{target.host}: too many or empty redirects")
                target = check_url(target.join(location), hosts, exact=exact_hosts)
                continue
            if response.status_code in RETRY_STATUSES:
                wait = _retry_after(response.headers.get("Retry-After"))
                await response.aclose()
                attempt += 1
                if attempt >= self._max_attempts or (
                    wait is not None and wait > self._max_retry_after
                ):
                    if response.status_code == 429:
                        raise RateLimited(f"{target.host} is rate limiting us")
                    raise CatalogError(f"{target.host} answered {response.status_code}")
                await self._sleep(self._delay(attempt, wait))
                continue
            try:
                yield response
            finally:
                await response.aclose()
            return

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return retry_after
        return float(self._backoff * 2 ** (attempt - 1) + random.uniform(0, self._backoff))

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
        allowed_hosts: Iterable[str] | None = None,
        cache_ttl: float | None = None,
        max_bytes: int | None = None,
        ok_statuses: Iterable[int] = (200,),
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> Fetched:
        """Fetch a whole (capped) response. Statuses outside `ok_statuses` raise CatalogError.

        With `cache_ttl` and a cache, a 200 response is kept and served from the cache.
        """
        limit = max_bytes or self.max_response_bytes
        key = None
        if cache_ttl and self.cache is not None:
            key = _cache_key(url, params, headers)
            cached = await self.cache.get(key)
            if cached is not None:
                content_type, _, body = cached.partition(b"\n")
                return Fetched(url, 200, content_type.decode("latin-1"), body)
        async with self.stream(
            url,
            params=params,
            headers=headers,
            allowed_hosts=allowed_hosts,
            timeout=timeout,
            deadline=deadline,
        ) as response:
            if response.status_code not in set(ok_statuses):
                raise CatalogError(f"{response.url.host} answered {response.status_code}")
            body = await read_capped(response, limit)
            fetched = Fetched(
                str(response.url),
                response.status_code,
                response.headers.get("Content-Type", ""),
                body,
            )
        if key is not None and cache_ttl and fetched.status == 200 and self.cache is not None:
            header = fetched.content_type.encode("latin-1", "replace").replace(b"\n", b" ")
            await self.cache.set(key, header + b"\n" + fetched.body, cache_ttl)
        return fetched


def _cache_key(
    url: str, params: Mapping[str, str | int] | None, headers: Mapping[str, str] | None
) -> str:
    target = httpx.URL(url)
    if params:
        target = target.copy_merge_params(dict(params))
    key = f"catalog:{target}"
    vary = "|".join(f"{k.lower()}={v}" for k, v in sorted((headers or {}).items()))
    if vary:
        # Never put credentials in a key: a digest keeps patrons' pages apart all the same.
        key += "#" + hashlib.sha256(vary.encode()).hexdigest()[:16]
    return key


def declared_length(response: httpx.Response) -> int | None:
    value = response.headers.get("Content-Length")
    if value is None or not value.strip().isdigit():
        return None
    return int(value)


async def read_capped(response: httpx.Response, limit: int) -> bytes:
    declared = declared_length(response)
    if declared is not None and declared > limit:
        raise ResponseTooLarge(f"{response.url.host}: {declared} bytes is over {limit}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            raise ResponseTooLarge(f"{response.url.host}: response is over {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
