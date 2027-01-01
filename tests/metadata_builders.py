"""Build small book files for the metadata tests, so no binaries are committed."""

import io
import struct
import zipfile
import zlib
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, StreamObject

JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    + b"\x00" * 16
    + (b"\xff\xd9")
)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


# --- EPUB ---------------------------------------------------------------------------------------

CONTAINER = b"""<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""

OPF3 = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:isbn:978-0-306-40615-7</dc:identifier>
    <dc:identifier>urn:uuid:12345678-1234-1234-1234-123456789abc</dc:identifier>
    <dc:title id="t1">The Left Hand of Darkness</dc:title>
    <meta refines="#t1" property="title-type">main</meta>
    <dc:title id="t2">A Novel</dc:title>
    <meta refines="#t2" property="title-type">subtitle</meta>
    <dc:creator id="c1">Ursula K. Le Guin</dc:creator>
    <meta refines="#c1" property="role" scheme="marc:relators">aut</meta>
    <meta refines="#c1" property="file-as">Le Guin, Ursula K.</meta>
    <dc:creator id="c2">George Guidall</dc:creator>
    <meta refines="#c2" property="role" scheme="marc:relators">nrt</meta>
    <dc:language>en-US</dc:language>
    <dc:publisher>Ace Books</dc:publisher>
    <dc:date>1969-03-01</dc:date>
    <dc:description>&lt;p&gt;A &lt;b&gt;classic&lt;/b&gt;.&lt;/p&gt;</dc:description>
    <dc:subject>Science Fiction</dc:subject>
    <dc:subject>Gender</dc:subject>
    <meta property="belongs-to-collection" id="s1">Hainish Cycle</meta>
    <meta refines="#s1" property="collection-type">series</meta>
    <meta refines="#s1" property="group-position">4</meta>
    <meta property="dcterms:modified">2020-01-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"
          media-overlay="mo1"/>
    <item id="mo1" href="ch1.smil" media-type="application/smil+xml"/>
    <item id="img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>
  </manifest>
  <spine><itemref idref="c1"/></spine>
</package>"""

NAV = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body>
  <nav epub:type="landmarks"><ol><li><a href="text/ch1.xhtml">Start</a></li></ol></nav>
  <nav epub:type="toc"><ol>
    <li><a href="text/ch1.xhtml">One</a>
      <ol><li><a href="text/ch1.xhtml#s2">One, part two</a></li></ol>
    </li>
    <li><span>Two</span></li>
  </ol></nav>
</body></html>"""

OPF2 = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:identifier id="id" opf:scheme="ISBN">0-306-40615-2</dc:identifier>
    <dc:identifier opf:scheme="AMAZON">B00ABCDEFG</dc:identifier>
    <dc:title>Leviathan Wakes</dc:title>
    <dc:creator opf:role="aut" opf:file-as="Corey, James S. A.">James S. A. Corey</dc:creator>
    <dc:language>en</dc:language>
    <dc:date opf:event="publication">2011</dc:date>
    <meta name="calibre:series" content="The Expanse"/>
    <meta name="calibre:series_index" content="1.0"/>
    <meta name="cover" content="cover-img"/>
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
    <item id="cover-img" href="cover.png" media-type="image/png"/>
    <item id="c1" href="ch1.html" media-type="application/xhtml+xml"/>
  </manifest>
  <spine toc="ncx"><itemref idref="c1"/></spine>
</package>"""

NCX = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" "http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>
    <navPoint id="p1"><navLabel><text>Prologue</text></navLabel><content src="ch1.html"/>
      <navPoint id="p2"><navLabel><text>Holden</text></navLabel>
        <content src="ch1.html#h"/></navPoint>
    </navPoint>
  </navMap>
</ncx>"""


def zip_bytes(entries: list[tuple[str, bytes]], *, stored_first: bool = False) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for i, (name, data) in enumerate(entries):
            method = zipfile.ZIP_STORED if stored_first and i == 0 else zipfile.ZIP_DEFLATED
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=method)
    return buffer.getvalue()


def epub3() -> bytes:
    return zip_bytes(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", OPF3.encode()),
            ("OEBPS/nav.xhtml", NAV),
            ("OEBPS/text/ch1.xhtml", b"<html/>"),
            ("OEBPS/images/cover.jpg", JPEG),
        ],
        stored_first=True,
    )


def epub2(opf: str = OPF2) -> bytes:
    return zip_bytes(
        [
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", opf.encode()),
            ("OEBPS/toc.ncx", NCX),
            ("OEBPS/ch1.html", b"<html/>"),
            ("OEBPS/cover.png", PNG),
        ],
        stored_first=True,
    )


# --- Comics -------------------------------------------------------------------------------------

COMICINFO = b"""<?xml version="1.0"?>
<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <Title>The Judas Contract</Title>
  <Series>Teen Titans</Series>
  <Number>44</Number>
  <Summary>Terra's betrayal.</Summary>
  <Year>1984</Year><Month>7</Month>
  <Writer>Marv Wolfman</Writer>
  <Penciller>George Perez</Penciller>
  <Publisher>DC Comics</Publisher>
  <Genre>Superhero, Action</Genre>
  <LanguageISO>en</LanguageISO>
  <GTIN>9780306406157</GTIN>
  <Pages>
    <Page Image="0" Type="InnerCover"/>
    <Page Image="1" Type="FrontCover" Bookmark="Cover"/>
    <Page Image="2" Bookmark="Chapter 1"/>
  </Pages>
</ComicInfo>"""


def cbz(comicinfo: bytes | None = COMICINFO, extra: list[tuple[str, bytes]] | None = None) -> bytes:
    entries = [
        ("page10.jpg", JPEG + b"10"),
        ("page2.jpg", JPEG + b"2"),
        ("page1.jpg", JPEG + b"1"),
        ("__MACOSX/._page1.jpg", b"junk"),
    ]
    if comicinfo is not None:
        entries.append(("ComicInfo.xml", comicinfo))
    return zip_bytes(entries + (extra or []))


def rar4(entries: list[tuple[str, bytes]]) -> bytes:
    """A RAR 4 archive with stored (uncompressed) files: enough for libarchive to read."""

    def block(head_type: int, flags: int, body: bytes) -> bytes:
        rest = struct.pack("<BHH", head_type, flags, 7 + len(body)) + body
        return struct.pack("<H", zlib.crc32(rest) & 0xFFFF) + rest

    out = b"Rar!\x1a\x07\x00" + block(0x73, 0, b"\x00" * 6)
    for name, data in entries:
        raw_name = name.encode()
        body = struct.pack(
            "<IIBIIBBHI",
            len(data),
            len(data),
            3,  # Unix
            zlib.crc32(data),
            0x5A210000,  # DOS time, 2025
            20,
            0x30,  # stored
            len(raw_name),
            0o100644,
        )
        out += block(0x74, 0x8000, body + raw_name) + data
    return out + block(0x7B, 0x4000, b"")


# --- PDF ----------------------------------------------------------------------------------------

XMP = b"""<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">Structure and Interpretation</rdf:li></rdf:Alt>
   </dc:title>
   <dc:creator><rdf:Seq><rdf:li>Harold Abelson</rdf:li><rdf:li>Gerald Jay Sussman</rdf:li>
   </rdf:Seq></dc:creator>
   <dc:language><rdf:Bag><rdf:li>en</rdf:li></rdf:Bag></dc:language>
   <dc:publisher><rdf:Bag><rdf:li>MIT Press</rdf:li></rdf:Bag></dc:publisher>
   <dc:identifier>urn:isbn:9780306406157</dc:identifier>
   <dc:date><rdf:Seq><rdf:li>1985-07-01</rdf:li></rdf:Seq></dc:date>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""


def pdf(*, xmp: bytes | None = None, pages: int = 3, image: bool = True) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=300)
    writer.add_metadata(
        {"/Title": "Info Title", "/Author": "Jane Doe; John Roe", "/CreationDate": "D:20200102"}
    )
    part = writer.add_outline_item(title="Part One", page_number=0)
    writer.add_outline_item(title="Chapter 1", page_number=1, parent=part)
    writer.add_outline_item(title="Part Two", page_number=2)
    if xmp is not None:
        stream = StreamObject()
        stream._data = xmp
        stream.update(
            {
                NameObject("/Type"): NameObject("/Metadata"),
                NameObject("/Subtype"): NameObject("/XML"),
            }
        )
        writer._root_object[NameObject("/Metadata")] = writer._add_object(stream)
    if image:
        picture = StreamObject()
        picture._data = JPEG
        picture.update(
            {
                NameObject("/Type"): NameObject("/XObject"),
                NameObject("/Subtype"): NameObject("/Image"),
                NameObject("/Width"): NumberObject(10),
                NameObject("/Height"): NumberObject(20),
                NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                NameObject("/BitsPerComponent"): NumberObject(8),
                NameObject("/Filter"): NameObject("/DCTDecode"),
            }
        )
        resources = DictionaryObject(
            {
                NameObject("/XObject"): DictionaryObject(
                    {NameObject("/Im0"): writer._add_object(picture)}
                )
            }
        )
        writer.pages[0][NameObject("/Resources")] = resources
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# --- MP3 (ID3v2.4 with chapters) ----------------------------------------------------------------


def _syncsafe(n: int) -> bytes:
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _frame(frame_id: str, payload: bytes) -> bytes:
    return frame_id.encode() + _syncsafe(len(payload)) + b"\x00\x00" + payload


def _text_frame(frame_id: str, value: str) -> bytes:
    return _frame(frame_id, b"\x03" + value.encode())


def _txxx(description: str, value: str) -> bytes:
    return _frame("TXXX", b"\x03" + description.encode() + b"\x00" + value.encode())


def _chap(element: str, start_ms: int, end_ms: int, title: str) -> bytes:
    body = (
        element.encode() + b"\x00" + struct.pack(">IIII", start_ms, end_ms, 0xFFFFFFFF, 0xFFFFFFFF)
    )
    return _frame("CHAP", body + _text_frame("TIT2", title))


MP3_FRAME = b"\xff\xfb\x90\x64" + b"\x00" * 413  # MPEG-1 Layer III, 128 kbit/s, 44.1 kHz


def mp3(frames: int = 100) -> bytes:
    body = b"".join(
        [
            _text_frame("TIT2", "Track 1"),
            _text_frame("TALB", "The Hobbit"),
            _text_frame("TIT3", "There and Back Again"),
            _text_frame("TPE1", "J. R. R. Tolkien"),
            _text_frame("TCOM", "Andy Serkis"),
            _text_frame("TDRC", "2020-09-24"),
            _text_frame("TCON", "Fantasy"),
            _text_frame("TLAN", "en"),
            _txxx("ASIN", "B08HJ6GXLC"),
            _txxx("SERIES", "Middle-earth"),
            _txxx("SERIES-PART", "1"),
            _chap("ch0", 0, 1000, "An Unexpected Party"),
            _chap("ch1", 1000, 2612, "Roast Mutton"),
            _frame("APIC", b"\x00image/jpeg\x00\x03\x00" + JPEG),
        ]
    )
    return b"ID3\x04\x00\x00" + _syncsafe(len(body)) + body + MP3_FRAME * frames


# --- MP4 / M4B ----------------------------------------------------------------------------------


def box(kind: bytes, *children: bytes) -> bytes:
    body = b"".join(children)
    return struct.pack(">I", 8 + len(body)) + kind + body


def _full(kind: bytes, payload: bytes, version: int = 0) -> bytes:
    return box(kind, bytes([version, 0, 0, 0]) + payload)


def _ilst_item(kind: bytes, value: bytes, data_type: int = 1) -> bytes:
    return box(kind, box(b"data", struct.pack(">II", data_type, 0) + value))


def _custom(name: str, value: str) -> bytes:
    return box(
        b"----",
        _full(b"mean", b"com.apple.iTunes"),
        _full(b"name", name.encode()),
        box(b"data", struct.pack(">II", 1, 0) + value.encode()),
    )


def _tkhd(track_id: int) -> bytes:
    return _full(b"tkhd", struct.pack(">III", 0, 0, track_id) + b"\x00" * 68)


def _mdhd(timescale: int, duration: int) -> bytes:
    return _full(b"mdhd", struct.pack(">IIIIHH", 0, 0, timescale, duration, 0, 0))


def m4b(*, text_track: bool = True, nero: bool = False) -> bytes:
    titles = [b"Opening Credits", "Chapitre \u00e9".encode()]
    samples = [struct.pack(">H", len(t)) + t for t in titles]

    def build(chapter_offset: int) -> bytes:
        audio = box(
            b"trak",
            _tkhd(1),
            box(b"tref", box(b"chap", struct.pack(">I", 2))) if text_track else b"",
            box(b"mdia", _mdhd(44100, 44100 * 60)),
        )
        text = box(
            b"trak",
            _tkhd(2),
            box(
                b"mdia",
                _mdhd(1000, 60000),
                box(
                    b"minf",
                    box(
                        b"stbl",
                        _full(b"stts", struct.pack(">IIIII", 2, 1, 20000, 1, 40000)),
                        _full(
                            b"stsz", struct.pack(">IIII", 0, 2, len(samples[0]), len(samples[1]))
                        ),
                        _full(b"stsc", struct.pack(">IIII", 1, 1, 2, 1)),
                        _full(b"stco", struct.pack(">II", 1, chapter_offset)),
                    ),
                ),
            ),
        )
        ilst = box(
            b"ilst",
            _ilst_item(b"\xa9nam", b"Dune: Part 1"),
            _ilst_item(b"\xa9alb", b"Dune"),
            _ilst_item(b"\xa9ART", b"Frank Herbert"),
            _ilst_item(b"aART", b"Frank Herbert"),
            _ilst_item(b"\xa9nrt", b"Scott Brick, Orlagh Cassidy"),
            _ilst_item(b"\xa9day", b"2007"),
            _ilst_item(b"\xa9gen", b"Science Fiction"),
            _ilst_item(b"covr", JPEG, 13),
            _custom("ASIN", "B002V1OF70"),
            _custom("SERIES", "Dune"),
            _custom("SERIES-PART", "1"),
        )
        chpl = b""
        if nero:
            entries = b"".join(
                struct.pack(">QB", start * 10_000_000, len(t)) + t
                for start, t in ((0, b"Intro"), (30, b"Body"))
            )
            chpl = _full(b"chpl", b"\x00\x00\x00\x00" + bytes([2]) + entries, version=1)
        udta = box(
            b"udta",
            chpl,
            box(
                b"meta",
                b"\x00\x00\x00\x00",
                _full(b"hdlr", b"\x00" * 4 + b"mdir" + b"appl" + b"\x00" * 9),
                ilst,
            ),
        )
        mvhd = _full(b"mvhd", struct.pack(">IIII", 0, 0, 1000, 60000) + b"\x00" * 80)
        tracks = audio + (text if text_track else b"")
        return box(b"ftyp", b"M4B \x00\x00\x02\x00M4B mp42isom") + box(b"moov", mvhd, tracks, udta)

    head = build(0)
    head = build(len(head) + 8)
    return head + box(b"mdat", *samples)


# --- FLAC and Opus (Vorbis comments) ------------------------------------------------------------


def _vorbis_comments(comments: dict[str, str]) -> bytes:
    vendor = b"echobook-tests"
    body = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(comments))
    for key, value in comments.items():
        entry = f"{key}={value}".encode()
        body += struct.pack("<I", len(entry)) + entry
    return body


AUDIOBOOK_COMMENTS = {
    "TITLE": "Track",
    "ALBUM": "Pride and Prejudice",
    "ARTIST": "Jane Austen",
    "NARRATOR": "Rosamund Pike",
    "DATE": "2016",
    "LANGUAGE": "en",
    "CHAPTER001": "00:00:00.000",
    "CHAPTER001NAME": "Chapter One",
    "CHAPTER002": "00:00:05.500",
    "CHAPTER002NAME": "Chapter Two",
}


def flac(comments: dict[str, str] = AUDIOBOOK_COMMENTS) -> bytes:
    rate, channels, bits, samples = 44100, 1, 16, 44100 * 10
    info = struct.pack(">HH", 4096, 4096) + b"\x00\x00\x00" * 2
    packed = (rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | samples
    info += packed.to_bytes(8, "big") + b"\x00" * 16
    mime = b"image/jpeg"
    picture = (
        struct.pack(">II", 3, len(mime))
        + mime
        + struct.pack(">IIIIII", 0, 1, 1, 24, 0, len(JPEG))
        + JPEG
    )
    blocks = [(0, info), (4, _vorbis_comments(comments)), (6, picture)]
    out = b"fLaC"
    for i, (kind, data) in enumerate(blocks):
        last = 0x80 if i == len(blocks) - 1 else 0
        out += bytes([kind | last]) + len(data).to_bytes(3, "big") + data
    return out + b"\xff\xf8" + b"\x00" * 64


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def _ogg_page(payload: bytes, sequence: int, granule: int, header_type: int) -> bytes:
    segments = []
    remaining = len(payload)
    while remaining >= 255:
        segments.append(255)
        remaining -= 255
    segments.append(remaining)
    header = (
        b"OggS"
        + bytes([0, header_type])
        + struct.pack("<qIII", granule, 1, sequence, 0)
        + bytes([len(segments)])
        + bytes(segments)
    )
    page = header + payload
    crc = _ogg_crc(page)
    return page[:22] + struct.pack("<I", crc) + page[26:]


def opus(comments: dict[str, str] = AUDIOBOOK_COMMENTS) -> bytes:
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 312, 48000, 0, 0)
    tags = b"OpusTags" + _vorbis_comments(comments)
    return (
        _ogg_page(head, 0, 0, 2)
        + _ogg_page(tags, 1, 0, 0)
        + _ogg_page(b"\xf8" + b"\x00" * 40, 2, 48000 * 10 + 312, 4)
    )


def write(tmp: Path, name: str, data: bytes) -> Path:
    path = tmp / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path
