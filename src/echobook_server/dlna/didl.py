"""DIDL-Lite: the XML a ContentDirectory returns for objects, with DLNA protocolInfo.

Built with ElementTree, so text and attributes are escaped. Element names carry their prefixes
literally (`dc:title`), because some renderers only understand the usual prefixes.
"""

import re
from collections.abc import Callable, Sequence
from xml.etree import ElementTree as ET

from .provider import Art, Container, ContainerKind, Item, MediaKind, Node

NS_DIDL = "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_UPNP = "urn:schemas-upnp-org:metadata-1-0/upnp/"
NS_DLNA = "urn:schemas-dlna-org:metadata-1-0/"

# DLNA.ORG_FLAGS: DLNA 1.5 (0x00100000), connection stalling (0x00200000), background transfer
# (0x00400000), plus streaming (0x01000000) for audio or interactive (0x00800000) for images.
FLAGS_STREAMING = "01700000000000000000000000000000"
FLAGS_INTERACTIVE = "00F00000000000000000000000000000"
# DLNA.ORG_OP=01: byte ranges are supported, time seeks are not. CI=0: not transcoded.
OPERATIONS = "DLNA.ORG_OP=01;DLNA.ORG_CI=0"

# DLNA media profiles for the types we serve. Types without one get no DLNA.ORG_PN, which DLNA
# allows; many renderers still play them (FLAC, Ogg, Opus).
AUDIO_PROFILES = {
    "audio/mpeg": "MP3",
    "audio/mp3": "MP3",
    "audio/mp4": "AAC_ISO_320",
    "audio/m4a": "AAC_ISO_320",
    "audio/x-m4a": "AAC_ISO_320",
    "audio/x-m4b": "AAC_ISO_320",
    "audio/aac": "AAC_ADTS_320",
    "audio/wav": "LPCM",
    "audio/x-wav": "LPCM",
}

_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def clean(text: str) -> str:
    """Drop characters that XML 1.0 can't carry at all, even escaped."""
    return _CONTROL.sub("", text)


def image_profile(mime: str, resolution: tuple[int, int] | None, thumbnail: bool) -> str | None:
    kind = {"image/jpeg": "JPEG", "image/png": "PNG"}.get(mime.lower())
    if kind is None:
        return None
    if thumbnail:
        return f"{kind}_TN"
    if kind == "JPEG" and resolution is not None:
        width, height = resolution
        if width <= 640 and height <= 480:
            return "JPEG_SM"
        if width <= 1024 and height <= 768:
            return "JPEG_MED"
    return f"{kind}_LRG"


def profile_for(
    mime: str, kind: MediaKind, resolution: tuple[int, int] | None = None
) -> str | None:
    if kind is MediaKind.AUDIO:
        return AUDIO_PROFILES.get(mime.lower())
    return image_profile(mime, resolution, thumbnail=False)


def content_features(mime: str, kind: MediaKind, resolution: tuple[int, int] | None = None) -> str:
    """The fourth field of protocolInfo, also sent as the contentFeatures.dlna.org header."""
    flags = FLAGS_STREAMING if kind is MediaKind.AUDIO else FLAGS_INTERACTIVE
    profile = profile_for(mime, kind, resolution)
    prefix = f"DLNA.ORG_PN={profile};" if profile else ""
    return f"{prefix}{OPERATIONS};DLNA.ORG_FLAGS={flags}"


def protocol_info(mime: str, kind: MediaKind, resolution: tuple[int, int] | None = None) -> str:
    return f"http-get:*:{mime}:{content_features(mime, kind, resolution)}"


def source_protocol_info() -> str:
    """Everything we can serve, for ConnectionManager's GetProtocolInfo."""
    audio = [protocol_info(m, MediaKind.AUDIO) for m in sorted(set(AUDIO_PROFILES))]
    audio += [f"http-get:*:{m}:*" for m in ("audio/flac", "audio/ogg", "audio/opus")]
    images = [protocol_info(m, MediaKind.PAGE) for m in ("image/jpeg", "image/png")]
    return ",".join(audio + images)


def duration_text(seconds: float) -> str:
    """H+:MM:SS.F+ as ContentDirectory wants, such as 1:02:03.500."""
    millis = round(seconds * 1000)
    hours, rest = divmod(millis, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours}:{minutes:02d}:{secs:02d}.{millis:03d}"


CONTAINER_CLASSES = {
    ContainerKind.ROOT: "object.container.storageFolder",
    ContainerKind.REPO: "object.container.storageFolder",
    ContainerKind.AUTHOR: "object.container.person.musicArtist",
    ContainerKind.SERIES: "object.container.storageFolder",
    ContainerKind.BOOK: "object.container.album.musicAlbum",
    ContainerKind.FOLDER: "object.container.storageFolder",
}
# musicTrack rather than audioBook: far more renderers (TVs, speakers) know how to play it.
ITEM_CLASSES = {
    MediaKind.AUDIO: "object.item.audioItem.musicTrack",
    MediaKind.COVER: "object.item.imageItem.photo",
    MediaKind.PAGE: "object.item.imageItem.photo",
}

UrlFor = Callable[[str], str]  # media id -> absolute URL


def _text(parent: ET.Element, tag: str, value: str, **attrs: str) -> None:
    element = ET.SubElement(parent, tag, attrs)
    element.text = clean(value)


def _art(parent: ET.Element, art: Art, url_for: UrlFor) -> None:
    profile = image_profile(art.mime_type, None, thumbnail=True)
    attrs = {"dlna:profileID": profile} if profile else {}
    _text(parent, "upnp:albumArtURI", url_for(art.media_id), **attrs)


def _container(root: ET.Element, node: Container, url_for: UrlFor) -> None:
    attrs = {"id": node.id, "parentID": node.parent_id, "restricted": "1", "searchable": "0"}
    if node.child_count is not None:
        attrs["childCount"] = str(node.child_count)
    element = ET.SubElement(root, "container", {k: clean(v) for k, v in attrs.items()})
    _text(element, "dc:title", node.title)
    _text(element, "upnp:class", CONTAINER_CLASSES[node.kind])
    if node.creator:
        _text(element, "dc:creator", node.creator)
        if node.kind is ContainerKind.BOOK:
            _text(element, "upnp:artist", node.creator)
    if node.art:
        _art(element, node.art, url_for)


def _item(root: ET.Element, node: Item, url_for: UrlFor) -> None:
    attrs = {"id": clean(node.id), "parentID": clean(node.parent_id), "restricted": "1"}
    element = ET.SubElement(root, "item", attrs)
    _text(element, "dc:title", node.title)
    _text(element, "upnp:class", ITEM_CLASSES[node.kind])
    if node.creator:
        _text(element, "dc:creator", node.creator)
        if node.kind is MediaKind.AUDIO:
            _text(element, "upnp:artist", node.creator)
    if node.album:
        _text(element, "upnp:album", node.album)
    if node.track_number is not None:
        _text(element, "upnp:originalTrackNumber", str(node.track_number))
    if node.date:
        _text(element, "dc:date", node.date)
    if node.kind is MediaKind.AUDIO:
        _text(element, "upnp:genre", "Audiobook")
    if node.art:
        _art(element, node.art, url_for)
    res = {
        "protocolInfo": protocol_info(node.mime_type, node.kind, node.resolution),
        "size": str(node.size),
    }
    if node.duration is not None:
        res["duration"] = duration_text(node.duration)
    if node.resolution is not None:
        res["resolution"] = f"{node.resolution[0]}x{node.resolution[1]}"
    _text(element, "res", url_for(node.media), **res)


def didl(nodes: Sequence[Node], url_for: UrlFor) -> str:
    root = ET.Element(
        "DIDL-Lite",
        {"xmlns": NS_DIDL, "xmlns:dc": NS_DC, "xmlns:upnp": NS_UPNP, "xmlns:dlna": NS_DLNA},
    )
    for node in nodes:
        if isinstance(node, Container):
            _container(root, node, url_for)
        else:
            _item(root, node, url_for)
    return str(ET.tostring(root, encoding="unicode"))
