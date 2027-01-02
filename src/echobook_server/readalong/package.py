"""An EPUB's package document, read for serving and syncing: the manifest (paths, media types,
media overlays) and the spine. Everything goes through `metadata.safety` (capped zip reads,
defusedxml)."""

import posixpath
from dataclasses import dataclass, field

from ..metadata.epub import _Manifest, _opf_path
from ..metadata.safety import SafeZip, local


@dataclass(frozen=True)
class SpineItem:
    idref: str
    href: str  # entry path inside the EPUB
    linear: bool
    media_overlay: str | None  # manifest id of its SMIL document


@dataclass
class Package:
    opf: str
    items: dict[str, dict[str, str]]  # manifest id -> attributes, with `path`
    spine: list[SpineItem] = field(default_factory=list)

    def media_types(self) -> dict[str, str]:
        """Entry path -> declared media type."""
        return {i["path"]: i.get("media-type", "") for i in self.items.values() if "path" in i}

    def spine_index(self, href: str) -> int | None:
        path = href.split("#", 1)[0]
        for index, item in enumerate(self.spine):
            if item.href == path:
                return index
        folded = path.casefold()
        for index, item in enumerate(self.spine):
            if item.href.casefold() == folded:
                return index
        return None


def read_package(archive: SafeZip) -> Package:
    """Raises metadata.safety.ExtractionError when the EPUB has no readable package."""
    opf = _opf_path(archive)
    root = archive.read_xml(opf)
    manifest = _Manifest(root, posixpath.dirname(opf))
    package = Package(opf=opf, items=manifest.by_id)
    spine = next((e for e in root if local(e.tag) == "spine"), None)
    if spine is None:
        return package
    for element in spine:
        if local(element.tag) != "itemref":
            continue
        idref = element.get("idref", "")
        item = manifest.by_id.get(idref)
        if item is None:
            continue
        found = archive.find(item["path"]) or item["path"]
        package.spine.append(
            SpineItem(
                idref=idref,
                href=found,
                linear=element.get("linear", "yes") != "no",
                media_overlay=item.get("media-overlay") or None,
            )
        )
    return package
