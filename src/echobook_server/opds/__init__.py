"""The OPDS catalog the server publishes: one feed model, rendered as OPDS 1.2 (Atom XML) or
OPDS 2.0 (JSON). The routes are in api/opds.py; the parser for other people's catalogs is
catalogs/opds.py."""

from .feed import (
    ACQUISITION,
    ATOM_ACQUISITION,
    ATOM_ENTRY,
    ATOM_NAVIGATION,
    OPDS2,
    OPENSEARCH_TYPE,
    Contributor,
    Feed,
    Link,
    NavItem,
    Page,
    Publication,
)
from .render import atom, json_feed, opensearch

__all__ = [
    "ACQUISITION",
    "ATOM_ACQUISITION",
    "ATOM_ENTRY",
    "ATOM_NAVIGATION",
    "OPDS2",
    "OPENSEARCH_TYPE",
    "Contributor",
    "Feed",
    "Link",
    "NavItem",
    "Page",
    "Publication",
    "atom",
    "json_feed",
    "opensearch",
]
