"""The DLNA provider over the book tables: only shared repos and ready audiobooks appear, media
reads the stored bytes, and nothing hidden can be reached by id."""

import uuid
from typing import Any

from echobook_server.dlna.provider import (
    ROOT_ID,
    Container,
    ContainerKind,
    ContentProvider,
    Item,
    MediaKind,
    SortKey,
)
from echobook_server.services.dlna import LibraryProvider

from . import metadata_builders as b
from . import test_ingest
from .test_ingest import World

fast = test_ingest.fast
world = test_ingest.world


def _provider(world: World, server_on: bool = True) -> LibraryProvider:
    settings = world.settings.model_copy(update={"dlna_enabled": server_on})
    state = world.client.app.state  # type: ignore[attr-defined]
    return LibraryProvider(settings, state.sessionmaker, state.box)


def _call(world: World, fn: Any, *args: Any) -> Any:
    return world.client.portal.call(fn, *args)  # type: ignore[attr-defined]


def _share(world: World, on: bool) -> None:
    response = world.client.patch(
        f"/api/v1/repos/{world.repo}", headers=world.h("ann"), json={"dlna_enabled": on}
    )
    assert response.status_code == 200, response.text


async def _read(provider: LibraryProvider, media: str, start: int, end: int) -> bytes:
    source = await provider.open(media)
    assert source is not None
    return b"".join([chunk async for chunk in source.read(start, end)])


def test_the_library_as_a_dlna_tree(world: World) -> None:
    audio = world.add_book([("x/01.mp3", b.mp3(100)), ("x/02.mp3", b.mp3(160))], name="Dune")
    single = world.add_book([("a.m4b", b.m4b())])
    world.add_book([("a.epub", b.epub3())])  # not audio: not listed
    provider = _provider(world)
    assert isinstance(provider, ContentProvider)
    assert world.client.app.state.dlna_provider is not None  # type: ignore[attr-defined]

    # Hidden until the repo opts in.
    assert _call(world, provider.children, ROOT_ID, 0, None, []).total == 0
    assert _call(world, provider.get, f"r:{world.repo}") is None
    assert _call(world, provider.get, f"b:{audio}") is None
    before = _call(world, provider.system_update_id)
    _share(world, True)
    assert _call(world, provider.system_update_id) != before

    root = _call(world, provider.get, ROOT_ID)
    assert isinstance(root, Container) and root.child_count == 1
    (repo,) = _call(world, provider.children, ROOT_ID, 0, None, []).nodes
    assert repo.kind == ContainerKind.REPO and repo.child_count == 2
    books = _call(world, provider.children, repo.id, 0, None, [SortKey("dc:title")])
    assert books.total == 2 and {n.id for n in books.nodes} == {f"b:{audio}", f"b:{single}"}
    page = _call(world, provider.children, repo.id, 1, 1, [SortKey("dc:title", True)])
    assert page.total == 2 and len(page.nodes) == 1

    book = _call(world, provider.get, f"b:{audio}")
    assert book.kind == ContainerKind.BOOK and book.child_count == 2 and book.art is not None
    tracks = _call(world, provider.children, book.id, 0, None, []).nodes
    assert [t.track_number for t in tracks] == [1, 2]
    first = tracks[0]
    assert isinstance(first, Item) and first.kind == MediaKind.AUDIO
    assert first.mime_type == "audio/mpeg" and first.album == book.title
    assert _call(world, provider.get, first.id) == first

    data = b.mp3(100)
    assert first.size == len(data)
    assert _call(world, _read, provider, first.media, 0, len(data) - 1) == data
    assert _call(world, _read, provider, first.media, 10, 19) == data[10:20]
    cover = _call(world, provider.open, book.art.media_id)
    assert cover is not None and cover.mime_type.startswith("image/")

    # Off again (by the repo or the server): every id looks missing, media included.
    for hidden in (_provider(world, server_on=False), None):
        if hidden is None:
            _share(world, False)
            hidden = provider
        assert _call(world, hidden.children, ROOT_ID, 0, None, []).total == 0
        assert _call(world, hidden.get, book.id) is None
        assert _call(world, hidden.get, first.id) is None
        assert _call(world, hidden.open, first.media) is None
        assert _call(world, hidden.open, book.art.media_id) is None
        assert _call(world, hidden.children, book.id, 0, None, []).total == 0


def test_dlna_ids_that_are_wrong_or_not_audio(world: World) -> None:
    epub = world.add_book([("a.epub", b.epub3())])
    _share(world, True)
    provider = _provider(world)
    (file,) = world.book(epub)["files"]
    for bad in ("", "x", "b:", "b:nope", f"z:{uuid.uuid4()}", f"b:{uuid.uuid4()}", f"b:{epub}"):
        assert _call(world, provider.get, bad) is None
    assert _call(world, provider.open, f"f:{file['id']}") is None  # an ebook isn't DLNA media
    assert _call(world, provider.open, "../../etc/passwd") is None
    assert _call(world, provider.children, "nope", 0, None, []).total == 0
