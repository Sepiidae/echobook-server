"""SSDP discovery (UPnP 1.0) on stdlib asyncio: NOTIFY alive/byebye, and answers to M-SEARCH.

Only the configured interfaces take part: the multicast group is joined on each of them, NOTIFYs
go out through each of them (with its own LOCATION), and an M-SEARCH is answered only when it comes
from a LAN address that the kernel would reach through one of them.

The message functions are pure, so they are tested without touching the network.
"""

import asyncio
import contextlib
import email.utils
import logging
import random
import socket
import struct
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from .description import CDS, CMS, DEVICE_TYPE
from .web import is_lan_address

log = logging.getLogger(__name__)

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
MAX_AGE = 1800
MAX_MESSAGE = 8192
MAX_PENDING = 64  # answers waiting for their MX delay; more are dropped


@dataclass(frozen=True)
class SsdpMessage:
    start_line: str
    headers: dict[str, str]  # names lowercased

    @property
    def method(self) -> str:
        return self.start_line.split(" ", 1)[0].upper()


def parse_message(data: bytes) -> SsdpMessage | None:
    if len(data) > MAX_MESSAGE:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or not lines[0].strip():
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line.strip():
            break
        name, sep, value = line.partition(":")
        if not sep:
            return None
        headers[name.strip().lower()] = value.strip()
    return SsdpMessage(lines[0].strip(), headers)


def notification_types(udn: str) -> list[tuple[str, str]]:
    """(NT, USN) for every NOTIFY and every kind of M-SEARCH answer this device gives."""
    types = [("upnp:rootdevice", f"{udn}::upnp:rootdevice"), (udn, udn)]
    types += [(t, f"{udn}::{t}") for t in (DEVICE_TYPE, CDS, CMS)]
    return types


def _versioned(target: str) -> tuple[str, int] | None:
    base, _, version = target.rpartition(":")
    return (base, int(version)) if base and version.isdigit() else None


def search_targets(st: str, udn: str) -> list[tuple[str, str]]:
    """(ST, USN) pairs that answer an M-SEARCH for `st`; empty when it isn't for us."""
    known = notification_types(udn)
    if st == "ssdp:all":
        return known
    for nt, usn in known:
        if st == nt:
            return [(st, usn)]
    # A search for an older version of a type we implement gets an answer with that version.
    wanted = _versioned(st)
    if wanted and st.startswith("urn:"):
        for nt, usn in known:
            ours = _versioned(nt)
            if ours and ours[0] == wanted[0] and wanted[1] <= ours[1]:
                return [(st, usn.replace(nt, st))]
    return []


def _http_message(start: str, headers: list[tuple[str, str]]) -> bytes:
    lines = [start, *(f"{name}: {value}" for name, value in headers), "", ""]
    return "\r\n".join(lines).encode()


def build_notify(
    nts: str, nt: str, usn: str, location: str, server: str, max_age: int = MAX_AGE
) -> bytes:
    headers = [("HOST", f"{SSDP_ADDR}:{SSDP_PORT}"), ("NT", nt), ("NTS", nts), ("USN", usn)]
    if nts == "ssdp:alive":
        headers += [
            ("CACHE-CONTROL", f"max-age={max_age}"),
            ("LOCATION", location),
            ("SERVER", server),
        ]
    return _http_message("NOTIFY * HTTP/1.1", headers)


def build_search_response(
    st: str, usn: str, location: str, server: str, max_age: int = MAX_AGE
) -> bytes:
    return _http_message(
        "HTTP/1.1 200 OK",
        [
            ("CACHE-CONTROL", f"max-age={max_age}"),
            ("DATE", email.utils.formatdate(usegmt=True)),
            ("EXT", ""),
            ("LOCATION", location),
            ("SERVER", server),
            ("ST", st),
            ("USN", usn),
            ("CONTENT-LENGTH", "0"),
        ],
    )


def search_delay(message: SsdpMessage, multicast: bool) -> float | None:
    """How long to wait before answering, or None if this isn't a valid M-SEARCH."""
    if message.method != "M-SEARCH" or message.headers.get("man", "").strip('"') != "ssdp:discover":
        return None
    if not message.headers.get("st"):
        return None
    if not multicast:
        return 0.0
    mx = message.headers.get("mx", "")
    if not mx.isdigit():
        return None
    return random.uniform(0, min(max(int(mx), 1), 5))


def local_address_for(peer: str) -> str | None:
    """The address this host would send to `peer` from (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((peer, SSDP_PORT))
            return str(probe.getsockname()[0])
        except OSError:
            return None


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, on_datagram: Callable[[bytes, tuple[str, int]], None]) -> None:
        self.on_datagram = on_datagram

    def datagram_received(self, data: bytes, addr: tuple[str | object, int]) -> None:
        if isinstance(addr[0], str):
            self.on_datagram(data, (addr[0], addr[1]))


class SsdpServer:
    def __init__(
        self,
        udn: str,
        interfaces: list[str],
        http_port: int,
        server_header: str,
        ttl: int = 2,
        max_age: int = MAX_AGE,
        route: Callable[[str], str | None] = local_address_for,
    ) -> None:
        self.udn = udn
        self.interfaces = interfaces
        self.http_port = http_port
        self.server_header = server_header
        self.ttl = ttl
        self.max_age = max_age
        self.route = route
        self._listener: asyncio.DatagramTransport | None = None
        self._senders: dict[str, asyncio.DatagramTransport] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def location(self, interface: str) -> str:
        return f"http://{interface}:{self.http_port}/dlna/description.xml"

    def answers(
        self, data: bytes, peer: tuple[str, int], multicast: bool = True
    ) -> tuple[str, float, list[bytes]] | None:
        """For one received datagram: (interface to answer from, delay, messages), or None."""
        message = parse_message(data)
        if message is None or not is_lan_address(peer[0]):
            return None
        delay = search_delay(message, multicast)
        if delay is None:
            return None
        interface = self.route(peer[0])
        if interface not in self.interfaces:
            return None  # it reached us through an interface we don't serve
        targets = search_targets(message.headers["st"], self.udn)
        if not targets:
            return None
        location = self.location(interface)
        replies = [
            build_search_response(st, usn, location, self.server_header, self.max_age)
            for st, usn in targets
        ]
        return interface, delay, replies

    def notifications(self, interface: str, nts: str) -> list[bytes]:
        location = self.location(interface)
        return [
            build_notify(nts, nt, usn, location, self.server_header, self.max_age)
            for nt, usn in notification_types(self.udn)
        ]

    # Networking below: not run in CI, which has no multicast.

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            with contextlib.suppress(OSError):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        listener.bind(("", SSDP_PORT))
        for interface in self.interfaces:
            membership = struct.pack(
                "4s4s", socket.inet_aton(SSDP_ADDR), socket.inet_aton(interface)
            )
            listener.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
        listener.setblocking(False)
        self._listener, _ = await loop.create_datagram_endpoint(
            lambda: _Protocol(self._received), sock=listener
        )
        for interface in self.interfaces:
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sender.bind((interface, 0))
            sender.setsockopt(
                socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface)
            )
            sender.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, self.ttl)
            sender.setblocking(False)
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _Protocol(lambda data, peer: self._received(data, peer, False)),
                sock=sender,
            )
            self._senders[interface] = transport
        self._spawn(self._announce())

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _send_notify(self, nts: str) -> None:
        for interface, transport in self._senders.items():
            for message in self.notifications(interface, nts):
                transport.sendto(message, (SSDP_ADDR, SSDP_PORT))

    async def _announce(self) -> None:
        # Alive twice at start (UDP is lossy), then well before the advertisement expires.
        self._send_notify("ssdp:alive")
        await asyncio.sleep(1)
        self._send_notify("ssdp:alive")
        while True:
            await asyncio.sleep(self.max_age / 3 + random.uniform(0, 10))
            self._send_notify("ssdp:alive")

    def _received(self, data: bytes, peer: tuple[str, int], multicast: bool = True) -> None:
        if len(self._tasks) > MAX_PENDING:
            return
        answer = self.answers(data, peer, multicast)
        if answer is not None:
            self._spawn(self._reply(*answer, peer))

    async def _reply(
        self, interface: str, delay: float, messages: list[bytes], peer: tuple[str, int]
    ) -> None:
        await asyncio.sleep(delay)
        transport = self._senders.get(interface)
        if transport is not None:
            for message in messages:
                transport.sendto(message, peer)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(OSError):
            self._send_notify("ssdp:byebye")
        for transport in self._senders.values():
            transport.close()
        self._senders.clear()
        if self._listener is not None:
            self._listener.close()
            self._listener = None
