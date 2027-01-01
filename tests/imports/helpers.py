"""Shared pieces for the import tests. respx intercepts every request; none reach the network."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from echobook_server.catalogs import CatalogHttp
from echobook_server.imports import source_http

from ..catalogs.helpers import Sleeps

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fixture_json(name: str) -> Any:
    return json.loads(fixture(name))


def make_http(**options: Any) -> CatalogHttp:
    """A source client that never really sleeps (retries and backoff are recorded instead)."""
    sleeps = Sleeps()
    options.setdefault("backoff", 0.01)
    return source_http(sleep=sleeps, clock=sleeps.clock, **options)


async def collect[T](items: AsyncIterator[T]) -> list[T]:
    return [item async for item in items]


def run[T](make: Callable[[], Awaitable[T]]) -> T:
    return asyncio.run(make())  # type: ignore[arg-type]


class Sink:
    """A download writer that keeps what it receives."""

    def __init__(self) -> None:
        self.data = bytearray()

    async def __call__(self, chunk: bytes) -> None:
        self.data.extend(chunk)
