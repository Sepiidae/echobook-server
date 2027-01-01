"""DLNA MediaServer: SSDP messages, SOAP control, DIDL-Lite, media serving, and the on/off gates.

No real multicast or sockets: SSDP is tested through its pure functions, HTTP through ASGI.
"""

import asyncio
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.dlna import (
    Art,
    Container,
    ContainerKind,
    DlnaServer,
    InMemoryProvider,
    Item,
    MediaKind,
    ssdp,
    start_if_enabled,
)
from echobook_server.dlna.description import CDS, CMS, DEVICE_TYPE
from echobook_server.dlna.didl import NS_DC, NS_DIDL, NS_UPNP, duration_text
from echobook_server.dlna.server import resolve_interfaces
from echobook_server.dlna.web import MediaTokens, create_dlna_app, is_lan_address, parse_range

UDN = "uuid:4d696e69-444c-164e-9d41-b827eb000001"
LAN = ("192.168.1.20", 50000)
AUDIO = bytes(range(256)) * 40  # 10240 bytes
NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
NS_DLNA_META = "urn:schemas-dlna-org:metadata-1-0/"


@pytest.fixture
def on(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, dlna_enabled=True, _env_file=None)  # type: ignore[call-arg]


@pytest.fixture
def provider(on: Settings) -> InMemoryProvider:
    p = InMemoryProvider(on)
    p.add_repo("r1", "Fiction", dlna_enabled=True)
    p.add(Container("a1", "r1", "Ursula K. Le Guin", ContainerKind.AUTHOR))
    cover = Art("cover-b1", "image/jpeg")
    p.add(Container("b1", "a1", "A Wizard of Earthsea", ContainerKind.BOOK, art=cover))
    p.add_art("b1", cover, b"\xff\xd8jpeg")
    for n, title in ((3, "Part 3"), (1, "Part 1"), (2, "Part 2")):
        item = Item(
            f"t{n}",
            "b1",
            title,
            MediaKind.AUDIO,
            "audio/mpeg",
            len(AUDIO),
            duration=3723.5,
            creator="Ursula K. Le Guin",
            album="A Wizard of Earthsea",
            track_number=n,
            art=cover,
        )
        p.add(item, AUDIO)
    p.add(Container("c1", "r1", 'Comic <&> "quoted"', ContainerKind.BOOK))
    p.add(
        Item("p1", "c1", "Page 1", MediaKind.PAGE, "image/png", 3, resolution=(800, 1200)), b"png"
    )
    p.add_repo("r2", "Private", dlna_enabled=False)
    p.add(Container("b2", "r2", "Secret diary", ContainerKind.BOOK))
    p.add(Item("s1", "b2", "Secret", MediaKind.AUDIO, "audio/mpeg", 6), b"secret")
    return p


@pytest.fixture
def tokens() -> MediaTokens:
    return MediaTokens(b"k" * 32)


@pytest.fixture
def dlna(provider: InMemoryProvider, tokens: MediaTokens) -> TestClient:
    return TestClient(create_dlna_app(provider, tokens, UDN, "EchoBook"), client=LAN)


def envelope(service: str, action: str, args: dict[str, str]) -> str:
    inner = "".join(f"<{k}>{v}</{k}>" for k, v in args.items())
    return (
        f'<?xml version="1.0"?><s:Envelope xmlns:s="{NS_SOAP}" '
        f's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{service}">{inner}</u:{action}></s:Body></s:Envelope>'
    )


def call(client: TestClient, service: str, action: str, **args: str) -> dict[str, str]:
    path = "/dlna/cds/control" if service == CDS else "/dlna/cms/control"
    response = client.post(
        path,
        content=envelope(service, action, args),
        headers={
            "SOAPACTION": f'"{service}#{action}"',
            "Content-Type": 'text/xml; charset="utf-8"',
        },
    )
    assert response.status_code == 200, response.text
    reply = ET.fromstring(response.content).find(f"{{{NS_SOAP}}}Body/{{{service}}}{action}Response")
    assert reply is not None
    return {child.tag: child.text or "" for child in reply}


def fault_code(response: object) -> str:
    from httpx import Response

    assert isinstance(response, Response)
    assert response.status_code == 500
    code = ET.fromstring(response.content).find(".//{urn:schemas-upnp-org:control-1-0}errorCode")
    assert code is not None and code.text
    return code.text


def browse(client: TestClient, object_id: str, flag: str = "BrowseDirectChildren", **extra: str):  # type: ignore[no-untyped-def]
    args = {
        "ObjectID": object_id,
        "BrowseFlag": flag,
        "Filter": "*",
        "StartingIndex": "0",
        "RequestedCount": "0",
        "SortCriteria": "",
        **extra,
    }
    result = call(client, CDS, "Browse", **args)
    return result, ET.fromstring(result["Result"])


def titles(didl: ET.Element) -> list[str]:
    return [el.findtext(f"{{{NS_DC}}}title") or "" for el in didl]


# --- SSDP -------------------------------------------------------------------------------------


def search(st: str, mx: str = "2", man: str = '"ssdp:discover"') -> bytes:
    return (
        f"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: {man}\r\nMX: {mx}\r\n"
        f"ST: {st}\r\n\r\n"
    ).encode()


def test_ssdp_parse() -> None:
    message = ssdp.parse_message(search("ssdp:all"))
    assert message is not None and message.method == "M-SEARCH"
    assert message.headers["st"] == "ssdp:all" and message.headers["man"] == '"ssdp:discover"'
    assert ssdp.parse_message(b"") is None
    assert ssdp.parse_message(b"M-SEARCH * HTTP/1.1\r\nno colon here\r\n\r\n") is None
    assert ssdp.parse_message(b"X" * 10000) is None


def test_ssdp_search_targets() -> None:
    assert len(ssdp.search_targets("ssdp:all", UDN)) == 5
    assert ssdp.search_targets("upnp:rootdevice", UDN) == [
        ("upnp:rootdevice", f"{UDN}::upnp:rootdevice")
    ]
    assert ssdp.search_targets(UDN, UDN) == [(UDN, UDN)]
    assert ssdp.search_targets(DEVICE_TYPE, UDN) == [(DEVICE_TYPE, f"{UDN}::{DEVICE_TYPE}")]
    assert ssdp.search_targets(CDS, UDN) == [(CDS, f"{UDN}::{CDS}")]
    assert ssdp.search_targets("urn:schemas-upnp-org:device:MediaRenderer:1", UDN) == []
    assert ssdp.search_targets("urn:schemas-upnp-org:device:MediaServer:2", UDN) == []
    assert ssdp.search_targets("uuid:someone-else", UDN) == []


def server(route: str | None = "192.168.1.5") -> ssdp.SsdpServer:
    return ssdp.SsdpServer(UDN, ["192.168.1.5"], 8200, "Test UPnP/1.0", route=lambda _: route)


def test_ssdp_answers_m_search() -> None:
    answer = server().answers(search(CDS), LAN)
    assert answer is not None
    interface, delay, replies = answer
    assert interface == "192.168.1.5" and 0 <= delay <= 2
    reply = ssdp.parse_message(replies[0])
    assert reply is not None and reply.start_line == "HTTP/1.1 200 OK"
    assert reply.headers["st"] == CDS and reply.headers["usn"] == f"{UDN}::{CDS}"
    assert reply.headers["location"] == "http://192.168.1.5:8200/dlna/description.xml"
    assert reply.headers["cache-control"] == "max-age=1800" and "ext" in reply.headers
    all_replies = server().answers(search("ssdp:all"), LAN)
    assert all_replies is not None and len(all_replies[2]) == 5


def test_ssdp_ignores_what_it_should() -> None:
    assert server().answers(search(CDS, man="ssdp:discover-not"), LAN) is None
    assert server().answers(search(CDS, mx="soon"), LAN) is None  # multicast needs MX
    assert server().answers(search("urn:other:service:X:1"), LAN) is None
    assert server().answers(b"NOTIFY * HTTP/1.1\r\nNT: x\r\n\r\n", LAN) is None
    assert server().answers(search(CDS), ("8.8.8.8", 1900)) is None  # not a LAN peer
    assert server(route="10.0.0.9").answers(search(CDS), LAN) is None  # other interface
    unicast = server().answers(search(CDS, mx=""), LAN, multicast=False)
    assert unicast is not None and unicast[1] == 0


def test_ssdp_mx_is_capped() -> None:
    answer = server().answers(search(CDS, mx="120"), LAN)
    assert answer is not None and answer[1] <= 5


def test_ssdp_notify() -> None:
    alive = server().notifications("192.168.1.5", "ssdp:alive")
    assert len(alive) == 5
    first = ssdp.parse_message(alive[0])
    assert first is not None and first.start_line == "NOTIFY * HTTP/1.1"
    assert first.headers["nts"] == "ssdp:alive" and first.headers["nt"] == "upnp:rootdevice"
    assert first.headers["host"] == "239.255.255.250:1900"
    assert first.headers["location"].startswith("http://192.168.1.5:8200/")
    bye = ssdp.parse_message(server().notifications("192.168.1.5", "ssdp:byebye")[1])
    assert bye is not None and bye.headers["nts"] == "ssdp:byebye" and "location" not in bye.headers
    assert bye.headers["nt"] == UDN and bye.headers["usn"] == UDN


def test_lan_addresses() -> None:
    for host in ("192.168.0.2", "10.1.2.3", "172.16.0.1", "169.254.1.1", "127.0.0.1", "fd00::1"):
        assert is_lan_address(host), host
    for host in (
        "8.8.8.8",
        "2001:4860::1",
        "testclient",
        "",
        "::ffff:8.8.8.8",
        "203.0.113.7",
        "100.64.0.1",
    ):
        assert not is_lan_address(host), host


# --- Descriptions ---------------------------------------------------------------------------


def test_device_description(dlna: TestClient) -> None:
    response = dlna.get("/dlna/description.xml")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/xml")
    assert "DLNADOC/1.50" in response.headers["server"]
    root = ET.fromstring(response.content)
    ns = {"d": "urn:schemas-upnp-org:device-1-0"}
    assert root.findtext("d:device/d:deviceType", namespaces=ns) == DEVICE_TYPE
    assert root.findtext("d:device/d:UDN", namespaces=ns) == UDN
    services = root.findall("d:device/d:serviceList/d:service", ns)
    assert {s.findtext("d:serviceType", namespaces=ns) for s in services} == {CDS, CMS}
    for service in services:
        for tag in ("SCPDURL", "controlURL"):
            path = service.findtext(f"d:{tag}", namespaces=ns)
            assert path
            if tag == "SCPDURL":
                scpd = dlna.get(path)
                assert scpd.status_code == 200
                ET.fromstring(scpd.content)


# --- ContentDirectory -----------------------------------------------------------------------


def test_browse_root_metadata(dlna: TestClient) -> None:
    result, didl = browse(dlna, "0", "BrowseMetadata")
    assert result["NumberReturned"] == "1" and result["TotalMatches"] == "1"
    container = didl[0]
    assert container.tag == f"{{{NS_DIDL}}}container"
    assert container.get("id") == "0" and container.get("parentID") == "-1"
    assert container.get("childCount") == "1"  # the private repo is not counted


def test_browse_children_hides_unshared_repos(dlna: TestClient) -> None:
    _, didl = browse(dlna, "0")
    assert titles(didl) == ["Fiction"]
    response = dlna.post(
        "/dlna/cds/control",
        content=envelope(CDS, "Browse", {"ObjectID": "r2", "BrowseFlag": "BrowseDirectChildren"}),
    )
    assert fault_code(response) == "701"
    hidden = dlna.post(
        "/dlna/cds/control",
        content=envelope(CDS, "Browse", {"ObjectID": "s1", "BrowseFlag": "BrowseMetadata"}),
    )
    assert fault_code(hidden) == "701"


def test_browse_paging_and_sort(dlna: TestClient) -> None:
    result, didl = browse(dlna, "b1", SortCriteria="+upnp:originalTrackNumber")
    assert titles(didl) == ["Part 1", "Part 2", "Part 3"]
    assert result["TotalMatches"] == "3"
    result, didl = browse(
        dlna, "b1", SortCriteria="-dc:title", StartingIndex="1", RequestedCount="1"
    )
    assert titles(didl) == ["Part 2"]
    assert result["NumberReturned"] == "1" and result["TotalMatches"] == "3"
    result, didl = browse(dlna, "b1", StartingIndex="5")
    assert result["NumberReturned"] == "0" and result["TotalMatches"] == "3" and len(didl) == 0
    _, didl = browse(dlna, "b1")
    assert titles(didl) == ["Part 3", "Part 1", "Part 2"]  # the provider's own order


def test_browse_errors(dlna: TestClient) -> None:
    def browse_raw(**args: str) -> object:
        body = {"ObjectID": "b1", "BrowseFlag": "BrowseDirectChildren", **args}
        return dlna.post("/dlna/cds/control", content=envelope(CDS, "Browse", body))

    assert fault_code(browse_raw(SortCriteria="+upnp:rating")) == "709"
    assert fault_code(browse_raw(BrowseFlag="BrowseEverything")) == "402"
    assert fault_code(browse_raw(StartingIndex="-1")) == "402"
    assert fault_code(browse_raw(RequestedCount="ten")) == "402"
    assert fault_code(browse_raw(ObjectID="t1")) == "710"  # items have no children
    assert fault_code(browse_raw(ObjectID="nope")) == "701"
    unknown = dlna.post("/dlna/cds/control", content=envelope(CDS, "DestroyObject", {}))
    assert fault_code(unknown) == "401"
    wrong = dlna.post("/dlna/cms/control", content=envelope(CDS, "Browse", {}))
    assert fault_code(wrong) == "401"


def test_didl_lite(dlna: TestClient, tokens: MediaTokens) -> None:
    _, didl = browse(dlna, "b1", SortCriteria="+dc:title")
    assert didl.tag == f"{{{NS_DIDL}}}DIDL-Lite"
    item = didl[0]
    assert item.tag == f"{{{NS_DIDL}}}item" and item.get("restricted") == "1"
    assert item.findtext(f"{{{NS_UPNP}}}class") == "object.item.audioItem.musicTrack"
    assert item.findtext(f"{{{NS_UPNP}}}album") == "A Wizard of Earthsea"
    assert item.findtext(f"{{{NS_UPNP}}}originalTrackNumber") == "1"
    res = item.find(f"{{{NS_DIDL}}}res")
    assert res is not None and res.text
    assert res.get("protocolInfo") == (
        "http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_CI=0;"
        "DLNA.ORG_FLAGS=01700000000000000000000000000000"
    )
    assert res.get("size") == str(len(AUDIO)) and res.get("duration") == "1:02:03.500"
    assert res.text.startswith("http://testserver:80/dlna/media/")
    assert tokens.media_id(res.text.rsplit("/", 1)[1]) == "t1"
    art = item.find(f"{{{NS_UPNP}}}albumArtURI")
    assert art is not None and art.get(f"{{{NS_DLNA_META}}}profileID") == "JPEG_TN"
    # Book containers are albums with art; titles with markup are escaped, not injected.
    _, book = browse(dlna, "b1", "BrowseMetadata")
    assert book[0].findtext(f"{{{NS_UPNP}}}class") == "object.container.album.musicAlbum"
    _, comics = browse(dlna, "r1")
    assert 'Comic <&> "quoted"' in titles(comics)
    _, pages = browse(dlna, "c1")
    page_res = pages[0].find(f"{{{NS_DIDL}}}res")
    assert page_res is not None and page_res.get("resolution") == "800x1200"
    assert "DLNA.ORG_PN=PNG_LRG" in (page_res.get("protocolInfo") or "")
    assert "DLNA.ORG_FLAGS=00F0" in (page_res.get("protocolInfo") or "")


def test_duration_text() -> None:
    assert duration_text(0) == "0:00:00.000"
    assert duration_text(59.9996) == "0:01:00.000"
    assert duration_text(36000.25) == "10:00:00.250"


def test_other_cds_actions(dlna: TestClient, provider: InMemoryProvider) -> None:
    assert call(dlna, CDS, "GetSystemUpdateID")["Id"] == str(provider.update_id)
    assert "dc:title" in call(dlna, CDS, "GetSortCapabilities")["SortCaps"]
    assert call(dlna, CDS, "GetSearchCapabilities")["SearchCaps"] == ""


def test_connection_manager(dlna: TestClient) -> None:
    info = call(dlna, CMS, "GetProtocolInfo")
    assert "http-get:*:audio/mpeg:DLNA.ORG_PN=MP3" in info["Source"] and info["Sink"] == ""
    assert call(dlna, CMS, "GetCurrentConnectionIDs")["ConnectionIDs"] == "0"
    assert call(dlna, CMS, "GetCurrentConnectionInfo", ConnectionID="0")["Status"] == "OK"
    bad = dlna.post(
        "/dlna/cms/control",
        content=envelope(CMS, "GetCurrentConnectionInfo", {"ConnectionID": "7"}),
    )
    assert fault_code(bad) == "706"


def test_subscribe_is_accepted(dlna: TestClient) -> None:
    response = dlna.request("SUBSCRIBE", "/dlna/cds/event", headers={"CALLBACK": "<http://x/>"})
    assert response.status_code == 200 and response.headers["sid"].startswith("uuid:")


# --- Malformed and malicious SOAP -------------------------------------------------------------


XXE = f"""<?xml version="1.0"?>
<!DOCTYPE s:Envelope [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<s:Envelope xmlns:s="{NS_SOAP}"><s:Body><u:Browse xmlns:u="{CDS}">
<ObjectID>&xxe;</ObjectID><BrowseFlag>BrowseMetadata</BrowseFlag></u:Browse></s:Body></s:Envelope>"""

BILLION_LAUGHS = f"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>
<s:Envelope xmlns:s="{NS_SOAP}"><s:Body><u:Browse xmlns:u="{CDS}">
<ObjectID>&lol2;</ObjectID></u:Browse></s:Body></s:Envelope>"""


@pytest.mark.parametrize(
    "body",
    [
        XXE,
        BILLION_LAUGHS,
        "",
        "not xml at all",
        "<s:Envelope xmlns:s='x'>",
        "<Envelope><Body><Browse/></Body></Envelope>",
        f'<s:Envelope xmlns:s="{NS_SOAP}"><s:Body/></s:Envelope>',
        f'<s:Envelope xmlns:s="{NS_SOAP}"><s:Body><Browse/></s:Body></s:Envelope>',
    ],
)
def test_malformed_and_malicious_soap(dlna: TestClient, body: str) -> None:
    response = dlna.post("/dlna/cds/control", content=body)
    assert fault_code(response) == "401"
    assert b"root:" not in response.content


def test_soapaction_must_match(dlna: TestClient) -> None:
    body = envelope(CDS, "Browse", {"ObjectID": "0", "BrowseFlag": "BrowseMetadata"})
    response = dlna.post(
        "/dlna/cds/control", content=body, headers={"SOAPACTION": f'"{CDS}#DestroyObject"'}
    )
    assert fault_code(response) == "401"


def test_large_soap_is_refused(dlna: TestClient) -> None:
    body = envelope(CDS, "Browse", {"ObjectID": "x" * 100_000})
    assert dlna.post("/dlna/cds/control", content=body).status_code == 413


# --- Media ----------------------------------------------------------------------------------


def media_url(tokens: MediaTokens, media_id: str) -> str:
    return f"/dlna/media/{tokens.token(media_id)}"


def test_media_full(dlna: TestClient, tokens: MediaTokens) -> None:
    response = dlna.get(media_url(tokens, "t1"), headers={"getcontentFeatures.dlna.org": "1"})
    assert response.status_code == 200 and response.content == AUDIO
    assert response.headers["content-type"] == "audio/mpeg"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-length"] == str(len(AUDIO))
    assert response.headers["transfermode.dlna.org"] == "Streaming"
    assert response.headers["contentfeatures.dlna.org"].startswith("DLNA.ORG_PN=MP3;DLNA.ORG_OP=01")


def test_media_ranges(dlna: TestClient, tokens: MediaTokens) -> None:
    url = media_url(tokens, "t1")
    part = dlna.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == AUDIO[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(AUDIO)}"
    assert part.headers["content-length"] == "100"
    tail = dlna.get(url, headers={"Range": "bytes=10000-"})
    assert tail.status_code == 206 and tail.content == AUDIO[10000:]
    suffix = dlna.get(url, headers={"Range": "bytes=-40"})
    assert suffix.status_code == 206 and suffix.content == AUDIO[-40:]
    past_end = dlna.get(url, headers={"Range": "bytes=10200-99999"})
    assert past_end.status_code == 206 and past_end.content == AUDIO[10200:]
    bad = dlna.get(url, headers={"Range": "bytes=99999-"})
    assert bad.status_code == 416 and bad.headers["content-range"] == f"bytes */{len(AUDIO)}"
    ignored = dlna.get(url, headers={"Range": "lines=1-2"})
    assert ignored.status_code == 200 and ignored.content == AUDIO
    head = dlna.head(url, headers={"Range": "bytes=0-9"})
    assert head.status_code == 206 and head.headers["content-length"] == "10" and not head.content


def test_parse_range() -> None:
    assert parse_range(None, 10) is None
    assert parse_range("bytes=0-0", 10) == (0, 0)
    assert parse_range("bytes=5-2", 10) == "unsatisfiable"
    assert parse_range("bytes=-0", 10) == "unsatisfiable"
    assert parse_range("bytes=-50", 10) == (0, 9)
    assert parse_range("bytes=1-2,4-5", 10) == (1, 2)  # only the first range is served
    assert parse_range("bytes=-", 10) is None


def test_media_transfer_modes(dlna: TestClient, tokens: MediaTokens) -> None:
    audio = media_url(tokens, "t1")
    image = media_url(tokens, "p1")
    assert dlna.get(audio, headers={"transferMode.dlna.org": "Interactive"}).status_code == 406
    background = dlna.get(audio, headers={"transferMode.dlna.org": "Background"})
    assert background.headers["transfermode.dlna.org"] == "Background"
    page = dlna.get(image)
    assert page.status_code == 200 and page.content == b"png"
    assert page.headers["transfermode.dlna.org"] == "Interactive"
    assert "DLNA.ORG_FLAGS=00F0" in page.headers["contentfeatures.dlna.org"]
    assert dlna.get(audio, headers={"TimeSeekRange.dlna.org": "npt=10-"}).status_code == 406
    art = dlna.get(media_url(tokens, "cover-b1"))
    assert art.status_code == 200 and art.headers["content-type"] == "image/jpeg"


def test_media_tokens_cannot_be_guessed_or_forged(dlna: TestClient, tokens: MediaTokens) -> None:
    good = tokens.token("t1")
    encoded, _, mac = good.partition(".")
    assert dlna.get("/dlna/media/t1").status_code == 404
    other = MediaTokens(b"x" * 32).token("t1")
    assert dlna.get(f"/dlna/media/{other}").status_code == 404
    assert dlna.get(f"/dlna/media/{encoded}.{mac[:-1]}A").status_code == 404
    assert dlna.get("/dlna/media/%%%.x").status_code == 404
    # Valid token for an item in a repo that isn't shared: nothing.
    assert dlna.get(media_url(tokens, "s1")).status_code == 404


def test_only_lan_clients(provider: InMemoryProvider, tokens: MediaTokens) -> None:
    app = create_dlna_app(provider, tokens, UDN, "EchoBook")
    outsider = TestClient(app, client=("203.0.113.7", 40000))
    assert outsider.get("/dlna/description.xml").status_code == 403
    assert outsider.get(media_url(tokens, "t1")).status_code == 403
    assert outsider.post("/dlna/cds/control", content="x").status_code == 403


# --- On/off gates and lifecycle -------------------------------------------------------------


def test_server_switch_hides_everything(provider: InMemoryProvider, tokens: MediaTokens) -> None:
    provider.settings.dlna_enabled = False
    client = TestClient(create_dlna_app(provider, tokens, UDN, "EchoBook"), client=LAN)
    _, didl = browse(client, "0")
    assert len(didl) == 0
    assert client.get(media_url(tokens, "t1")).status_code == 404


def test_disabled_means_not_started(settings: Settings, no_dlna_network: list[DlnaServer]) -> None:
    assert settings.dlna_enabled is False
    with TestClient(create_app(settings)) as client:
        assert client.app.state.dlna is None  # type: ignore[attr-defined]
        assert no_dlna_network == []
        # Nothing DLNA on the API port either.
        assert client.get("/dlna/description.xml").status_code == 404
    assert asyncio.run(start_if_enabled(settings, b"k" * 32)) is None


def test_enabled_starts_and_stops(settings: Settings, no_dlna_network: list[DlnaServer]) -> None:
    settings.dlna_enabled = True
    settings.dlna_interfaces = ["127.0.0.1"]
    with TestClient(create_app(settings)) as client:
        server = client.app.state.dlna  # type: ignore[attr-defined]
        assert isinstance(server, DlnaServer) and no_dlna_network == [server]
        assert server.interfaces == ["127.0.0.1"] and server.udn.startswith("uuid:")
        assert client.get("/dlna/description.xml").status_code == 404  # own port only
    assert no_dlna_network == []


def test_interfaces(on: Settings) -> None:
    on.dlna_interfaces = ["192.168.1.5", "eth0", " 10.0.0.2 "]
    assert resolve_interfaces(on) == ["192.168.1.5", "10.0.0.2"]
