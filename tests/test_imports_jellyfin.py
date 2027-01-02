"""Jellyfin imports through the API: signing in once and keeping only the token, preview, the
import job (an album's files joined into one audiobook), progress into reading progress, re-sync
and dedupe. A fake Jellyfin (tests/imports/jellyfin_fake.py) stands in; nothing leaves."""

from typing import Any

import respx

from echobook_server.models import ImportConnection, ImportProgress

from .imports.jellyfin_fake import BASE, PASSWORD, TOKEN, WALDEN, mock_jellyfin
from .test_imports_api import World, db_rows, fast, roots, world

__all__ = ["fast", "roots", "world"]


def _sealed(world: World) -> dict[str, str]:
    from echobook_server.imports.connections import unseal
    from echobook_server.security.crypto import SecretBox, load_master_key

    (row,) = db_rows(world.settings, ImportConnection)
    box = SecretBox(load_master_key(None, world.settings.data_dir))
    return unseal(box, row.secrets_sealed)


def _create(world: World, router: respx.Router, **body: Any) -> Any:
    payload: dict[str, Any] = {
        "kind": "jellyfin",
        "name": "Home Jellyfin",
        "config": {"url": BASE, "username": "ann"},
        "credentials": {"password": PASSWORD},
        **body,
    }
    return world.create(**payload)


def test_jellyfin_is_a_kind_that_signs_in_when_saved(world: World) -> None:
    kinds = {
        k["kind"]: k
        for k in world.client.get("/api/v1/imports/kinds", headers=world.h("ann")).json()
    }
    assert kinds["jellyfin"] == {
        "kind": "jellyfin",
        "label": "Jellyfin",
        "url": True,
        "username": True,
        "credentials": ["token", "password"],
        "required": [["token", "password"]],
        "admin_only": False,
        "signs_in": True,
    }
    assert kinds["audiobookshelf"]["signs_in"] is False


def test_the_password_is_exchanged_for_a_token_and_never_kept(world: World) -> None:
    with respx.mock(assert_all_called=False) as router:
        seen = mock_jellyfin(router)
        made = _create(world, router)
        assert made.status_code == 201, made.text
        assert made.json()["credentials"] == ["token"]
        assert PASSWORD not in made.text and TOKEN not in made.text
        assert _sealed(world) == {"token": TOKEN}
        assert len(seen["sign_in"]) == 1

        # A wrong password is refused when saving, and saves nothing.
        wrong = _create(world, router, credentials={"password": "nope"})
        assert wrong.status_code == 422 and "couldn't sign in to Jellyfin" in wrong.text
        assert len(db_rows(world.settings, ImportConnection)) == 1

        # Signing in again (a new password) replaces the token; the password still isn't kept.
        connection = made.json()["id"]
        again = world.client.patch(
            f"/api/v1/imports/{connection}",
            headers=world.h("ann"),
            json={"credentials": {"password": PASSWORD}},
        )
        assert again.status_code == 200, again.text
        assert _sealed(world) == {"token": TOKEN} and len(seen["sign_in"]) == 3
        refused = world.client.patch(
            f"/api/v1/imports/{connection}",
            headers=world.h("ann"),
            json={"credentials": {"password": "nope"}},
        )
        assert refused.status_code == 422
        assert _sealed(world) == {"token": TOKEN}

    # An access token can be given directly; no sign-in then.
    direct = world.create(
        kind="jellyfin", name="By token", config={"url": BASE}, credentials={"token": TOKEN}
    )
    assert direct.status_code == 201, direct.text
    # A password needs a username.
    lone = world.create(kind="jellyfin", config={"url": BASE}, credentials={"password": "x"})
    assert lone.status_code == 422 and "needs a username" in lone.text


def test_preview_then_import_joins_albums_and_brings_progress(world: World) -> None:
    with respx.mock(assert_all_called=False) as router:
        mock_jellyfin(router)
        connection = _create(world, router).json()["id"]
        tested = world.client.post(f"/api/v1/imports/{connection}/test", headers=world.h("ann"))
        assert tested.status_code == 200, tested.text
        preview = world.client.post(f"/api/v1/imports/{connection}/preview", headers=world.h("ann"))
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert [lib["name"] for lib in body["libraries"]] == ["Books"]
        assert body["counts"] == {"new": 3}
        books = {b["title"]: b for b in body["books"]}
        assert books["Moby-Dick"]["formats"] == ["audio"]
        assert books["Walden"]["formats"] == ["ebook"]
        assert world.records(connection) == []

        job = world.sync(connection)
        assert job["status"] == "done", job
        # MP3 tags alone are below the bar for automatic approval: the album waits for review.
        album = next(r for r in world.records(connection) if r["title"] == "Moby-Dick")
        world.wait_item(album["item_id"], "needs_review")
        approved = world.client.post(
            f"/api/v1/ingest/{album['item_id']}/approve", headers=world.h("ann"), json={}
        )
        assert approved.status_code == 200, approved.text
        rows = world.settle(connection)
    assert {r["status"] for r in rows} == {"imported"}, rows
    by_title = {r["title"]: r for r in rows}
    moby = world.client.get(
        f"/api/v1/books/{by_title['Moby-Dick']['book_id']}", headers=world.h("ann")
    ).json()
    assert sorted(f["format"] for f in moby["files"]) == ["mp3", "mp3"]

    # Progress: ann's place in the album (600 + 120 seconds of 1500) and in Walden (40%).
    def place(title: str) -> dict[str, Any]:
        response = world.client.get(
            f"/api/v1/books/{by_title[title]['book_id']}/progress", headers=world.h("ann")
        )
        assert response.status_code == 200, response.text
        return dict(response.json())

    assert place("Moby-Dick")["audio_seconds"] == 720
    assert place("Moby-Dick")["percent"] == 0.48
    assert place("Walden")["percent"] == 0.4
    assert {str(p.user_id) for p in db_rows(world.settings, ImportProgress)} == {world.ids["ann"]}

    # A re-sync finds nothing new; a full one recognises every book and downloads nothing.
    with respx.mock(assert_all_called=False) as router:
        seen = mock_jellyfin(router)
        assert world.sync(connection)["status"] == "done"
        assert world.sync(connection, full=True)["status"] == "done"
        assert seen["download"] == []
    assert len(world.records(connection)) == 3
    assert len(world.books()) == 3
    assert any(r["source_id"] == WALDEN for r in world.records(connection))
