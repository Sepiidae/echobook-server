"""SOAP for UPnP control: parse requests safely, build responses and faults.

Requests come from anything on the LAN, so they are parsed with defusedxml with DTDs forbidden
(no entity expansion, no external entities) and a size limit enforced by the caller.
"""

from dataclasses import dataclass
from xml.etree import ElementTree as ET

import defusedxml.ElementTree as SafeET
from defusedxml import DefusedXmlException

from .didl import clean

NS_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
ENCODING = "http://schemas.xmlsoap.org/soap/encoding/"
NS_CONTROL = "urn:schemas-upnp-org:control-1-0"
MAX_REQUEST_BYTES = 64 * 1024


class SoapError(Exception):
    """A UPnP error, answered with a SOAP fault."""

    def __init__(self, code: int, description: str) -> None:
        super().__init__(f"{code} {description}")
        self.code = code
        self.description = description


INVALID_ACTION = 401
INVALID_ARGS = 402
ACTION_FAILED = 501
NO_SUCH_OBJECT = 701
UNSUPPORTED_SORT = 709
CANNOT_PROCESS = 720


@dataclass(frozen=True)
class Action:
    service: str  # urn:schemas-upnp-org:service:ContentDirectory:1
    name: str  # Browse
    args: dict[str, str]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_action(body: bytes, soap_action_header: str | None) -> Action:
    if len(body) > MAX_REQUEST_BYTES:
        raise SoapError(INVALID_ACTION, "Request too large")
    try:
        envelope = SafeET.fromstring(body, forbid_dtd=True)
    except (ET.ParseError, DefusedXmlException, ValueError) as e:
        raise SoapError(INVALID_ACTION, "Malformed request") from e
    if envelope.tag != f"{{{NS_SOAP}}}Envelope":
        raise SoapError(INVALID_ACTION, "Not a SOAP envelope")
    soap_body = envelope.find(f"{{{NS_SOAP}}}Body")
    if soap_body is None or len(soap_body) == 0:
        raise SoapError(INVALID_ACTION, "Empty SOAP body")
    call = soap_body[0]
    if not call.tag.startswith("{"):
        raise SoapError(INVALID_ACTION, "Action has no service namespace")
    service, name = call.tag[1:].split("}", 1)
    if soap_action_header:
        expected = f"{service}#{name}"
        if soap_action_header.strip().strip('"') != expected:
            raise SoapError(INVALID_ACTION, "SOAPACTION doesn't match the body")
    args = {_local(child.tag): child.text or "" for child in call}
    return Action(service, name, args)


def _envelope() -> tuple[ET.Element, ET.Element]:
    envelope = ET.Element("s:Envelope", {"xmlns:s": NS_SOAP, "s:encodingStyle": ENCODING})
    return envelope, ET.SubElement(envelope, "s:Body")


def _serialize(envelope: ET.Element) -> bytes:
    declaration = b'<?xml version="1.0" encoding="utf-8"?>\n'
    return declaration + bytes(ET.tostring(envelope, encoding="utf-8"))


def response(service: str, action: str, values: dict[str, str]) -> bytes:
    envelope, body = _envelope()
    reply = ET.SubElement(body, f"u:{action}Response", {"xmlns:u": service})
    for key, value in values.items():
        ET.SubElement(reply, key).text = clean(value)
    return _serialize(envelope)


def fault(error: SoapError) -> bytes:
    envelope, body = _envelope()
    element = ET.SubElement(body, "s:Fault")
    ET.SubElement(element, "faultcode").text = "s:Client"
    ET.SubElement(element, "faultstring").text = "UPnPError"
    detail = ET.SubElement(element, "detail")
    upnp = ET.SubElement(detail, "UPnPError", {"xmlns": NS_CONTROL})
    ET.SubElement(upnp, "errorCode").text = str(error.code)
    ET.SubElement(upnp, "errorDescription").text = clean(error.description)
    return _serialize(envelope)
