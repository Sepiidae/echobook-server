"""The DLNA HTTP side: descriptions, SOAP control, and media, as a small Starlette app.

It runs on its own port, bound to LAN interfaces only (see `server.py`), never on the API's port,
so a reverse proxy in front of the API can't expose it. DLNA clients can't authenticate, so:

- every request must come from a private, link-local or loopback address (else 403);
- media is served only through tokens that are an HMAC of the media id under a server secret, so
  they can't be guessed, and only while the provider still shares the item.
"""

import base64
import hashlib
import hmac
import ipaddress
import platform
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__
from . import soap
from .description import CDS, CDS_SCPD, CMS, CMS_SCPD, device_description
from .didl import content_features, didl, source_protocol_info
from .provider import SORT_FIELDS, Container, ContentProvider, MediaKind, SortKey
from .soap import SoapError

SERVER_HEADER = (
    f"{platform.system()}/{platform.release()} UPnP/1.0 DLNADOC/1.50 EchoBook/{__version__}"
)
MAX_BROWSE = 1000  # most objects one Browse returns; clients page with StartingIndex
XML = 'text/xml; charset="utf-8"'
Handler = Callable[[dict[str, str], Request], Awaitable[dict[str, str]]]


LAN_NETWORKS = [
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "127.0.0.0/8",
        "fc00::/7",
        "fe80::/10",
        "::1/128",
    )
]


def is_lan_address(host: str) -> bool:
    """RFC 1918, IPv6 ULA, link-local or loopback. (Python's is_private is broader: it includes
    documentation ranges, for example.)"""
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in LAN_NETWORKS)


class MediaTokens:
    """Unguessable, stateless media tokens: the media id plus a truncated HMAC of it."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def _mac(self, media_id: str) -> str:
        digest = hmac.new(self._key, media_id.encode(), hashlib.sha256).digest()[:16]
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def token(self, media_id: str) -> str:
        encoded = base64.urlsafe_b64encode(media_id.encode()).decode().rstrip("=")
        return f"{encoded}.{self._mac(media_id)}"

    def media_id(self, token: str) -> str | None:
        encoded, _, mac = token.partition(".")
        try:
            media_id = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
        except ValueError:
            return None
        return media_id if hmac.compare_digest(mac, self._mac(media_id)) else None


class LanOnly:
    """Refuse any request whose peer address isn't on the local network."""

    def __init__(self, app: ASGIApp, allow: Callable[[str], bool]) -> None:
        self.app = app
        self.allow = allow

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            client = scope.get("client")
            if client is None or not self.allow(client[0]):
                await Response("Forbidden", 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def parse_sort(criteria: str) -> list[SortKey]:
    keys = []
    for part in filter(None, (p.strip() for p in criteria.split(","))):
        descending = part.startswith("-")
        name = part.lstrip("+-")
        if name not in SORT_FIELDS:
            raise SoapError(soap.UNSUPPORTED_SORT, "Unsupported or invalid sort criteria")
        keys.append(SortKey(name, descending))
    return keys


def _uint(args: dict[str, str], name: str) -> int:
    value = args.get(name, "0").strip() or "0"
    if not value.isdigit():
        raise SoapError(soap.INVALID_ARGS, f"Invalid {name}")
    return int(value)


RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(header: str | None, size: int) -> tuple[int, int] | str | None:
    """(start, end) inclusive, None for the whole file, or "unsatisfiable"."""
    if not header:
        return None
    match = RANGE.match(header.strip().split(",")[0].strip())
    if not match or match.groups() == ("", ""):
        return None  # a Range we don't understand is ignored (RFC 9110)
    first, last = match.groups()
    if first == "":
        suffix = int(last)
        if suffix == 0 or size == 0:
            return "unsatisfiable"
        return max(size - suffix, 0), size - 1
    start = int(first)
    end = size - 1 if last == "" else min(int(last), size - 1)
    if start >= size or end < start:
        return "unsatisfiable"
    return start, end


@dataclass
class DlnaApp:
    provider: ContentProvider
    tokens: MediaTokens
    udn: str
    friendly_name: str

    def url_for(self, request: Request) -> Callable[[str], str]:
        host, port = request.scope.get("server") or ("127.0.0.1", 80)
        base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        return lambda media_id: f"{base}/dlna/media/{self.tokens.token(media_id)}"

    async def description(self, request: Request) -> Response:
        return Response(device_description(self.udn, self.friendly_name), media_type=XML)

    async def scpd(self, request: Request) -> Response:
        body = CDS_SCPD if request.url.path.endswith("cds.xml") else CMS_SCPD
        return Response(body, media_type=XML)

    async def subscribe(self, request: Request) -> Response:
        # Accepted so strict control points don't give up, but no events are sent: clients see
        # changes through SystemUpdateID when they browse.
        if request.method == "UNSUBSCRIBE":
            return Response(status_code=200)
        headers = {"SID": f"uuid:{uuid.uuid4()}", "TIMEOUT": "Second-1800"}
        return Response(status_code=200, headers=headers)

    async def control(self, request: Request) -> Response:
        service = CDS if request.url.path.startswith("/dlna/cds") else CMS
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > soap.MAX_REQUEST_BYTES:
                return Response("Request too large", 413)
        try:
            action = soap.parse_action(body, request.headers.get("soapaction"))
            if action.service != service:
                raise SoapError(soap.INVALID_ACTION, "Wrong service")
            handlers = self._cds if service == CDS else self._cms
            handler = handlers().get(action.name)
            if handler is None:
                raise SoapError(soap.INVALID_ACTION, "Invalid action")
            values = await handler(action.args, request)
        except SoapError as error:
            return Response(soap.fault(error), 500, media_type=XML)
        return Response(soap.response(service, action.name, values), media_type=XML)

    def _cds(self) -> dict[str, Handler]:
        return {
            "Browse": self.browse,
            "GetSystemUpdateID": self.get_system_update_id,
            "GetSortCapabilities": self.get_sort_capabilities,
            "GetSearchCapabilities": self.get_search_capabilities,
        }

    def _cms(self) -> dict[str, Handler]:
        return {
            "GetProtocolInfo": self.get_protocol_info,
            "GetCurrentConnectionIDs": self.get_current_connection_ids,
            "GetCurrentConnectionInfo": self.get_current_connection_info,
        }

    async def browse(self, args: dict[str, str], request: Request) -> dict[str, str]:
        object_id = args.get("ObjectID", "")
        flag = args.get("BrowseFlag", "")
        start = _uint(args, "StartingIndex")
        requested = _uint(args, "RequestedCount")
        sort = parse_sort(args.get("SortCriteria", ""))
        if flag not in ("BrowseMetadata", "BrowseDirectChildren"):
            raise SoapError(soap.INVALID_ARGS, "Invalid BrowseFlag")
        node = await self.provider.get(object_id)
        if node is None:
            raise SoapError(soap.NO_SUCH_OBJECT, "No such object")
        if flag == "BrowseMetadata":
            nodes, total = [node], 1
        else:
            if not isinstance(node, Container):
                raise SoapError(710, "No such container")
            limit = min(requested, MAX_BROWSE) if requested else MAX_BROWSE
            page = await self.provider.children(object_id, start, limit, sort)
            nodes, total = list(page.nodes), page.total
        return {
            "Result": didl(nodes, self.url_for(request)),
            "NumberReturned": str(len(nodes)),
            "TotalMatches": str(total),
            "UpdateID": str(await self.provider.system_update_id()),
        }

    async def get_system_update_id(self, args: dict[str, str], request: Request) -> dict[str, str]:
        return {"Id": str(await self.provider.system_update_id())}

    async def get_sort_capabilities(self, args: dict[str, str], request: Request) -> dict[str, str]:
        return {"SortCaps": ",".join(SORT_FIELDS)}

    async def get_search_capabilities(
        self, args: dict[str, str], request: Request
    ) -> dict[str, str]:
        return {"SearchCaps": ""}  # no Search yet

    async def get_protocol_info(self, args: dict[str, str], request: Request) -> dict[str, str]:
        return {"Source": source_protocol_info(), "Sink": ""}

    async def get_current_connection_ids(
        self, args: dict[str, str], request: Request
    ) -> dict[str, str]:
        return {"ConnectionIDs": "0"}

    async def get_current_connection_info(
        self, args: dict[str, str], request: Request
    ) -> dict[str, str]:
        if args.get("ConnectionID", "").strip() != "0":
            raise SoapError(706, "Invalid connection reference")
        return {
            "RcsID": "-1",
            "AVTransportID": "-1",
            "ProtocolInfo": "",
            "PeerConnectionManager": "",
            "PeerConnectionID": "-1",
            "Direction": "Output",
            "Status": "OK",
        }

    async def media(self, request: Request) -> Response:
        media_id = self.tokens.media_id(request.path_params["token"])
        source = await self.provider.open(media_id) if media_id is not None else None
        if source is None:
            return Response("Not found", 404)
        kind = MediaKind.AUDIO if source.mime_type.startswith("audio/") else MediaKind.PAGE
        natural = "Streaming" if kind is MediaKind.AUDIO else "Interactive"
        mode = request.headers.get("transfermode.dlna.org", natural).strip()
        if mode.lower() not in (natural.lower(), "background"):
            return Response("Unsupported transfer mode", 406)
        if "timeseekrange.dlna.org" in request.headers:
            return Response("Time seek is not supported", 406)
        headers = {
            "Accept-Ranges": "bytes",
            "transferMode.dlna.org": mode.capitalize(),
            "contentFeatures.dlna.org": content_features(source.mime_type, kind),
        }
        size = source.size
        wanted = parse_range(request.headers.get("range"), size)
        if wanted == "unsatisfiable":
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)
        status = 200
        start, end = 0, size - 1
        if isinstance(wanted, tuple):
            start, end = wanted
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1 if size else 0)
        if request.method == "HEAD" or size == 0:
            return Response(status_code=status, headers=headers, media_type=source.mime_type)

        async def body() -> AsyncIterator[bytes]:
            async for chunk in source.read(start, end):
                yield chunk

        return StreamingResponse(body(), status, headers, media_type=source.mime_type)


class ServerHeader:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def with_header(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))  # type: ignore[call-overload]
                headers.append((b"server", SERVER_HEADER.encode()))
                headers.append((b"ext", b""))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, with_header)  # type: ignore[arg-type]


def create_dlna_app(
    provider: ContentProvider,
    tokens: MediaTokens,
    udn: str,
    friendly_name: str,
    allow_client: Callable[[str], bool] = is_lan_address,
) -> ASGIApp:
    dlna = DlnaApp(provider, tokens, udn, friendly_name)
    routes = [
        Route("/dlna/description.xml", dlna.description, methods=["GET"]),
        Route("/dlna/cds.xml", dlna.scpd, methods=["GET"]),
        Route("/dlna/cms.xml", dlna.scpd, methods=["GET"]),
        Route("/dlna/cds/control", dlna.control, methods=["POST"]),
        Route("/dlna/cms/control", dlna.control, methods=["POST"]),
        Route("/dlna/cds/event", dlna.subscribe, methods=["SUBSCRIBE", "UNSUBSCRIBE"]),
        Route("/dlna/cms/event", dlna.subscribe, methods=["SUBSCRIBE", "UNSUBSCRIBE"]),
        Route("/dlna/media/{token}", dlna.media, methods=["GET", "HEAD"]),
    ]
    return ServerHeader(LanOnly(Starlette(routes=routes), allow_client))
