import time
from typing import Any

import pyotp
from fastapi.testclient import TestClient

from .helpers import admin_tokens, bearer, login

PASSWORD = "a member's password"


def _user(client: TestClient, admin: dict[str, Any], name: str) -> tuple[str, dict[str, Any]]:
    created = client.post(
        "/api/v1/users", headers=bearer(admin), json={"username": name, "password": PASSWORD}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"], login(client, name, PASSWORD)


def _org(client: TestClient, admin: dict[str, Any], slug: str = "family") -> str:
    response = client.post(
        "/api/v1/orgs", headers=bearer(admin), json={"name": "The Family", "slug": slug}
    )
    assert response.status_code == 201, response.text
    assert response.json()["my_role"] == "owner"
    return str(response.json()["id"])


def _add(client: TestClient, who: dict[str, Any], org: str, name: str, role: str = "member") -> int:
    response = client.post(
        f"/api/v1/orgs/{org}/members", headers=bearer(who), json={"username": name, "role": role}
    )
    return response.status_code


def test_only_admins_create_orgs_and_slugs_are_unique(client: TestClient) -> None:
    admin = admin_tokens(client)
    _, ann = _user(client, admin, "ann")
    denied = client.post("/api/v1/orgs", headers=bearer(ann), json={"name": "x", "slug": "xx"})
    assert denied.status_code == 403
    _org(client, admin)
    dup = client.post("/api/v1/orgs", headers=bearer(admin), json={"name": "y", "slug": "FAMILY"})
    assert dup.status_code == 409
    bad = client.post("/api/v1/orgs", headers=bearer(admin), json={"name": "y", "slug": "no way"})
    assert bad.status_code == 422


def test_outsiders_cannot_see_an_org(client: TestClient) -> None:
    admin = admin_tokens(client)
    _, ann = _user(client, admin, "ann")
    org = _org(client, admin)
    assert client.get(f"/api/v1/orgs/{org}", headers=bearer(ann)).status_code == 404
    assert client.get("/api/v1/orgs", headers=bearer(ann)).json() == []
    assert _add(client, admin, org, "ann") == 201
    mine = client.get("/api/v1/orgs", headers=bearer(ann)).json()
    assert [(o["slug"], o["my_role"]) for o in mine] == [("family", "member")]


def test_roles(client: TestClient) -> None:
    admin = admin_tokens(client)
    ann_id, ann = _user(client, admin, "ann")
    bob_id, bob = _user(client, admin, "bob")
    _user(client, admin, "cat")
    org = _org(client, admin)
    assert _add(client, admin, org, "ann", "admin") == 201
    assert _add(client, admin, org, "bob") == 201
    assert _add(client, admin, org, "bob") == 409
    assert _add(client, admin, org, "nobody") == 404

    # A member can look but not change anything.
    assert client.get(f"/api/v1/orgs/{org}/members", headers=bearer(bob)).status_code == 200
    assert _add(client, bob, org, "cat") == 403
    # An org admin manages members but can't make or touch owners.
    assert _add(client, ann, org, "cat", "owner") == 403
    assert _add(client, ann, org, "cat") == 201
    me_id = client.get("/api/v1/me", headers=bearer(admin)).json()["id"]
    demote = client.patch(
        f"/api/v1/orgs/{org}/members/{me_id}", headers=bearer(ann), json={"role": "member"}
    )
    assert demote.status_code == 403
    promote = client.patch(
        f"/api/v1/orgs/{org}/members/{bob_id}", headers=bearer(ann), json={"role": "admin"}
    )
    assert promote.status_code == 200 and promote.json()["role"] == "admin"
    # Admins rename; only owners require MFA or delete.
    renamed = client.patch(f"/api/v1/orgs/{org}", headers=bearer(ann), json={"name": "Fam"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Fam"
    mfa = client.patch(f"/api/v1/orgs/{org}", headers=bearer(ann), json={"require_mfa": True})
    assert mfa.status_code == 403
    assert client.delete(f"/api/v1/orgs/{org}", headers=bearer(ann)).status_code == 403
    # Members can leave.
    left = client.delete(f"/api/v1/orgs/{org}/members/{ann_id}", headers=bearer(ann))
    assert left.status_code == 204
    assert client.get(f"/api/v1/orgs/{org}", headers=bearer(ann)).status_code == 404


def test_an_org_keeps_an_owner(client: TestClient) -> None:
    admin = admin_tokens(client)
    org = _org(client, admin)
    me_id = client.get("/api/v1/me", headers=bearer(admin)).json()["id"]
    leave = client.delete(f"/api/v1/orgs/{org}/members/{me_id}", headers=bearer(admin))
    assert leave.status_code == 409
    demote = client.patch(
        f"/api/v1/orgs/{org}/members/{me_id}", headers=bearer(admin), json={"role": "admin"}
    )
    assert demote.status_code == 409
    _user(client, admin, "ann")
    assert _add(client, admin, org, "ann", "owner") == 201
    assert (
        client.delete(f"/api/v1/orgs/{org}/members/{me_id}", headers=bearer(admin)).status_code
        == 204
    )


def test_groups(client: TestClient) -> None:
    admin = admin_tokens(client)
    ann_id, ann = _user(client, admin, "ann")
    bob_id, _ = _user(client, admin, "bob")
    org = _org(client, admin)
    assert _add(client, admin, org, "ann") == 201
    kids = client.post(f"/api/v1/orgs/{org}/groups", headers=bearer(admin), json={"name": "Kids"})
    assert kids.status_code == 201
    gid = kids.json()["id"]
    again = client.post(f"/api/v1/orgs/{org}/groups", headers=bearer(admin), json={"name": "Kids"})
    assert again.status_code == 409
    denied = client.post(f"/api/v1/orgs/{org}/groups", headers=bearer(ann), json={"name": "Mine"})
    assert denied.status_code == 403

    base = f"/api/v1/orgs/{org}/groups/{gid}/members"
    assert client.put(f"{base}/{ann_id}", headers=bearer(admin)).status_code == 204
    assert client.put(f"{base}/{ann_id}", headers=bearer(admin)).status_code == 204  # idempotent
    assert client.put(f"{base}/{bob_id}", headers=bearer(admin)).status_code == 404  # not in org
    names = [m["username"] for m in client.get(base, headers=bearer(ann)).json()]
    assert names == ["ann"]
    listed = client.get(f"/api/v1/orgs/{org}/groups", headers=bearer(ann)).json()
    assert [(g["name"], g["member_count"]) for g in listed] == [("Kids", 1)]

    renamed = client.patch(
        f"/api/v1/orgs/{org}/groups/{gid}", headers=bearer(admin), json={"name": "Children"}
    )
    assert renamed.json() == {"id": gid, "name": "Children", "member_count": 1}

    # Leaving the org leaves its groups too.
    client.delete(f"/api/v1/orgs/{org}/members/{ann_id}", headers=bearer(ann))
    assert client.get(base, headers=bearer(admin)).json() == []
    assert client.delete(f"{base}/{ann_id}", headers=bearer(admin)).status_code == 404
    assert (
        client.delete(f"/api/v1/orgs/{org}/groups/{gid}", headers=bearer(admin)).status_code == 204
    )


def test_group_ids_are_checked_against_the_org(client: TestClient) -> None:
    admin = admin_tokens(client)
    one, two = _org(client, admin, "one"), _org(client, admin, "two")
    gid = client.post(
        f"/api/v1/orgs/{one}/groups", headers=bearer(admin), json={"name": "G"}
    ).json()["id"]
    assert (
        client.get(f"/api/v1/orgs/{two}/groups/{gid}/members", headers=bearer(admin)).status_code
        == 404
    )


def test_org_can_require_mfa(client: TestClient) -> None:
    admin = admin_tokens(client)
    _, ann = _user(client, admin, "ann")
    org = _org(client, admin)
    assert _add(client, admin, org, "ann") == 201
    required = client.patch(
        f"/api/v1/orgs/{org}", headers=bearer(admin), json={"require_mfa": True}
    )
    assert required.status_code == 200
    # A member without two-factor sign-in is kept out until they turn it on.
    blocked = client.get(f"/api/v1/orgs/{org}", headers=bearer(ann))
    assert blocked.status_code == 403 and "two-factor" in blocked.json()["detail"]
    secret = client.post("/api/v1/me/totp", headers=bearer(ann)).json()["secret"]
    code = pyotp.TOTP(secret).at(time.time())
    client.post("/api/v1/me/totp/confirm", headers=bearer(ann), json={"code": code})
    assert client.get(f"/api/v1/orgs/{org}", headers=bearer(ann)).status_code == 200


def test_deleting_an_org(client: TestClient) -> None:
    admin = admin_tokens(client)
    org = _org(client, admin)
    client.post(f"/api/v1/orgs/{org}/groups", headers=bearer(admin), json={"name": "G"})
    assert client.delete(f"/api/v1/orgs/{org}", headers=bearer(admin)).status_code == 204
    assert client.get(f"/api/v1/orgs/{org}", headers=bearer(admin)).status_code == 404


def test_deleting_a_user_removes_their_memberships(client: TestClient) -> None:
    admin = admin_tokens(client)
    ann_id, _ = _user(client, admin, "ann")
    org = _org(client, admin)
    _add(client, admin, org, "ann")
    assert client.delete(f"/api/v1/users/{ann_id}", headers=bearer(admin)).status_code == 204
    members = client.get(f"/api/v1/orgs/{org}/members", headers=bearer(admin)).json()
    assert [m["username"] for m in members] == ["admin"]
