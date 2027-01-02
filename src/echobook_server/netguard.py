"""Which addresses the server may connect to when it fetches a URL someone else gave it (catalog
links, import connections), checked when the connection is made.

Policy (ARCHITECTURE.md §2.11, docs in imports/connections.py):

- Never: loopback (127.0.0.0/8, ::1), link-local (169.254.0.0/16, fe80::/10, which hold cloud
  metadata services), the cloud metadata address fd00:ec2::254, "this network" (0.0.0.0/8, ::),
  multicast and broadcast, and the same addresses reached through IPv4-mapped or NAT64 IPv6.
  Nothing a user types can reach the server itself or its cloud credentials.
- Private networks (RFC 1918, 100.64.0.0/10, IPv6 ULA fc00::/7) are allowed by default: the
  library servers people import from usually run beside EchoBook. Administrators can forbid them
  for imports with ECHOBOOK_IMPORT_ALLOW_PRIVATE=false.

The check runs at connect time: the host name is resolved, every address it resolves to is
checked, and the connection goes to the checked address, so DNS can't answer one thing to the
check and another to the connect (rebinding). TLS still verifies the certificate against, and
sends SNI for, the host name in the URL: httpcore starts TLS with the request's host, not with
the address connected to.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpcore
import httpx

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[list[str]]]

_NEVER = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "224.0.0.0/4",
        "240.0.0.0/4",  # reserved, and 255.255.255.255 broadcast
        "::/128",
        "::1/128",
        "fe80::/10",
        "ff00::/8",
        "fd00:ec2::254/128",
    )
)
_PRIVATE = tuple(
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class BlockedAddress(httpx.ConnectError):
    """The host resolves to an address the server won't connect to. The message names the host
    and the kind of address, never anything sensitive."""


def _embedded_v4(address: Address) -> ipaddress.IPv4Address | None:
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in _NAT64:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def refusal(address: Address, allow_private: bool) -> str | None:
    """Why the address is refused, or None if it is allowed."""
    inner = _embedded_v4(address)
    if inner is not None:
        return refusal(inner, allow_private)
    if any(address in net for net in _NEVER if net.version == address.version):
        return "a loopback, link-local or reserved address"
    if not allow_private and any(
        address in net for net in _PRIVATE if net.version == address.version
    ):
        return "a private network address, which this server doesn't allow"
    return None


class AddressGuard:
    def __init__(self, allow_private: bool = True, resolver: Resolver | None = None) -> None:
        self.allow_private = allow_private
        self._resolver = resolver or _system_resolve

    async def addresses(self, host: str, port: int) -> list[str]:
        """The host's addresses, all of them allowed, in resolver order. Raises BlockedAddress
        if any one is refused (a name that mixes a public and an internal address is refused
        whole), or if it resolves to nothing."""
        try:
            literal: Address | None = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            literal = None
        found = [str(literal)] if literal is not None else await self._resolver(host, port)
        if not found:
            raise BlockedAddress(f"{host} doesn't resolve to any address")
        for raw in found:
            why = refusal(ipaddress.ip_address(raw.split("%", 1)[0]), self.allow_private)
            if why is not None:
                raise BlockedAddress(f"{host} resolves to {why}")
        return found


async def _system_resolve(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror:
        raise BlockedAddress(f"{host} can't be resolved") from None
    seen: list[str] = []
    for *_, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in seen:
            seen.append(address)
    return seen


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Connects only to checked addresses, trying each in turn."""

    def __init__(self, guard: AddressGuard, inner: httpcore.AsyncNetworkBackend | None = None):
        self.guard = guard
        self.inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        last: Exception | None = None
        for address in await self.guard.addresses(host, port):
            try:
                return await self.inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise BlockedAddress("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


class GuardedTransport(httpx.AsyncHTTPTransport):
    """An httpx transport whose connections go through an AddressGuard. It ignores proxy
    settings from the environment: a proxy would connect on our behalf, unchecked."""

    def __init__(
        self,
        guard: AddressGuard,
        inner: httpcore.AsyncNetworkBackend | None = None,
        **options: Any,
    ) -> None:
        super().__init__(trust_env=False, **options)
        ssl_context = self._pool._ssl_context
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=GuardedBackend(guard, inner),
        )


def guarded_client(
    allow_private: bool = True, *, timeout: float = 30.0, resolver: Resolver | None = None
) -> httpx.AsyncClient:
    """An httpx client that only connects to addresses the policy allows."""
    return httpx.AsyncClient(
        transport=GuardedTransport(AddressGuard(allow_private, resolver)),
        timeout=timeout,
        trust_env=False,
    )
