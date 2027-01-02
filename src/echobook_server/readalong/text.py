"""The plain text of one spine item (an XHTML document), counted the way the native clients count
it (`echobook-reader`'s `content::chapter_from_xhtml`), so character offsets mean the same thing
on the server and in every client.

The plain text is the document's blocks (paragraphs, headings, list items...) with whitespace
collapsed inside each block, joined by a blank line. `<br>` is a line break inside its block,
`<pre>` keeps its text as written, and `<head>`, scripts and styles are skipped. Offsets are
Python string indices (Unicode code points), as the clients count characters.

The audiobook generator reads spine items through here, and the read-along builder's offsets for
generated audio point into this text.
"""

from dataclasses import dataclass, field
from html.parser import HTMLParser

SKIP = frozenset(
    {"head", "script", "style", "template", "noscript", "object", "embed", "iframe", "math"}
)
BLOCKS = frozenset(
    {
        "p", "div", "section", "article", "aside", "header", "footer", "nav", "main", "figure",
        "figcaption", "blockquote", "pre", "ul", "ol", "li", "dl", "dt", "dd", "table", "thead",
        "tbody", "tr", "td", "th", "caption", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
        "address", "center", "body",
    }
)  # fmt: skip
VOID = frozenset({"br", "hr", "img", "image", "meta", "link", "input", "col", "area", "wbr"})
HEADINGS = frozenset({"h1", "h2", "h3"})


@dataclass
class SpineText:
    text: str = ""
    ids: dict[str, int] = field(default_factory=dict)  # element id -> offset of its text
    title: str = ""  # the document's <title>
    heading: str = ""  # its first h1-h3


def _local(tag: str) -> str:
    return tag.lower().rsplit(":", 1)[-1]


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out = SpineText()
        self.parts: list[str] = []
        self.chars = 0
        self.block: list[str] = []
        self.block_chars = 0
        self.pending: list[tuple[str, int]] = []
        self.space = False
        self.stack: list[str] = []
        self.skip = 0
        self.pre = 0
        self.in_title = False
        self.heading: list[str] | None = None

    # -- text ------------------------------------------------------------------------------

    def _push_text(self, raw: str, verbatim: bool) -> None:
        if verbatim:
            out = raw
        else:
            pieces: list[str] = []
            for char in raw:
                if char.isspace():
                    self.space = True
                else:
                    if self.space and self.block_chars + len(pieces) > 0:
                        pieces.append(" ")
                    self.space = False
                    pieces.append(char)
            out = "".join(pieces)
        if out:
            self.block.append(out)
            self.block_chars += len(out)

    def _flush(self) -> None:
        self.space = False
        text = "".join(self.block).rstrip(" \n")
        self.block = []
        if not text:
            self.block_chars = 0
            self.pending = [(name, 0) for name, _ in self.pending]
            return
        self.block_chars = 0
        self._push_block(text)

    def _push_block(self, text: str) -> None:
        length = len(text)
        if length and self.parts:
            self.parts.append("\n\n")
            self.chars += 2
        start = self.chars
        for name, local in self.pending:
            self.out.ids.setdefault(name, start + min(local, length))
        self.pending = []
        self.parts.append(text)
        self.chars += length

    # -- elements --------------------------------------------------------------------------

    def _open(self, name: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if name == "title":
            self.in_title = True
        if self.skip or name in SKIP:
            if name not in VOID:
                self.skip += 1
            return
        element_id = values.get("id")
        if element_id:
            gap = 1 if self.space and self.block_chars > 0 else 0
            self.pending.append((element_id, self.block_chars + gap))
        if name in ("img", "image"):
            if values.get("src") or values.get("xlink:href") or values.get("href"):
                self._flush()
                self._push_block("")
            return
        if name == "br":
            self._push_text("\n", True)
            self.space = False
            return
        if name == "hr":
            self._flush()
            self._push_block("")
            return
        if name in VOID:
            return
        if name in BLOCKS:
            self._flush()
        if name == "pre":
            self.pre += 1
        if name in HEADINGS and not self.out.heading and self.heading is None:
            self.heading = []
        self.stack.append(name)

    def _close(self, name: str) -> None:
        if name == "title":
            self.in_title = False
        if self.skip:
            if name in SKIP or name not in VOID:
                self.skip -= 1
            return
        if name not in self.stack:
            return  # a stray end tag
        while self.stack:
            top = self.stack.pop()
            if top == "pre":
                self.pre = max(0, self.pre - 1)
            if top in BLOCKS:
                self._flush()
            if top in HEADINGS and self.heading is not None:
                self.out.heading = " ".join("".join(self.heading).split())
                self.heading = None
            if top == name:
                break

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open(_local(tag), attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = _local(tag)
        self._open(name, attrs)
        if name not in VOID:
            self._close(name)

    def handle_endtag(self, tag: str) -> None:
        self._close(_local(tag))

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.out.title += data
        if self.skip:
            return
        self._push_text(data, self.pre > 0)
        if self.heading is not None:
            self.heading.append(data)

    def finish(self) -> SpineText:
        self.close()
        while self.stack:
            self._close(self.stack[-1])
        self._flush()
        for name, _ in self.pending:
            self.out.ids.setdefault(name, self.chars)
        self.out.text = "".join(self.parts)
        self.out.title = " ".join(self.out.title.split())
        return self.out


def spine_text(data: bytes) -> SpineText:
    """The plain text of an XHTML document, with the offset of every element id."""
    builder = _Builder()
    builder.feed(data.decode("utf-8", "replace"))
    return builder.finish()
