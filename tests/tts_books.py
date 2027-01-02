"""Small EPUBs with real chapter text, for the audiobook tests."""

from . import metadata_builders as b

OPF = """<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:uuid:7b0c0f5e-0000-4000-8000-00000000tts1</dc:identifier>
    <dc:title>The Spoken Word</dc:title>
    <dc:creator>Ada Reader</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest>
    {nav_item}
    <item id="toc" href="toc.xhtml" media-type="application/xhtml+xml"/>
    <item id="c1" href="text/one.xhtml" media-type="application/xhtml+xml"/>
    <item id="c2" href="text/two.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="toc"/><itemref idref="c1"/><itemref idref="c2"/></spine>
</package>"""

NAV = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<nav epub:type="toc"><ol>
  <li><a href="toc.xhtml">Contents</a></li>
  <li><a href="text/one.xhtml">The Beginning</a></li>
  <li><a href="text/one.xhtml#middle">The Middle</a></li>
  <li><a href="text/two.xhtml">The End</a></li>
</ol></nav></body></html>"""

TOC_PAGE = b"""<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Contents</title></head>
<body><h1>Contents</h1><p>The Beginning</p><p>The Middle</p><p>The End</p></body></html>"""

ONE = b"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title>
<style>p { color: red }</style></head>
<body><h1>One</h1>
<p>It was a bright cold day in April.</p>
<p>The clocks were   striking thirteen.</p>
<h2 id="middle">Two</h2><p>Halfway there &amp; still going.</p>
<script>var ignored = 1;</script>
</body></html>"""

TWO = b"""<html xmlns="http://www.w3.org/1999/xhtml"><body>
<h1>Three</h1><p>And so it ended.</p><p>Quietly.</p></body></html>"""


# Without "The End": "The Middle" then runs from one.xhtml#middle to the end of two.xhtml.
NAV_NO_END = NAV.replace(b'  <li><a href="text/two.xhtml">The End</a></li>\n', b"")


def epub(with_nav: bool = True, nav: bytes = NAV) -> bytes:
    nav_item = (
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        if with_nav
        else ""
    )
    entries = [
        ("mimetype", b"application/epub+zip"),
        ("META-INF/container.xml", b.CONTAINER),
        ("OEBPS/content.opf", OPF.format(nav_item=nav_item).encode()),
        ("OEBPS/toc.xhtml", TOC_PAGE),
        ("OEBPS/text/one.xhtml", ONE),
        ("OEBPS/text/two.xhtml", TWO),
        ("OEBPS/images/cover.jpg", b.JPEG),
    ]
    if with_nav:
        entries.append(("OEBPS/nav.xhtml", nav))
    return b.zip_bytes(entries, stored_first=True)
