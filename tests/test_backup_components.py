import pytest

from echobook_server.backup.components import DEFAULT_COMPONENTS, Component, select_components


def test_default_excludes_media() -> None:
    assert Component.MEDIA not in select_components(None)
    assert select_components(None) == DEFAULT_COMPONENTS


def test_database_always_included() -> None:
    assert select_components(["covers"]) == {Component.DATABASE, Component.COVERS}


def test_unknown_component_rejected() -> None:
    with pytest.raises(ValueError):
        select_components(["everything"])
