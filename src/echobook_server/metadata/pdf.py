"""PDF: the info dictionary, XMP metadata, the outline and the page count (pypdf, BSD-3-Clause).

XMP is parsed here with defusedxml rather than through pypdf, whose XMP reader uses the standard
library's minidom."""

import logging
import re
from typing import IO, Any
from xml.etree.ElementTree import Element

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject, StreamObject

from . import text
from .model import Confidence, Cover, Extracted, FieldSource, TocEntry
from .safety import Budget, Deadline, ExtractionError, Limits, local, parse_xml, text_of

INFO = "pdf-info"
XMP = "pdf-xmp"

# Titles that PDF producers write when nobody set one.
_JUNK_TITLE = re.compile(
    r"^(untitled|microsoft word|microsoft powerpoint|document\d*|title|\s*)$|\.(docx?|pdf|rtf|odt|"
    r"indd|tex|dvi|pptx?|qxd)$|^microsoft (word|powerpoint|excel) - ",
    re.IGNORECASE,
)

logging.getLogger("pypdf").setLevel(logging.ERROR)


def _resolve(value: Any) -> Any:
    depth = 0
    while isinstance(value, IndirectObject) and depth < 32:
        value = value.get_object()
        depth += 1
    return value


def _info(out: Extracted, reader: PdfReader) -> None:
    info = reader.metadata
    if info is None:
        return
    title = text.clean(info.title)
    if title and not _JUNK_TITLE.search(title):
        out.offer("title", title, INFO, Confidence.EMBEDDED_WEAK)
    author = text.clean(info.author)
    if author:
        people = [text.person(n, "aut") for n in text.split_people(author)]
        out.offer("authors", people, INFO, Confidence.EMBEDDED_WEAK)
    subject = text.clean(info.subject)
    if subject:
        out.offer("description", subject, INFO, Confidence.EMBEDDED_WEAK - 0.1)
    keywords = text.clean(info.get("/Keywords"))
    if keywords:
        subjects = [k.strip() for k in re.split(r"[;,]", keywords) if k.strip()]
        out.offer("subjects", subjects[:50], INFO, Confidence.EMBEDDED_WEAK - 0.1)
    created = info.get("/CreationDate")
    if isinstance(created, str):
        date, year = text.date(created)
        # A creation date is when the file was made, often not the publication date.
        out.offer("date", date, INFO, Confidence.DERIVED - 0.2)
        out.offer("year", year, INFO, Confidence.DERIVED - 0.2)


def _xmp_values(root: Element, name: str) -> list[str]:
    """Values of a dc:<name> property: plain text or an rdf:Alt/Seq/Bag of rdf:li."""
    values: list[str] = []
    for element in root.iter():
        if local(element.tag) != name:
            continue
        items = [li for li in element.iter() if local(li.tag) == "li"]
        if items:
            values.extend(v for li in items if (v := text_of(li)))
        elif value := text_of(element):
            values.append(value)
    return values


def _xmp(out: Extracted, reader: PdfReader, limits: Limits, budget: Budget) -> None:
    root_obj = _resolve(reader.trailer.get("/Root"))
    if not isinstance(root_obj, DictionaryObject):
        return
    stream = _resolve(root_obj.get("/Metadata"))
    if not isinstance(stream, StreamObject):
        return
    raw_length = _resolve(stream.get("/Length", 0))
    if isinstance(raw_length, int) and raw_length > limits.max_xml_bytes:
        out.warn("PDF XMP metadata is too large; ignored")
        return
    data = stream.get_data()
    budget.take(len(data))
    if len(data) > limits.max_xml_bytes:
        out.warn("PDF XMP metadata is too large; ignored")
        return
    try:
        root = parse_xml(data.strip())
    except ExtractionError as exc:
        out.warn(f"PDF XMP metadata: {exc}")
        return
    conf = Confidence.EMBEDDED - 0.05
    titles = _xmp_values(root, "title")
    if titles and not _JUNK_TITLE.search(titles[0]):
        out.offer("title", text.clean(titles[0]), XMP, conf)
    creators = _xmp_values(root, "creator")
    out.offer("authors", [text.person(c, "aut") for c in creators], XMP, conf)
    langs = _xmp_values(root, "language")
    if langs:
        out.offer("language", text.language(langs[0]), XMP, conf)
    publishers = _xmp_values(root, "publisher")
    if publishers:
        out.offer("publisher", text.clean(publishers[0]), XMP, conf)
    descriptions = _xmp_values(root, "description")
    if descriptions:
        out.offer("description", text.strip_html(descriptions[0]), XMP, conf)
    out.offer("subjects", list(dict.fromkeys(_xmp_values(root, "subject")))[:50], XMP, conf)
    dates = _xmp_values(root, "date")
    if dates:
        date, year = text.date(dates[0])
        out.offer("date", date, XMP, conf)
        out.offer("year", year, XMP, conf)
    for ident in _xmp_values(root, "identifier") + _xmp_values(root, "isbn"):
        found = text.isbn(ident)
        if found:
            out.offer_identifier("isbn", found, XMP, conf)
        elif ident.lower().startswith(("doi:", "urn:doi:")):
            out.offer_identifier("doi", ident.split(":", 1)[-1].removeprefix("doi:"), XMP, conf)


def _outline(reader: PdfReader, limits: Limits, deadline: Deadline) -> list[TocEntry]:
    entries: list[TocEntry] = []

    def walk(items: list[Any], level: int) -> None:
        if level >= limits.max_depth:
            return
        for item in items:
            deadline.check()
            if len(entries) >= limits.max_toc_entries:
                return
            if isinstance(item, list):
                walk(item, level + 1)
                continue
            title = text.clean(getattr(item, "title", None))
            if not title:
                continue
            page: int | None
            try:
                number = reader.get_destination_page_number(item)
                page = number + 1 if number is not None and number >= 0 else None
            except (PyPdfError, KeyError, ValueError, TypeError, AttributeError):
                page = None
            entries.append(TocEntry(title=title, level=level, page=page))

    walk(reader.outline, 0)
    return entries


def _first_page_image(reader: PdfReader, limits: Limits, budget: Budget) -> Cover | None:
    """The largest JPEG drawn on the first page, as stored (no decoding). Scanned books and most
    comics-as-PDF have one; rendering vector pages is left to the cover job."""
    page = reader.pages[0]
    resources = _resolve(page.get("/Resources"))
    if not isinstance(resources, DictionaryObject):
        return None
    xobjects = _resolve(resources.get("/XObject"))
    if not isinstance(xobjects, DictionaryObject):
        return None
    best: tuple[int, bytes, str] | None = None
    for ref in list(xobjects.values())[:200]:
        image = _resolve(ref)
        if not isinstance(image, StreamObject) or image.get("/Subtype") != "/Image":
            continue
        filters = _resolve(image.get("/Filter"))
        if isinstance(filters, ArrayObject):
            filters = filters[-1] if len(filters) == 1 else None
        media_type = (
            {
                NameObject("/DCTDecode"): "image/jpeg",
                NameObject("/JPXDecode"): "image/jp2",
            }.get(filters)
            if isinstance(filters, NameObject)
            else None
        )
        if media_type is None:
            continue
        width = _resolve(image.get("/Width", 0))
        height = _resolve(image.get("/Height", 0))
        area = int(width) * int(height) if isinstance(width, int) and isinstance(height, int) else 0
        data = image._data  # the encoded stream: a complete JPEG or JPEG 2000 file
        if not isinstance(data, bytes) or len(data) > limits.max_entry_bytes:
            continue
        if best is None or area > best[0]:
            best = (area, data, media_type)
    if best is None:
        return None
    budget.take(len(best[1]))
    return Cover(data=best[1], media_type=best[2], source="pdf:first-page-image")


def extract_pdf(
    out: Extracted, fh: IO[bytes], limits: Limits, budget: Budget, deadline: Deadline
) -> None:
    fh.seek(0)
    try:
        reader = PdfReader(fh, strict=False)
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    out.warn("PDF is encrypted with a password; metadata not read")
                    return
            except (PyPdfError, NotImplementedError, ValueError) as exc:
                out.warn(f"PDF is encrypted and could not be opened ({exc})")
                return
    except (PyPdfError, ValueError, KeyError, TypeError, OSError) as exc:
        raise ExtractionError(f"not a readable PDF ({exc})") from exc
    deadline.check()

    for name in ("info dictionary", "XMP metadata"):
        try:
            if name == "info dictionary":
                _info(out, reader)
            else:
                _xmp(out, reader, limits, budget)
        except ExtractionError:
            raise
        except Exception as exc:  # pypdf raises many types on damaged files
            out.warn(f"PDF {name} unreadable ({type(exc).__name__})")
        deadline.check()

    try:
        out.page_count = len(reader.pages)
        out.sources["page_count"] = FieldSource(source="pdf", confidence=1.0)
    except Exception as exc:
        out.warn(f"PDF page tree unreadable ({type(exc).__name__})")
        return
    deadline.check()

    try:
        toc = _outline(reader, limits, deadline)
        if toc:
            out.toc = toc
            out.sources["toc"] = FieldSource(source="pdf-outline", confidence=Confidence.EMBEDDED)
    except ExtractionError:
        raise
    except Exception as exc:
        out.warn(f"PDF outline unreadable ({type(exc).__name__})")

    if out.page_count:
        try:
            cover = _first_page_image(reader, limits, budget)
        except ExtractionError:
            raise
        except Exception as exc:
            out.warn(f"PDF first page unreadable ({type(exc).__name__})")
            cover = None
        if cover is not None:
            out.cover = cover
            out.sources["cover"] = FieldSource(source=cover.source, confidence=Confidence.DERIVED)
