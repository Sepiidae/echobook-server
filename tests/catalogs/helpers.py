"""Shared pieces for the catalog tests. respx intercepts every request; none reach the network."""

from pathlib import Path
from typing import Any

from echobook_server.catalogs import CatalogHttp
from echobook_server.catalogs.http import ResponseCache

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class Sleeps:
    """Records waits instead of sleeping, and moves a fake clock forward by them."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self.now = 0.0

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


def make_http(
    sleeps: Sleeps | None = None,
    *,
    min_interval: float = 0.0,
    cache: ResponseCache | None = None,
    **options: Any,
) -> CatalogHttp:
    sleeps = sleeps or Sleeps()
    return CatalogHttp(
        min_interval=min_interval,
        cache=cache,
        sleep=sleeps,
        clock=sleeps.clock,
        backoff=0.5,
        **options,
    )
