"""`metadata.opf`, the sidecar beside every book: OPF 3 with Calibre's OPF 2 series and sort
metadata too, so Calibre and Audiobookshelf read it. It is the source of truth on disk: the
database can be rebuilt from it (AGENTS.md)."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from xml.etree import ElementTree as ET

from .metadata import MARC, BookMetadata, scrub

OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
SIDECAR = "metadata.opf"

ET.register_namespace("", OPF_NS)
ET.register_namespace("dc", DC_NS)


@dataclass
class OpfFile:
    name: str  # within the book's folder
    media_type: str


@dataclass
class OpfBook:
    id: uuid.UUID
    metadata: BookMetadata
    modified: datetime
    files: list[OpfFile] = field(default_factory=list)
    cover: OpfFile | None = None


def _series_index(value: float) -> str:
    return str(int(value)) if value == int(value) else str(value)


def render(book: OpfBook) -> bytes:
    meta = book.metadata
    package = ET.Element(
        f"{{{OPF_NS}}}package", {"version": "3.0", "unique-identifier": "echobook-id"}
    )
    md = ET.SubElement(package, f"{{{OPF_NS}}}metadata")

    def dc(tag: str, value: str, **attrs: str) -> ET.Element:
        element = ET.SubElement(md, f"{{{DC_NS}}}{tag}", scrub(attrs))
        element.text = scrub(value)
        return element

    def prop(name: str, value: str, **attrs: str) -> None:
        element = ET.SubElement(md, f"{{{OPF_NS}}}meta", scrub({"property": name, **attrs}))
        element.text = scrub(value)

    def calibre(name: str, value: str) -> None:
        ET.SubElement(md, f"{{{OPF_NS}}}meta", {"name": name, "content": scrub(value)})

    dc("identifier", f"urn:uuid:{book.id}", id="echobook-id")
    for scheme, value in sorted(meta.identifiers.items()):
        dc("identifier", f"urn:{scheme}:{value}")
    dc("title", meta.display_title(), id="title")
    if meta.subtitle:
        dc("title", meta.subtitle, id="subtitle")
        prop("title-type", "subtitle", refines="#subtitle")
    for n, person in enumerate(meta.contributors, start=1):
        tag = "creator" if person.role == "author" else "contributor"
        dc(tag, person.name, id=f"c{n}")
        prop("role", MARC[person.role], refines=f"#c{n}", scheme="marc:relators")
        if person.sort_name:
            prop("file-as", person.sort_name, refines=f"#c{n}")
    if meta.language:
        dc("language", meta.language)
    if meta.publisher:
        dc("publisher", meta.publisher)
    if meta.published:
        dc("date", meta.published)
    if meta.description:
        dc("description", meta.description)
    for subject in meta.subjects:
        dc("subject", subject)
    if meta.series:
        prop("belongs-to-collection", meta.series, id="series")
        prop("collection-type", "series", refines="#series")
        if meta.series_index is not None:
            prop("group-position", _series_index(meta.series_index), refines="#series")
        calibre("calibre:series", meta.series)
        if meta.series_index is not None:
            calibre("calibre:series_index", _series_index(meta.series_index))
    if meta.sort_title:
        calibre("calibre:title_sort", meta.sort_title)
    prop("dcterms:modified", book.modified.strftime("%Y-%m-%dT%H:%M:%SZ"))

    manifest = ET.SubElement(package, f"{{{OPF_NS}}}manifest")
    for n, item in enumerate(book.files, start=1):
        ET.SubElement(
            manifest,
            f"{{{OPF_NS}}}item",
            scrub({"id": f"f{n}", "href": item.name, "media-type": item.media_type}),
        )
    if book.cover:
        ET.SubElement(
            manifest,
            f"{{{OPF_NS}}}item",
            {
                "id": "cover",
                "href": book.cover.name,
                "media-type": book.cover.media_type,
                "properties": "cover-image",
            },
        )
    ET.SubElement(package, f"{{{OPF_NS}}}spine")
    if book.cover:
        guide = ET.SubElement(package, f"{{{OPF_NS}}}guide")
        ET.SubElement(
            guide,
            f"{{{OPF_NS}}}reference",
            {"type": "cover", "title": "Cover", "href": book.cover.name},
        )
    ET.indent(package)
    return bytes(ET.tostring(package, encoding="utf-8", xml_declaration=True)) + b"\n"
