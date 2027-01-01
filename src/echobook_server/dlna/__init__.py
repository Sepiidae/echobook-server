"""DLNA/UPnP MediaServer: TVs, speakers and DLNA apps on the LAN browse and play shared repos.

Off by default, at two levels: ECHOBOOK_DLNA_ENABLED for the server and `repo.dlna_enabled` for
each repo (`config.dlna_shares_repo`). DLNA clients can't authenticate, so it listens only on LAN
interfaces, on its own port, answers only private addresses, and serves media by unguessable token.
"""

from .provider import (
    Art,
    BytesSource,
    Chapter,
    Container,
    ContainerKind,
    ContentProvider,
    InMemoryProvider,
    Item,
    MediaKind,
    MediaSource,
    Page,
    SortKey,
)
from .server import DlnaServer, start_if_enabled

__all__ = [
    "Art",
    "BytesSource",
    "Chapter",
    "Container",
    "ContainerKind",
    "ContentProvider",
    "DlnaServer",
    "InMemoryProvider",
    "Item",
    "MediaKind",
    "MediaSource",
    "Page",
    "SortKey",
    "start_if_enabled",
]
