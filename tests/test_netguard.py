"""The outbound address policy (netguard), the whole-request deadlines and exact-host redirects
of the shared HTTP client. No test reaches the network: resolvers and backends are fakes."""

import asyncio
import ipaddress
from collections.abc import AsyncIterator
from typing import Any

import httpcore
import httpx
import pytest
import respx

from echobook_server.catalogs import CatalogHttp
from echobook_server.catalogs.download import download
from echobook_server.catalogs.models import CatalogError, UnsafeURL
from echobook_server.imports import Secret, SourceHttp, source_http
from echobook_server.imports.models import SourceUnavailable
from echobook_server.imports.models import UnsafeURL as SourceUnsafeURL
from echobook_server.netguard import (
    AddressGuard,
    BlockedAddress,
    GuardedBackend,
    GuardedTransport,
    refusal,
)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "127.9.9.9",
        "::1",
        "169.254.169.254",
        "fe80::1",
        "fd00:ec2::254",
        "0.0.0.0",
        "0.1.2.3",
        "::",
        "224.0.0.1",
        "ff02::1",
        "255.255.255.255",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
    ],
)
def test_never_reachable(address: str) -> None:
    ip = ipaddress.ip_address(address)
    assert refusal(ip, allow_private=True) is not None
    assert refusal(ip, allow_private=False) is not None


@pytest.mark.parametrize(
    "address", ["10.0.0.5", "172.16.3.4", "192.168.1.20", "100.64.0.1", "fd12:3456::1"]
)
def test_private_networks_follow_the_setting(address: str) -> None:
    ip = ipaddress.ip_address(address)
    assert refusal(ip, allow_private=True) is None
    assert "private" in (refusal(ip, allow_private=False) or "")


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:4700::1111"])
def test_public_addresses_are_fine(address: str) -> None:
    assert refusal(ipaddress.ip_address(address), allow_private=False) is None


def resolver(*answers: str) -> Any:
    async def resolve(host: str, port: int) -> list[str]:
        return list(answers)

    return resolve


def test_a_name_with_any_internal_address_is_refused() -> None:
    guard = AddressGuard(True, resolver("93.184.215.14", "127.0.0.1"))
    with pytest.raises(BlockedAddress, match="loopback"):
        asyncio.run(guard.addresses("rebind.example", 80))
    assert asyncio.run(AddressGuard(True, resolver("10.1.1.1")).addresses("nas.lan", 80)) == [
        "10.1.1.1"
    ]
    with pytest.raises(BlockedAddress):
        asyncio.run(AddressGuard(True, resolver()).addresses("nothing.example", 80))


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        raise httpcore.ReadError("fake")

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.log.append(("write", buffer.split(b"\r\n", 2)[:2]))

    async def aclose(self) -> None:
        pass

    async def start_tls(
        self, ssl_context: Any, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.AsyncNetworkStream:
        self.log.append(("tls", server_hostname))
        raise httpcore.ConnectError("fake tls stops here")


class FakeBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.log: list[Any] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.log.append(("connect", host, port))
        return FakeStream(self.log)


def test_connections_go_to_the_checked_address_with_the_name_kept_for_tls() -> None:
    inner = FakeBackend()
    transport = GuardedTransport(AddressGuard(True, resolver("192.168.1.20")), inner)

    async def go() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get("https://abs.example/api/me")
            with pytest.raises(httpx.ReadError):
                await client.get("http://abs.example:8080/status")

    asyncio.run(go())
    assert inner.log[0] == ("connect", "192.168.1.20", 443)
    # TLS verifies and sends SNI for the name in the URL, not the address connected to.
    assert inner.log[1] == ("tls", "abs.example")
    assert inner.log[2] == ("connect", "192.168.1.20", 8080)
    assert inner.log[3][1][1] == b"Host: abs.example:8080"


def test_a_blocked_host_is_never_connected_to() -> None:
    inner = FakeBackend()
    backend = GuardedBackend(AddressGuard(True, resolver("169.254.169.254")), inner)
    with pytest.raises(BlockedAddress):
        asyncio.run(backend.connect_tcp("metadata.example", 80))
    assert inner.log == []


def test_the_shared_clients_refuse_loopback_before_connecting() -> None:
    async def go() -> None:
        async with CatalogHttp(min_interval=0) as http:
            with pytest.raises(UnsafeURL, match="loopback"):
                await http.get("http://127.0.0.1:9/")
        async with source_http() as http:
            source = SourceHttp(http, "http://127.0.0.1:9")
            with pytest.raises(SourceUnsafeURL, match="loopback"):
                await source.get_json("/api/me")

    asyncio.run(go())


def _slow_client(chunks: int, pause: float) -> httpx.AsyncClient:
    class Drip(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(chunks):
                await asyncio.sleep(pause)
                yield b"x"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Drip(), headers={"Content-Type": "application/json"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_a_dripping_response_hits_the_whole_request_deadline() -> None:
    async def go() -> None:
        http = CatalogHttp(client=_slow_client(1000, 0.01), min_interval=0, deadline=0.2)
        with pytest.raises(CatalogError, match="took longer"):
            await http.get("https://catalog.example/slow")
        source = SourceHttp(
            CatalogHttp(client=_slow_client(1000, 0.01), min_interval=0, deadline=0.2),
            "https://abs.example",
            headers={"Authorization": Secret("Bearer t")},
        )
        with pytest.raises(SourceUnavailable, match="took longer"):
            await source.get_json("/api/me")

    asyncio.run(go())


def test_a_dripping_download_hits_the_download_deadline() -> None:
    async def go() -> None:
        http = CatalogHttp(client=_slow_client(1000, 0.01), min_interval=0, download_deadline=0.2)
        got = bytearray()

        async def write(chunk: bytes) -> None:
            got.extend(chunk)

        with pytest.raises(CatalogError, match="took longer"):
            await download(http, "https://catalog.example/big.epub", write, max_bytes=10**6)
        assert 0 < len(got) < 1000

    asyncio.run(go())


@respx.mock
def test_import_redirects_stay_on_the_exact_host() -> None:
    respx.get("https://abs.example/api/me").respond(
        302, headers={"Location": "https://evil.abs.example/api/me"}
    )

    async def go() -> None:
        async with source_http() as http:
            source = SourceHttp(http, "https://abs.example")
            with pytest.raises(SourceUnsafeURL):
                await source.get_json("/api/me")
            with pytest.raises(SourceUnsafeURL):
                source.url("https://cdn.abs.example/file")

    asyncio.run(go())
