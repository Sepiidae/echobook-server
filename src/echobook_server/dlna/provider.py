"""What the DLNA server shows: a tree of containers and items, supplied by a `ContentProvider`.

The DLNA server never touches the database or storage itself. A provider answers three questions:
what is this object, what are its children (a page of them, sorted), and how do I read this media.
It hands out plain ids; the server turns them into tokenized URLs for the network.

**A provider must only expose repos that DLNA shares** (`config.dlna_shares_repo`: the server and
the repo both allow it). Everything under a hidden repo, media included, must look like it does not
exist: `get` and `open` return None.

`InMemoryProvider` is a complete provider for tests and examples. The ingest work implements one
against the book tables.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from ..config import Settings, dlna_shares_repo

ROOT_ID = "0"  # ContentDirectory's root container is always "0"; its parent is "-1"
ROOT_PARENT_ID = "-1"


class ContainerKind(StrEnum):
    ROOT = "root"
    REPO = "repo"
    AUTHOR = "author"
    SERIES = "series"
    BOOK = "book"
    FOLDER = "folder"  # anything else, such as "All books" or a comic's pages


class MediaKind(StrEnum):
    AUDIO = "audio"  # an audiobook file (a whole book, or one part of it)
    COVER = "cover"  # a book cover
    PAGE = "page"  # a comic or PDF page rendered as an image


@dataclass(frozen=True)
class Chapter:
    title: str
    start: float  # seconds from the start of the file


@dataclass(frozen=True)
class Art:
    """An image the server can serve: its media id (for `open`) and type."""

    media_id: str
    mime_type: str


@dataclass(frozen=True)
class Container:
    id: str
    parent_id: str
    title: str
    kind: ContainerKind = ContainerKind.FOLDER
    child_count: int | None = None
    creator: str | None = None
    art: Art | None = None


@dataclass(frozen=True)
class Item:
    id: str
    parent_id: str
    title: str
    kind: MediaKind
    mime_type: str
    size: int  # bytes
    media_id: str = ""  # what `open` takes; the item's id when empty
    duration: float | None = None  # seconds (audio)
    creator: str | None = None  # author
    album: str | None = None  # book title, for a part of a book
    track_number: int | None = None  # part or page number
    date: str | None = None  # ISO 8601 date
    resolution: tuple[int, int] | None = None  # width, height (images)
    chapters: tuple[Chapter, ...] = ()
    art: Art | None = None

    @property
    def media(self) -> str:
        return self.media_id or self.id


Node = Container | Item


@dataclass(frozen=True)
class SortKey:
    field: str  # a DIDL property: dc:title, dc:creator, dc:date, upnp:album, ...
    descending: bool = False


@dataclass(frozen=True)
class Page:
    nodes: Sequence[Node]
    total: int  # how many children there are in all, not just in this page


@runtime_checkable
class MediaSource(Protocol):
    """Bytes to serve. `read` yields bytes `start` to `end` inclusive."""

    @property
    def mime_type(self) -> str: ...

    @property
    def size(self) -> int: ...

    def read(self, start: int, end: int) -> AsyncIterator[bytes]: ...


@runtime_checkable
class ContentProvider(Protocol):
    async def system_update_id(self) -> int:
        """A number that changes whenever anything visible changes, so clients refresh."""
        ...

    async def get(self, object_id: str) -> Node | None:
        """The object, or None if it doesn't exist or isn't shared. `ROOT_ID` always exists."""
        ...

    async def children(
        self, object_id: str, offset: int, limit: int | None, sort: Sequence[SortKey]
    ) -> Page:
        """A page of a container's children, sorted by `sort` (then in the provider's order)."""
        ...

    async def open(self, media_id: str) -> MediaSource | None:
        """The media for an item's `media` or an `Art.media_id`, or None if not shared."""
        ...


# Properties the server can ask a provider to sort by (see GetSortCapabilities).
SORT_FIELDS = ("dc:title", "dc:creator", "dc:date", "upnp:album", "upnp:originalTrackNumber")


def sort_value(node: Node, name: str) -> tuple[int, str | int]:
    """A sort key for one property. Missing values sort last."""
    value: str | int | None
    if name == "dc:title":
        value = node.title.casefold()
    elif name == "dc:creator":
        value = node.creator.casefold() if node.creator else None
    elif name == "dc:date":
        value = node.date if isinstance(node, Item) else None
    elif name == "upnp:album":
        value = node.album.casefold() if isinstance(node, Item) and node.album else None
    elif name == "upnp:originalTrackNumber":
        value = node.track_number if isinstance(node, Item) else None
    else:
        raise ValueError(name)
    return (1, "") if value is None else (0, value)


def sort_nodes(nodes: Sequence[Node], sort: Sequence[SortKey]) -> list[Node]:
    """Stable sort by each key in turn (last key first), as a provider without a database would."""
    result = list(nodes)
    for key in reversed(sort):
        result.sort(key=lambda node: sort_value(node, key.field), reverse=key.descending)
    return result


@dataclass
class BytesSource:
    mime_type: str
    data: bytes
    chunk: int = 64 * 1024

    @property
    def size(self) -> int:
        return len(self.data)

    async def read(self, start: int, end: int) -> AsyncIterator[bytes]:
        for offset in range(start, end + 1, self.chunk):
            yield self.data[offset : min(offset + self.chunk, end + 1)]


@dataclass
class InMemoryProvider:
    """A provider over objects added in memory. Repos honour `dlna_shares_repo`."""

    settings: Settings
    update_id: int = 1
    _nodes: dict[str, Node] = field(default_factory=dict)
    _children: dict[str, list[str]] = field(default_factory=dict)
    _repo_shared: dict[str, bool] = field(default_factory=dict)
    _media: dict[str, tuple[str, BytesSource]] = field(default_factory=dict)  # id -> (owner, src)

    def __post_init__(self) -> None:
        self._nodes[ROOT_ID] = Container(ROOT_ID, ROOT_PARENT_ID, "EchoBook", ContainerKind.ROOT)

    def _add(self, node: Node) -> None:
        if node.parent_id not in self._nodes:
            raise KeyError(f"unknown parent {node.parent_id}")
        self._nodes[node.id] = node
        self._children.setdefault(node.parent_id, []).append(node.id)
        self.update_id += 1

    def add_repo(self, repo_id: str, title: str, *, dlna_enabled: bool) -> Container:
        repo = Container(repo_id, ROOT_ID, title, ContainerKind.REPO)
        self._add(repo)
        self._repo_shared[repo_id] = dlna_enabled
        return repo

    def add(self, node: Node, data: bytes | None = None) -> Node:
        self._add(node)
        if isinstance(node, Item):
            self._media[node.media] = (node.id, BytesSource(node.mime_type, data or b""))
        return node

    def add_art(self, owner_id: str, art: Art, data: bytes) -> None:
        self._media[art.media_id] = (owner_id, BytesSource(art.mime_type, data))

    def _visible(self, object_id: str) -> bool:
        node = self._nodes.get(object_id)
        while node is not None and node.id != ROOT_ID:
            if node.id in self._repo_shared:
                return dlna_shares_repo(self.settings, self._repo_shared[node.id])
            node = self._nodes.get(node.parent_id)
        return node is not None

    def _with_count(self, node: Node) -> Node:
        if isinstance(node, Container):
            count = sum(1 for c in self._children.get(node.id, []) if self._visible(c))
            return Container(
                node.id, node.parent_id, node.title, node.kind, count, node.creator, node.art
            )
        return node

    async def system_update_id(self) -> int:
        return self.update_id

    async def get(self, object_id: str) -> Node | None:
        if not self._visible(object_id):
            return None
        return self._with_count(self._nodes[object_id])

    async def children(
        self, object_id: str, offset: int, limit: int | None, sort: Sequence[SortKey]
    ) -> Page:
        if not self._visible(object_id):
            return Page([], 0)
        kids = [self._nodes[c] for c in self._children.get(object_id, []) if self._visible(c)]
        kids = sort_nodes(kids, sort)
        end = None if limit is None else offset + limit
        return Page([self._with_count(n) for n in kids[offset:end]], len(kids))

    async def open(self, media_id: str) -> MediaSource | None:
        entry = self._media.get(media_id)
        if entry is None or not self._visible(entry[0]):
            return None
        return entry[1]
