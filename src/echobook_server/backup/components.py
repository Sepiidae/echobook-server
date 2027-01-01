"""What a backup contains. The admin picks components so backups stay a sane size."""

from collections.abc import Iterable
from enum import StrEnum


class Component(StrEnum):
    DATABASE = "database"  # always included: one NDJSON file per table, portable across databases
    SETTINGS = "settings"
    SIDECARS = "sidecars"  # metadata.opf files
    COVERS = "covers"
    MEDIA = "media"  # the books and audio themselves; large, off by default


DEFAULT_COMPONENTS = frozenset({Component.DATABASE, Component.SETTINGS, Component.SIDECARS})


def select_components(requested: Iterable[str] | None) -> frozenset[Component]:
    """Turn a user's choice into a component set. The database is always included."""
    if requested is None:
        return DEFAULT_COMPONENTS
    chosen = {Component(name) for name in requested}
    chosen.add(Component.DATABASE)
    return frozenset(chosen)
