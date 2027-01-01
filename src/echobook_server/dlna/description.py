"""The UPnP device description and the two service descriptions (SCPD)."""

from xml.etree import ElementTree as ET

from .. import __version__
from .didl import clean

DEVICE_TYPE = "urn:schemas-upnp-org:device:MediaServer:1"
CDS = "urn:schemas-upnp-org:service:ContentDirectory:1"
CMS = "urn:schemas-upnp-org:service:ConnectionManager:1"
SERVICES = {
    # service type: (service id, path segment)
    CDS: ("urn:upnp-org:serviceId:ContentDirectory", "cds"),
    CMS: ("urn:upnp-org:serviceId:ConnectionManager", "cms"),
}

XML_DECL = b'<?xml version="1.0" encoding="utf-8"?>\n'


def _add(parent: ET.Element, tag: str, text: str) -> ET.Element:
    element = ET.SubElement(parent, tag)
    element.text = clean(text)
    return element


def device_description(udn: str, friendly_name: str) -> bytes:
    """The root device description. URLs are relative to where it was fetched from."""
    root = ET.Element(
        "root",
        {
            "xmlns": "urn:schemas-upnp-org:device-1-0",
            "xmlns:dlna": "urn:schemas-dlna-org:device-1-0",
        },
    )
    spec = ET.SubElement(root, "specVersion")
    _add(spec, "major", "1")
    _add(spec, "minor", "0")
    device = ET.SubElement(root, "device")
    _add(device, "deviceType", DEVICE_TYPE)
    _add(device, "friendlyName", friendly_name)
    _add(device, "manufacturer", "EchoBook")
    _add(device, "manufacturerURL", "https://github.com/Sepiidae/echobook")
    _add(device, "modelDescription", "EchoBook audiobook and comic library")
    _add(device, "modelName", "EchoBook")
    _add(device, "modelNumber", __version__)
    _add(device, "modelURL", "https://github.com/Sepiidae/echobook-server")
    _add(device, "UDN", udn)
    _add(device, "dlna:X_DLNADOC", "DMS-1.50")
    services = ET.SubElement(device, "serviceList")
    for service_type, (service_id, path) in SERVICES.items():
        service = ET.SubElement(services, "service")
        _add(service, "serviceType", service_type)
        _add(service, "serviceId", service_id)
        _add(service, "SCPDURL", f"/dlna/{path}.xml")
        _add(service, "controlURL", f"/dlna/{path}/control")
        _add(service, "eventSubURL", f"/dlna/{path}/event")
    return XML_DECL + bytes(ET.tostring(root, encoding="utf-8"))


# (name, [(argument, direction, related state variable)])
ActionSpec = tuple[str, list[tuple[str, str, str]]]
# (name, data type, sends events, allowed values)
VariableSpec = tuple[str, str, bool, tuple[str, ...]]

CDS_ACTIONS: list[ActionSpec] = [
    ("GetSearchCapabilities", [("SearchCaps", "out", "SearchCapabilities")]),
    ("GetSortCapabilities", [("SortCaps", "out", "SortCapabilities")]),
    ("GetSystemUpdateID", [("Id", "out", "SystemUpdateID")]),
    (
        "Browse",
        [
            ("ObjectID", "in", "A_ARG_TYPE_ObjectID"),
            ("BrowseFlag", "in", "A_ARG_TYPE_BrowseFlag"),
            ("Filter", "in", "A_ARG_TYPE_Filter"),
            ("StartingIndex", "in", "A_ARG_TYPE_Index"),
            ("RequestedCount", "in", "A_ARG_TYPE_Count"),
            ("SortCriteria", "in", "A_ARG_TYPE_SortCriteria"),
            ("Result", "out", "A_ARG_TYPE_Result"),
            ("NumberReturned", "out", "A_ARG_TYPE_Count"),
            ("TotalMatches", "out", "A_ARG_TYPE_Count"),
            ("UpdateID", "out", "A_ARG_TYPE_UpdateID"),
        ],
    ),
]
CDS_VARIABLES: list[VariableSpec] = [
    ("SearchCapabilities", "string", False, ()),
    ("SortCapabilities", "string", False, ()),
    ("SystemUpdateID", "ui4", True, ()),
    ("A_ARG_TYPE_ObjectID", "string", False, ()),
    ("A_ARG_TYPE_Result", "string", False, ()),
    ("A_ARG_TYPE_BrowseFlag", "string", False, ("BrowseMetadata", "BrowseDirectChildren")),
    ("A_ARG_TYPE_Filter", "string", False, ()),
    ("A_ARG_TYPE_SortCriteria", "string", False, ()),
    ("A_ARG_TYPE_Index", "ui4", False, ()),
    ("A_ARG_TYPE_Count", "ui4", False, ()),
    ("A_ARG_TYPE_UpdateID", "ui4", False, ()),
]

CMS_ACTIONS: list[ActionSpec] = [
    (
        "GetProtocolInfo",
        [("Source", "out", "SourceProtocolInfo"), ("Sink", "out", "SinkProtocolInfo")],
    ),
    ("GetCurrentConnectionIDs", [("ConnectionIDs", "out", "CurrentConnectionIDs")]),
    (
        "GetCurrentConnectionInfo",
        [
            ("ConnectionID", "in", "A_ARG_TYPE_ConnectionID"),
            ("RcsID", "out", "A_ARG_TYPE_RcsID"),
            ("AVTransportID", "out", "A_ARG_TYPE_AVTransportID"),
            ("ProtocolInfo", "out", "A_ARG_TYPE_ProtocolInfo"),
            ("PeerConnectionManager", "out", "A_ARG_TYPE_ConnectionManager"),
            ("PeerConnectionID", "out", "A_ARG_TYPE_ConnectionID"),
            ("Direction", "out", "A_ARG_TYPE_Direction"),
            ("Status", "out", "A_ARG_TYPE_ConnectionStatus"),
        ],
    ),
]
CMS_VARIABLES: list[VariableSpec] = [
    ("SourceProtocolInfo", "string", True, ()),
    ("SinkProtocolInfo", "string", True, ()),
    ("CurrentConnectionIDs", "string", True, ()),
    (
        "A_ARG_TYPE_ConnectionStatus",
        "string",
        False,
        ("OK", "ContentFormatMismatch", "InsufficientBandwidth", "UnreliableChannel", "Unknown"),
    ),
    ("A_ARG_TYPE_ConnectionManager", "string", False, ()),
    ("A_ARG_TYPE_Direction", "string", False, ("Input", "Output")),
    ("A_ARG_TYPE_ProtocolInfo", "string", False, ()),
    ("A_ARG_TYPE_ConnectionID", "i4", False, ()),
    ("A_ARG_TYPE_AVTransportID", "i4", False, ()),
    ("A_ARG_TYPE_RcsID", "i4", False, ()),
]


def scpd(actions: list[ActionSpec], variables: list[VariableSpec]) -> bytes:
    root = ET.Element("scpd", {"xmlns": "urn:schemas-upnp-org:service-1-0"})
    spec = ET.SubElement(root, "specVersion")
    _add(spec, "major", "1")
    _add(spec, "minor", "0")
    action_list = ET.SubElement(root, "actionList")
    for name, arguments in actions:
        action = ET.SubElement(action_list, "action")
        _add(action, "name", name)
        argument_list = ET.SubElement(action, "argumentList")
        for arg, direction, related in arguments:
            argument = ET.SubElement(argument_list, "argument")
            _add(argument, "name", arg)
            _add(argument, "direction", direction)
            _add(argument, "relatedStateVariable", related)
    table = ET.SubElement(root, "serviceStateTable")
    for name, data_type, events, allowed in variables:
        variable = ET.SubElement(table, "stateVariable", {"sendEvents": "yes" if events else "no"})
        _add(variable, "name", name)
        _add(variable, "dataType", data_type)
        if allowed:
            allowed_list = ET.SubElement(variable, "allowedValueList")
            for value in allowed:
                _add(allowed_list, "allowedValue", value)
    return XML_DECL + bytes(ET.tostring(root, encoding="utf-8"))


CDS_SCPD = scpd(CDS_ACTIONS, CDS_VARIABLES)
CMS_SCPD = scpd(CMS_ACTIONS, CMS_VARIABLES)
