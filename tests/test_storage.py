import asyncio
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from echobook_server import migrate
from echobook_server.config import Settings
from echobook_server.db import make_engine, make_sessionmaker
from echobook_server.models import StorageGrant, StorageLocation
from echobook_server.services import auth, orgs, storage

from .helpers import admin_tokens, bearer, login

PASSWORD = "a member's password"


def _user(client: TestClient, admin: dict[str, Any], name: str) -> tuple[str, dict[str, Any]]:
    created = client.post(
        "/api/v1/users", headers=bearer(admin), json={"username": name, "password": PASSWORD}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"], login(client, name, PASSWORD)


def _location(
    client: TestClient, admin: dict[str, Any], root: Path, **extra: Any
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/storage",
        headers=bearer(admin),
        json={"name": "Shelf", "kind": "fs", "config": {"root": str(root)}, **extra},
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def test_setup_adds_a_server_library_for_the_first_admin(
    client: TestClient, settings: Settings
) -> None:
    admin = admin_tokens(client)
    (library,) = client.get("/api/v1/storage", headers=bearer(admin)).json()
    assert library["name"] == "Server library" and library["scope"] == "server"
    assert library["config"] == {"root": str(settings.data_dir / "library")}
    assert library["healthy"] is True and library["quota_bytes"] is None
    (grant,) = client.get(f"/api/v1/storage/{library['id']}/grants", headers=bearer(admin)).json()
    me = client.get("/api/v1/me", headers=bearer(admin)).json()
    assert grant["user_id"] == me["id"]
    _, ann = _user(client, admin, "ann")
    assert client.get("/api/v1/storage", headers=bearer(ann)).json() == []  # nothing by default


def test_admins_add_locations_that_work(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    shelf = _location(client, admin, tmp_path / "shelf", quota_bytes=10**9)
    assert shelf["healthy"] and shelf["quota_bytes"] == 10**9 and shelf["last_error"] == ""
    assert (tmp_path / "shelf").is_dir()  # the probe created it
    assert list((tmp_path / "shelf").iterdir()) == []  # and cleaned up after itself

    def post(config: dict[str, Any], kind: str = "fs") -> int:
        body = {"name": "Bad", "kind": kind, "config": config}
        return client.post("/api/v1/storage", headers=bearer(admin), json=body).status_code

    assert post({"root": "relative/path"}) == 422
    assert post({"root": str(tmp_path), "extra": 1}) == 422
    assert post({"root": str(tmp_path)}, kind="s3") == 422
    blocker = tmp_path / "a-file"
    blocker.write_text("not a directory")
    assert post({"root": str(blocker)}) == 422


def test_only_admins_manage_storage(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    _, ann = _user(client, admin, "ann")
    body = {"name": "Mine", "kind": "fs", "config": {"root": str(tmp_path)}}
    assert client.post("/api/v1/storage", headers=bearer(ann), json=body).status_code == 403
    shelf = _location(client, admin, tmp_path / "shelf")
    base = f"/api/v1/storage/{shelf['id']}"
    assert client.get(base, headers=bearer(ann)).status_code == 404
    assert client.get(f"{base}/grants", headers=bearer(ann)).status_code == 403
    assert client.delete(base, headers=bearer(ann)).status_code == 403


def test_grants_to_users_groups_and_orgs(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    ann_id, ann = _user(client, admin, "ann")
    bob_id, bob = _user(client, admin, "bob")
    _, cat = _user(client, admin, "cat")
    shelf = _location(client, admin, tmp_path / "shelf")
    grants = f"/api/v1/storage/{shelf['id']}/grants"

    def visible(tokens: dict[str, Any]) -> list[str]:
        return [loc["name"] for loc in client.get("/api/v1/storage", headers=bearer(tokens)).json()]

    # to a user
    direct = client.post(grants, headers=bearer(admin), json={"user_id": ann_id, "quota_bytes": 5})
    assert direct.status_code == 201 and direct.json()["quota_bytes"] == 5
    assert client.post(grants, headers=bearer(admin), json={"user_id": ann_id}).status_code == 409
    assert visible(ann) == ["Shelf"] and visible(bob) == []
    (seen,) = client.get("/api/v1/storage", headers=bearer(ann)).json()
    assert seen["config"] is None and seen["last_error"] is None  # no server paths for users

    # to a group, and to a whole organization
    org = client.post(
        "/api/v1/orgs", headers=bearer(admin), json={"name": "Family", "slug": "family"}
    ).json()["id"]
    for name in ("bob", "cat"):
        client.post(f"/api/v1/orgs/{org}/members", headers=bearer(admin), json={"username": name})
    group = client.post(
        f"/api/v1/orgs/{org}/groups", headers=bearer(admin), json={"name": "Readers"}
    ).json()["id"]
    client.put(f"/api/v1/orgs/{org}/groups/{group}/members/{bob_id}", headers=bearer(admin))
    assert client.post(grants, headers=bearer(admin), json={"group_id": group}).status_code == 201
    assert visible(bob) == ["Shelf"] and visible(cat) == []
    assert client.post(grants, headers=bearer(admin), json={"org_id": org}).status_code == 201
    assert visible(cat) == ["Shelf"]

    # exactly one principal, and it must exist
    both = {"user_id": ann_id, "group_id": group}
    assert client.post(grants, headers=bearer(admin), json=both).status_code == 422
    assert client.post(grants, headers=bearer(admin), json={}).status_code == 422
    ghost = {"user_id": "01900000-0000-7000-8000-000000000000"}
    assert client.post(grants, headers=bearer(admin), json=ghost).status_code == 404

    # change and remove
    gid = direct.json()["id"]
    same = client.patch(f"{grants}/{gid}", headers=bearer(admin), json={})
    assert same.status_code == 200 and same.json()["quota_bytes"] == 5  # {} changes nothing
    changed = client.patch(f"{grants}/{gid}", headers=bearer(admin), json={"clear_quota": True})
    assert changed.status_code == 200 and changed.json()["quota_bytes"] is None
    assert client.delete(f"{grants}/{gid}", headers=bearer(admin)).status_code == 204
    assert visible(ann) == []


def test_recheck_notices_a_broken_location(client: TestClient, tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can write anywhere")
    admin = admin_tokens(client)
    root = tmp_path / "shelf"
    shelf = _location(client, admin, root)
    root.chmod(0o500)
    try:
        checked = client.post(f"/api/v1/storage/{shelf['id']}/check", headers=bearer(admin))
    finally:
        root.chmod(0o700)
    assert checked.json()["healthy"] is False and "PermissionDenied" in checked.json()["last_error"]
    fixed = client.post(f"/api/v1/storage/{shelf['id']}/check", headers=bearer(admin)).json()
    assert fixed["healthy"] is True and fixed["last_checked_at"] > checked.json()["last_checked_at"]


def test_update_and_delete_a_location(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    shelf = _location(client, admin, tmp_path / "shelf", quota_bytes=100)
    base = f"/api/v1/storage/{shelf['id']}"
    renamed = client.patch(base, headers=bearer(admin), json={"name": "Attic"}).json()
    assert renamed["name"] == "Attic" and renamed["quota_bytes"] == 100
    cleared = client.patch(base, headers=bearer(admin), json={"clear_quota": True}).json()
    assert cleared["quota_bytes"] is None
    assert client.delete(base, headers=bearer(admin)).status_code == 204
    assert client.get(base, headers=bearer(admin)).status_code == 404


def test_which_grant_pays_for_a_repo(database_url: str, tmp_path: Path) -> None:
    async def run() -> None:
        engine = make_engine(database_url)
        await migrate.upgrade(engine)
        maker = make_sessionmaker(engine)
        async with maker() as session:
            ann = await auth.create_user(session, "ann", PASSWORD)
            bob = await auth.create_user(session, "bob", PASSWORD, is_admin=True)
            loc = StorageLocation(name="S", kind="fs", config={"root": str(tmp_path)})
            session.add(loc)
            org = await orgs.create_org(session, "Family", "family", bob)
            acc = orgs.Access(org, None, True)
            await orgs.add_member(session, acc, "ann", orgs.OrgRole.MEMBER)
            group = await orgs.create_group(session, acc, "Readers")
            await session.flush()

            # Nothing granted: refused, admins included.
            for user, org_id in ((ann, None), (bob, None), (ann, org.id)):
                with pytest.raises(orgs.Forbidden):
                    await storage.grant_for_repo(session, user, loc, org_id)

            via_group = StorageGrant(location_id=loc.id, group_id=group.id, quota_bytes=100)
            session.add(via_group)
            await session.flush()
            await orgs.add_to_group(session, acc, group, ann.id)
            await session.flush()
            # A group grant serves the group's members personally and the org's repos.
            assert (await storage.grant_for_repo(session, ann, loc, None)) is via_group
            assert (await storage.grant_for_repo(session, ann, loc, org.id)) is via_group
            # A direct grant to the user comes first for personal repos.
            direct = StorageGrant(location_id=loc.id, user_id=ann.id)
            session.add(direct)
            await session.flush()
            assert (await storage.grant_for_repo(session, ann, loc, None)) is direct

            # Quotas: the location's and the grant's both apply.
            loc.quota_bytes, loc.used_bytes = 1000, 950
            via_group.used_bytes = 40
            assert storage.has_room(loc, via_group, 50)
            assert not storage.has_room(loc, via_group, 61)  # grant: 40 + 61 > 100
            assert not storage.has_room(loc, direct, 51)  # location: 950 + 51 > 1000
            assert storage.has_room(loc, None, 50)
            await session.rollback()
        await engine.dispose()

    asyncio.run(run())


def test_deleting_a_user_removes_their_grants(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    ann_id, _ = _user(client, admin, "ann")
    shelf = _location(client, admin, tmp_path / "shelf")
    grants = f"/api/v1/storage/{shelf['id']}/grants"
    client.post(grants, headers=bearer(admin), json={"user_id": ann_id})
    client.delete(f"/api/v1/users/{ann_id}", headers=bearer(admin))
    assert client.get(grants, headers=bearer(admin)).json() == []


def test_grants_through_an_mfa_org_need_mfa(client: TestClient, tmp_path: Path) -> None:
    admin = admin_tokens(client)
    bob_id, bob = _user(client, admin, "bob")
    shelf = _location(client, admin, tmp_path / "shelf")
    org = client.post(
        "/api/v1/orgs", headers=bearer(admin), json={"name": "Family", "slug": "family"}
    ).json()["id"]
    client.post(f"/api/v1/orgs/{org}/members", headers=bearer(admin), json={"username": "bob"})
    group = client.post(
        f"/api/v1/orgs/{org}/groups", headers=bearer(admin), json={"name": "G"}
    ).json()["id"]
    client.put(f"/api/v1/orgs/{org}/groups/{group}/members/{bob_id}", headers=bearer(admin))
    grants = f"/api/v1/storage/{shelf['id']}/grants"
    client.post(grants, headers=bearer(admin), json={"group_id": group})
    assert len(client.get("/api/v1/storage", headers=bearer(bob)).json()) == 1
    client.patch(f"/api/v1/orgs/{org}", headers=bearer(admin), json={"require_mfa": True})
    assert client.get("/api/v1/storage", headers=bearer(bob)).json() == []
