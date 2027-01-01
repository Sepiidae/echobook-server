import time
from pathlib import Path
from typing import Any

import pyotp
import pytest
from fastapi.testclient import TestClient

from echobook_server.app import create_app
from echobook_server.config import Settings
from echobook_server.services.auth import InvalidInput
from echobook_server.services.repos import check_path_template, render_path, slugify

from .helpers import admin_tokens, bearer, login

PASSWORD = "a member's password"


class World:
    """An admin; users ann, bob and cat; the Server library granted to ann; and an org `family`
    (the admin owns it, ann is an admin, bob a member) with a group `Kids` holding bob."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.admin = admin_tokens(client)
        self.ids: dict[str, str] = {}
        self.tokens: dict[str, dict[str, Any]] = {}
        for name in ("ann", "bob", "cat"):
            created = client.post(
                "/api/v1/users",
                headers=bearer(self.admin),
                json={"username": name, "password": PASSWORD},
            )
            self.ids[name] = created.json()["id"]
            self.tokens[name] = login(client, name, PASSWORD)
        (library,) = client.get("/api/v1/storage", headers=bearer(self.admin)).json()
        self.library = library["id"]
        self.grant({"user_id": self.ids["ann"]})
        self.org = client.post(
            "/api/v1/orgs", headers=bearer(self.admin), json={"name": "Family", "slug": "family"}
        ).json()["id"]
        for name, role in (("ann", "admin"), ("bob", "member")):
            client.post(
                f"/api/v1/orgs/{self.org}/members",
                headers=bearer(self.admin),
                json={"username": name, "role": role},
            )
        self.kids = client.post(
            f"/api/v1/orgs/{self.org}/groups", headers=bearer(self.admin), json={"name": "Kids"}
        ).json()["id"]
        client.put(
            f"/api/v1/orgs/{self.org}/groups/{self.kids}/members/{self.ids['bob']}",
            headers=bearer(self.admin),
        )

    def grant(self, principal: dict[str, str]) -> None:
        response = self.client.post(
            f"/api/v1/storage/{self.library}/grants", headers=bearer(self.admin), json=principal
        )
        assert response.status_code == 201, response.text

    def create(self, who: str, name: str = "Fiction", **extra: Any) -> Any:
        return self.client.post(
            "/api/v1/repos",
            headers=bearer(self.tokens[who] if who != "admin" else self.admin),
            json={"name": name, "location_id": self.library, **extra},
        )

    def perm(self, who: str, repo_id: str) -> str | int:
        response = self.client.get(f"/api/v1/repos/{repo_id}", headers=bearer(self.tokens[who]))
        return (
            response.json()["my_permission"]
            if response.status_code == 200
            else response.status_code
        )


@pytest.fixture
def world(client: TestClient) -> World:
    return World(client)


def test_creating_a_repo_needs_a_grant(world: World, settings: Settings) -> None:
    assert world.create("bob").status_code == 403  # bob has no space
    repo = world.create("ann", "My Fiction!", description=" mine ")
    assert repo.status_code == 201, repo.text
    body = repo.json()
    assert body["slug"] == "my-fiction"
    assert body["path"] == f"users/{world.ids['ann']}/my-fiction-{body['id'][-8:]}"
    assert body["my_permission"] == "manage" and body["description"] == "mine"
    assert body["dlna_enabled"] is False and body["dlna_active"] is False
    assert (settings.data_dir / "library" / body["path"]).is_dir()
    assert world.create("ann", "my fiction").status_code == 409  # same slug
    # Bob is in the Kids group: a grant to the group is enough.
    world.grant({"group_id": world.kids})
    assert world.create("bob").status_code == 201


def test_admins_need_a_grant_too(world: World, tmp_path: Path) -> None:
    assert world.create("admin").status_code == 201  # setup granted the library to the admin
    other = world.client.post(
        "/api/v1/storage",
        headers=bearer(world.admin),
        json={"name": "Other", "kind": "fs", "config": {"root": str(tmp_path / "other")}},
    ).json()
    refused = world.client.post(
        "/api/v1/repos",
        headers=bearer(world.admin),
        json={"name": "X", "location_id": other["id"]},
    )
    assert refused.status_code == 403


def test_org_repos(world: World) -> None:
    # Only org admins add org repos, and the org (or one of its groups) needs the space.
    assert world.create("bob", org_id=world.org).status_code == 403
    assert world.create("ann", org_id=world.org).status_code == 403
    world.grant({"org_id": world.org})
    repo = world.create("ann", "Shared Shelf", org_id=world.org)
    assert repo.status_code == 201
    body = repo.json()
    assert body["path"].startswith(f"orgs/{world.org}/shared-shelf-")
    assert body["owner_org_id"] == world.org
    # Org admins manage, members read, outsiders see nothing.
    assert world.perm("ann", body["id"]) == "manage"
    assert world.perm("bob", body["id"]) == "read"
    assert world.perm("cat", body["id"]) == 404
    listed = world.client.get("/api/v1/repos", headers=bearer(world.tokens["bob"])).json()
    assert [r["name"] for r in listed] == ["Shared Shelf"]


def test_sharing(world: World) -> None:
    repo = world.create("ann").json()["id"]
    shares = f"/api/v1/repos/{repo}/shares"
    ann = bearer(world.tokens["ann"])
    assert world.perm("cat", repo) == 404
    to_cat = world.client.post(shares, headers=ann, json={"username": "cat"})
    assert to_cat.status_code == 201 and to_cat.json()["label"] == "cat"
    assert world.perm("cat", repo) == "read"
    assert world.client.post(shares, headers=ann, json={"username": "cat"}).status_code == 409
    # Readers can't change anything.
    cat = bearer(world.tokens["cat"])
    assert (
        world.client.patch(f"/api/v1/repos/{repo}", headers=cat, json={"name": "x"}).status_code
        == 403
    )
    assert world.client.get(shares, headers=cat).status_code == 403
    # Raise cat to write, and share with the Kids group (ann is in the family org).
    share_id = to_cat.json()["id"]
    raised = world.client.patch(f"{shares}/{share_id}", headers=ann, json={"permission": "write"})
    assert raised.json()["permission"] == "write" and world.perm("cat", repo) == "write"
    kids = world.client.post(
        shares, headers=ann, json={"group_id": world.kids, "permission": "manage"}
    )
    assert kids.status_code == 201 and kids.json()["label"] == "Kids"
    assert world.perm("bob", repo) == "manage"  # via the group
    # The highest permission wins when both apply.
    world.client.post(shares, headers=ann, json={"username": "bob"})
    assert world.perm("bob", repo) == "manage"
    # Exactly one target; the owner and unknown users are refused.
    assert world.client.post(shares, headers=ann, json={}).status_code == 422
    assert world.client.post(shares, headers=ann, json={"username": "ann"}).status_code == 409
    assert world.client.post(shares, headers=ann, json={"username": "ghost"}).status_code == 404
    # Removing a share takes the access away.
    assert world.client.delete(f"{shares}/{share_id}", headers=ann).status_code == 204
    assert world.perm("cat", repo) == 404


def test_only_groups_of_your_orgs(world: World) -> None:
    world.grant({"user_id": world.ids["cat"]})
    repo = world.create("cat").json()["id"]
    shared = world.client.post(
        f"/api/v1/repos/{repo}/shares",
        headers=bearer(world.tokens["cat"]),
        json={"group_id": world.kids},
    )
    assert shared.status_code == 404  # cat isn't in the family org


def test_server_admins_dont_see_private_libraries(world: World) -> None:
    repo = world.create("ann").json()["id"]
    response = world.client.get(f"/api/v1/repos/{repo}", headers=bearer(world.admin))
    assert response.status_code == 404


def test_settings_and_dlna(world: World, settings: Settings) -> None:
    repo = world.create("ann").json()["id"]
    ann = bearer(world.tokens["ann"])
    changed = world.client.patch(
        f"/api/v1/repos/{repo}",
        headers=ann,
        json={"name": "Novels", "dlna_enabled": True, "path_template": "{author}/{title}"},
    ).json()
    assert changed["name"] == "Novels" and changed["slug"] == "fiction"  # the folder stays
    assert changed["dlna_enabled"] is True and changed["dlna_active"] is False  # server says no
    bad = world.client.patch(f"/api/v1/repos/{repo}", headers=ann, json={"path_template": "../x"})
    assert bad.status_code == 422
    settings.dlna_enabled = True
    with TestClient(create_app(settings)) as client:
        assert client.get(f"/api/v1/repos/{repo}", headers=ann).json()["dlna_active"] is True


def test_org_mfa_applies_to_org_repos(world: World) -> None:
    world.grant({"org_id": world.org})
    repo = world.create("ann", org_id=world.org).json()["id"]
    world.client.patch(
        f"/api/v1/orgs/{world.org}", headers=bearer(world.admin), json={"require_mfa": True}
    )
    assert world.perm("bob", repo) == 404
    bob = bearer(world.tokens["bob"])
    secret = world.client.post("/api/v1/me/totp", headers=bob).json()["secret"]
    world.client.post(
        "/api/v1/me/totp/confirm", headers=bob, json={"code": pyotp.TOTP(secret).at(time.time())}
    )
    assert world.perm("bob", repo) == "read"


def test_deleting(world: World) -> None:
    repo = world.create("ann").json()["id"]
    location = f"/api/v1/storage/{world.library}"
    assert world.client.delete(location, headers=bearer(world.admin)).status_code == 409
    world.client.post(
        f"/api/v1/repos/{repo}/shares",
        headers=bearer(world.tokens["ann"]),
        json={"username": "cat"},
    )
    assert (
        world.client.delete(
            f"/api/v1/repos/{repo}", headers=bearer(world.tokens["cat"])
        ).status_code
        == 403
    )
    assert (
        world.client.delete(
            f"/api/v1/repos/{repo}", headers=bearer(world.tokens["ann"])
        ).status_code
        == 204
    )
    assert world.perm("ann", repo) == 404
    assert world.client.delete(location, headers=bearer(world.admin)).status_code == 204


def test_deleting_the_owner_deletes_their_repos(world: World) -> None:
    repo = world.create("ann").json()["id"]
    world.client.delete(f"/api/v1/users/{world.ids['ann']}", headers=bearer(world.admin))
    assert world.perm("bob", repo) == 404
    gone = world.client.delete(f"/api/v1/storage/{world.library}", headers=bearer(world.admin))
    assert gone.status_code == 204  # no repos are left on it


@pytest.mark.parametrize(
    "template",
    ["{author}/{title}", "{author_sort}/{series}/{series_index:02} - {title}", "{year} {title}"],
)
def test_good_templates(template: str) -> None:
    assert check_path_template(template) == template


@pytest.mark.parametrize(
    "template",
    [
        "",
        "{nope}/{title}",
        "{}",
        "../{title}",
        "{author}//{title}",
        "{title!r:>{x}}",
        "{title",
        "a\\b",
        "{title!r}",
        "{title.__class__}",
        "{title[0]}",
        "{series:.<2}/{title}",
        "{year:{series_index}}",
        "{title:>20}",
    ],
)
def test_bad_templates(template: str) -> None:
    with pytest.raises(InvalidInput):
        check_path_template(template)


def test_slugify() -> None:
    assert slugify("Sci-Fi & Fantasy!") == "sci-fi-fantasy"
    assert slugify("!!!") == "library"


def test_rendering_is_safe() -> None:
    template = "{author_sort}/{series}/{series_index:02} - {title}"
    values: dict[str, str | int | None] = {
        "author_sort": "Leckie, Ann",
        "series": None,
        "series_index": 3,
        "title": "A/B: ..",
    }
    assert render_path(template, values) == "Leckie, Ann/03 - A_B_"
    assert render_path("{language}/{title}", {"language": "..", "title": "con"}) == "_con"
    assert render_path("{title}", {}) == "Unknown"


def test_a_new_user_with_an_old_name_gets_a_new_folder(world: World, settings: Settings) -> None:
    old = world.create("ann", "Private").json()
    (settings.data_dir / "library" / old["path"] / "secret.epub").write_text("old ann's book")
    world.client.delete(f"/api/v1/users/{world.ids['ann']}", headers=bearer(world.admin))
    new_id = world.client.post(
        "/api/v1/users", headers=bearer(world.admin), json={"username": "ann", "password": PASSWORD}
    ).json()["id"]
    world.tokens["ann"] = login(world.client, "ann", PASSWORD)
    world.grant({"user_id": new_id})
    new = world.create("ann", "Private").json()
    assert new["path"] != old["path"]
    assert list((settings.data_dir / "library" / new["path"]).iterdir()) == []


def test_shares_dont_get_around_org_mfa(world: World) -> None:
    world.grant({"org_id": world.org})
    repo = world.create("ann", org_id=world.org).json()["id"]
    world.client.post(
        f"/api/v1/repos/{repo}/shares",
        headers=bearer(world.tokens["ann"]),
        json={"username": "cat", "permission": "manage"},
    )
    assert world.perm("cat", repo) == "manage"
    world.client.patch(
        f"/api/v1/orgs/{world.org}", headers=bearer(world.admin), json={"require_mfa": True}
    )
    assert world.perm("cat", repo) == 404  # an outsider with a share needs MFA too


def test_no_room_no_repo(world: World) -> None:
    grants = world.client.get(
        f"/api/v1/storage/{world.library}/grants", headers=bearer(world.admin)
    ).json()
    anns = next(g for g in grants if g["user_id"] == world.ids["ann"])
    world.client.patch(
        f"/api/v1/storage/{world.library}/grants/{anns['id']}",
        headers=bearer(world.admin),
        json={"quota_bytes": 0},
    )
    assert world.create("ann").status_code == 403
