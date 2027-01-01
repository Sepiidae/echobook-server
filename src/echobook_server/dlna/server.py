"""Run the DLNA server: HTTP on each LAN interface, plus SSDP. Started from the app lifespan."""

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import logging
import socket
import sys
import uuid
from collections.abc import Generator

import uvicorn

from ..config import Settings
from .provider import ContentProvider, InMemoryProvider
from .ssdp import SSDP_ADDR, SsdpServer, local_address_for
from .web import SERVER_HEADER, MediaTokens, create_dlna_app, is_lan_address

log = logging.getLogger(__name__)


class _QuietServer(uvicorn.Server):
    """A uvicorn server that leaves signal handling to the main server it runs beside."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


def device_udn(settings: Settings) -> str:
    """Stable across restarts, so clients don't list the server twice."""
    if settings.dlna_uuid:
        return f"uuid:{uuid.UUID(settings.dlna_uuid)}"
    seed = f"echobook-dlna:{socket.gethostname()}:{settings.data_dir.resolve()}"
    return f"uuid:{uuid.uuid5(uuid.NAMESPACE_URL, seed)}"


def token_key(master_key: bytes) -> bytes:
    return hmac.new(master_key, b"echobook-dlna-media-tokens-v1", hashlib.sha256).digest()


def resolve_interfaces(settings: Settings) -> list[str]:
    """The configured IPv4 addresses, or else the LAN address of the default route."""
    chosen: list[str] = []
    for value in settings.dlna_interfaces:
        try:
            chosen.append(str(ipaddress.IPv4Address(value.strip())))
        except ValueError:
            log.error("DLNA: ignoring %r in ECHOBOOK_DLNA_INTERFACES: not an IPv4 address", value)
    if settings.dlna_interfaces:
        return chosen
    detected = local_address_for(SSDP_ADDR)
    if detected and is_lan_address(detected) and not ipaddress.ip_address(detected).is_loopback:
        return [detected]
    log.warning(
        "DLNA: no LAN interface found (the default route uses %s); set ECHOBOOK_DLNA_INTERFACES",
        detected,
    )
    return []


class DlnaServer:
    def __init__(
        self,
        settings: Settings,
        provider: ContentProvider,
        master_key: bytes,
        interfaces: list[str],
    ) -> None:
        self.settings = settings
        self.interfaces = interfaces
        self.udn = device_udn(settings)
        self.app = create_dlna_app(
            provider, MediaTokens(token_key(master_key)), self.udn, settings.dlna_name
        )
        self.ssdp = SsdpServer(
            self.udn,
            interfaces,
            settings.dlna_port,
            SERVER_HEADER,
            ttl=settings.dlna_multicast_ttl,
        )
        self._http: list[tuple[_QuietServer, asyncio.Task[None]]] = []

    async def start(self) -> None:
        for interface in self.interfaces:
            if not is_lan_address(interface):
                log.warning(
                    "DLNA is bound to %s, which is not a private address. DLNA has no "
                    "authentication: only LAN clients are answered, but bind it to a LAN "
                    "interface (ECHOBOOK_DLNA_INTERFACES) and never expose port %d.",
                    interface,
                    self.settings.dlna_port,
                )
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if sys.platform != "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((interface, self.settings.dlna_port))
            config = uvicorn.Config(
                self.app,
                lifespan="off",
                log_level="warning",
                access_log=False,
                server_header=False,
            )
            server = _QuietServer(config)
            self._http.append((server, asyncio.create_task(server.serve(sockets=[sock]))))
        await self.ssdp.start()
        log.info(
            "DLNA media server %s on %s, port %d",
            self.udn,
            ", ".join(self.interfaces),
            self.settings.dlna_port,
        )

    async def stop(self) -> None:
        await self.ssdp.stop()
        for server, _ in self._http:
            server.should_exit = True
        for _, task in self._http:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
        self._http.clear()


async def start_if_enabled(
    settings: Settings, master_key: bytes, provider: ContentProvider | None = None
) -> DlnaServer | None:
    """The lifespan hook: a running DLNA server, or None when DLNA is off or can't start.

    Until the book tables land, the default provider is an empty tree.
    """
    if not settings.dlna_enabled:
        return None
    interfaces = resolve_interfaces(settings)
    if not interfaces:
        return None
    server = DlnaServer(settings, provider or InMemoryProvider(settings), master_key, interfaces)
    try:
        await server.start()
    except OSError as e:
        log.error("DLNA could not start: %s", e)
        await server.stop()
        return None
    return server
