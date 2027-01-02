import io
import time
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient

from echobook_server.app import create_app
from echobook_server.cli import main
from echobook_server.config import Settings
from echobook_server.security.crypto import SecretBox, load_master_key
from echobook_server.services.auth import MAX_FAILURES

from .helpers import ADMIN, admin_tokens, bearer, login, setup_admin

# -- first run ---------------------------------------------------------------------------------


def test_setup_creates_the_first_admin_once(client: TestClient) -> None:
    assert client.get("/api/v1/setup").json() == {"needs_setup": True}
    admin = setup_admin(client)
    assert admin["username"] == "admin" and admin["is_admin"] and not admin["mfa_enabled"]
    assert client.get("/api/v1/setup").json() == {"needs_setup": False}
    again = client.post("/api/v1/setup", json={**ADMIN, "username": "other"})
    assert again.status_code == 409


@pytest.mark.parametrize(
    ("field", "value"),
    [("password", "short"), ("username", "a"), ("username", "has space"), ("email", "nope")],
)
def test_setup_validates(client: TestClient, field: str, value: str) -> None:
    response = client.post("/api/v1/setup", json={**ADMIN, field: value})
    assert response.status_code == 422
    assert client.get("/api/v1/setup").json() == {"needs_setup": True}


# -- sign-in -----------------------------------------------------------------------------------


def test_login_and_me(client: TestClient) -> None:
    tokens = admin_tokens(client)
    assert tokens["token_type"] == "bearer" and tokens["expires_in"] == 900
    me = client.get("/api/v1/me", headers=bearer(tokens)).json()
    assert me["username"] == "admin" and me["email"] == "admin@example.com"


def test_username_is_case_insensitive(client: TestClient) -> None:
    setup_admin(client)
    login(client, "ADMIN", ADMIN["password"])


def test_wrong_password_and_unknown_user_look_the_same(client: TestClient) -> None:
    setup_admin(client)
    bad = client.post("/api/v1/auth/login", json={"username": "admin", "password": "x" * 12})
    unknown = client.post("/api/v1/auth/login", json={"username": "ghost", "password": "x" * 12})
    assert bad.status_code == unknown.status_code == 401
    assert bad.json() == unknown.json()


def test_lockout_after_repeated_failures(client: TestClient) -> None:
    setup_admin(client)
    for _ in range(MAX_FAILURES):
        client.post("/api/v1/auth/login", json={"username": "admin", "password": "x" * 12})
    locked = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": ADMIN["password"]}
    )
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) > 0


def test_requests_without_a_valid_token_are_refused(client: TestClient) -> None:
    setup_admin(client)
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/api/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401


# -- refresh tokens ----------------------------------------------------------------------------


def test_refresh_rotates_and_reuse_revokes_the_family(client: TestClient) -> None:
    first = admin_tokens(client)
    second = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    second_tokens = second.json()
    assert second_tokens["refresh_token"] != first["refresh_token"]
    assert client.get("/api/v1/me", headers=bearer(second_tokens)).status_code == 200

    # The first token is presented again: someone copied it. Both tokens stop working.
    reuse = client.post("/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert reuse.status_code == 401
    after = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": second_tokens["refresh_token"]}
    )
    assert after.status_code == 401


def test_logout(client: TestClient) -> None:
    tokens = admin_tokens(client)
    out = client.post("/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]})
    assert out.status_code == 204
    again = client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert again.status_code == 401


def test_sessions_list_and_revoke(client: TestClient) -> None:
    setup_admin(client)
    phone = login(client, "admin", ADMIN["password"], device="phone")
    laptop = login(client, "admin", ADMIN["password"], device="laptop")
    sessions = client.get("/api/v1/me/sessions", headers=bearer(laptop)).json()
    assert {s["device_name"] for s in sessions} == {"phone", "laptop"}
    phone_id = next(s["id"] for s in sessions if s["device_name"] == "phone")
    gone = client.delete(f"/api/v1/me/sessions/{phone_id}", headers=bearer(laptop))
    assert gone.status_code == 204
    refused = client.post("/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]})
    assert refused.status_code == 401
    left = client.get("/api/v1/me/sessions", headers=bearer(laptop)).json()
    assert [s["device_name"] for s in left] == ["laptop"]


def test_sessions_mark_the_callers_own(client: TestClient) -> None:
    setup_admin(client)
    phone = login(client, "admin", ADMIN["password"], device="phone")
    laptop = login(client, "admin", ADMIN["password"], device="laptop")

    def current(tokens: dict[str, object]) -> list[str]:
        sessions = client.get("/api/v1/me/sessions", headers=bearer(tokens)).json()
        return [s["device_name"] for s in sessions if s["current"]]

    assert current(phone) == ["phone"]
    assert current(laptop) == ["laptop"]
    # a refreshed access token still belongs to the same session
    rotated = client.post("/api/v1/auth/refresh", json={"refresh_token": phone["refresh_token"]})
    assert rotated.status_code == 200
    assert current(rotated.json()) == ["phone"]


def test_signing_key_survives_a_restart(settings: Settings) -> None:
    with TestClient(create_app(settings)) as first:
        tokens = admin_tokens(first)
    with TestClient(create_app(settings)) as second:
        assert second.get("/api/v1/me", headers=bearer(tokens)).status_code == 200


# -- two-factor sign-in ------------------------------------------------------------------------


def _code(secret: str, steps_ahead: int = 0) -> str:
    return pyotp.TOTP(secret).at(time.time() + 30 * steps_ahead)


def _enable_totp(client: TestClient, tokens: dict[str, str]) -> tuple[str, list[str]]:
    setup = client.post("/api/v1/me/totp", headers=bearer(tokens)).json()
    assert setup["otpauth_uri"].startswith("otpauth://totp/EchoBook:admin?")
    wrong = client.post("/api/v1/me/totp/confirm", headers=bearer(tokens), json={"code": "000000"})
    assert wrong.status_code == 422
    codes = client.post(
        "/api/v1/me/totp/confirm", headers=bearer(tokens), json={"code": _code(setup["secret"], -1)}
    ).json()["codes"]
    return setup["secret"], codes


def _mfa_ticket(client: TestClient) -> str:
    body = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": ADMIN["password"]}
    ).json()
    assert body["mfa_required"] is True and body["tokens"] is None
    return str(body["mfa_token"])


def test_totp_sign_in(client: TestClient) -> None:
    secret, codes = _enable_totp(client, admin_tokens(client))
    assert len(codes) == 10 and len(set(codes)) == 10
    assert client.get("/api/v1/me", headers=bearer(login_mfa(client, _code(secret)))).json()[
        "mfa_enabled"
    ]


def login_mfa(client: TestClient, code: str) -> dict[str, str]:
    ticket = _mfa_ticket(client)
    response = client.post("/api/v1/auth/login/mfa", json={"mfa_token": ticket, "code": code})
    assert response.status_code == 200, response.text
    return dict(response.json())


def test_totp_code_works_once(client: TestClient) -> None:
    secret, _ = _enable_totp(client, admin_tokens(client))
    code = _code(secret)
    login_mfa(client, code)
    replay = client.post(
        "/api/v1/auth/login/mfa", json={"mfa_token": _mfa_ticket(client), "code": code}
    )
    assert replay.status_code == 401


def test_recovery_code_works_once(client: TestClient) -> None:
    _, codes = _enable_totp(client, admin_tokens(client))
    login_mfa(client, codes[0].upper())  # case and dashes don't matter
    again = client.post(
        "/api/v1/auth/login/mfa", json={"mfa_token": _mfa_ticket(client), "code": codes[0]}
    )
    assert again.status_code == 401


def test_mfa_ticket_is_not_an_access_token(client: TestClient) -> None:
    _enable_totp(client, admin_tokens(client))
    ticket = _mfa_ticket(client)
    assert (
        client.get("/api/v1/me", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401
    )


def test_turn_totp_off(client: TestClient) -> None:
    tokens = admin_tokens(client)
    _, codes = _enable_totp(client, tokens)
    wrong = client.request(
        "DELETE",
        "/api/v1/me/totp",
        headers=bearer(tokens),
        json={"password": "wrong password!", "code": codes[1]},
    )
    assert wrong.status_code == 401
    off = client.request(
        "DELETE",
        "/api/v1/me/totp",
        headers=bearer(tokens),
        json={"password": ADMIN["password"], "code": codes[1]},
    )
    assert off.status_code == 204
    login(client, "admin", ADMIN["password"])  # no second step any more


def test_regenerate_recovery_codes(client: TestClient) -> None:
    tokens = admin_tokens(client)
    secret, old = _enable_totp(client, tokens)
    new = client.post(
        "/api/v1/me/recovery-codes", headers=bearer(tokens), json={"code": _code(secret, 1)}
    ).json()["codes"]
    assert not set(new) & set(old)
    stale = client.post(
        "/api/v1/auth/login/mfa", json={"mfa_token": _mfa_ticket(client), "code": old[2]}
    )
    assert stale.status_code == 401
    login_mfa(client, new[0])


# -- own account -------------------------------------------------------------------------------


def test_change_password_signs_out_other_devices(client: TestClient) -> None:
    setup_admin(client)
    other = login(client, "admin", ADMIN["password"], device="other")
    this = login(client, "admin", ADMIN["password"], device="this")
    wrong = client.post(
        "/api/v1/me/password",
        headers=bearer(this),
        json={"current_password": "not it at all", "new_password": "a brand new secret"},
    )
    assert wrong.status_code == 401
    changed = client.post(
        "/api/v1/me/password",
        headers=bearer(this),
        json={"current_password": ADMIN["password"], "new_password": "a brand new secret"},
    )
    assert changed.status_code == 200
    gone = client.post("/api/v1/auth/refresh", json={"refresh_token": other["refresh_token"]})
    assert gone.status_code == 401
    login(client, "admin", "a brand new secret")


def test_update_profile(client: TestClient) -> None:
    tokens = admin_tokens(client)
    me = client.patch(
        "/api/v1/me", headers=bearer(tokens), json={"display_name": " Ada ", "email": "A@B.org"}
    ).json()
    assert me["display_name"] == "Ada" and me["email"] == "a@b.org"


# -- administration ----------------------------------------------------------------------------


def _new_user(client: TestClient, admin: dict[str, str], name: str = "reader") -> dict[str, str]:
    response = client.post(
        "/api/v1/users",
        headers=bearer(admin),
        json={"username": name, "password": "a reader's password"},
    )
    assert response.status_code == 201, response.text
    return dict(response.json())


def test_admin_creates_users_and_others_cannot(client: TestClient) -> None:
    admin = admin_tokens(client)
    user = _new_user(client, admin)
    assert user["is_admin"] is False
    dup = client.post(
        "/api/v1/users",
        headers=bearer(admin),
        json={"username": "READER", "password": "another password"},
    )
    assert dup.status_code == 409
    reader = login(client, "reader", "a reader's password")
    assert client.get("/api/v1/users", headers=bearer(reader)).status_code == 403
    names = [u["username"] for u in client.get("/api/v1/users", headers=bearer(admin)).json()]
    assert names == ["admin", "reader"]


def test_deactivating_a_user_signs_them_out(client: TestClient) -> None:
    admin = admin_tokens(client)
    user = _new_user(client, admin)
    reader = login(client, "reader", "a reader's password")
    off = client.patch(
        f"/api/v1/users/{user['id']}", headers=bearer(admin), json={"is_active": False}
    )
    assert off.status_code == 200 and off.json()["is_active"] is False
    assert client.get("/api/v1/me", headers=bearer(reader)).status_code == 401
    refresh = client.post("/api/v1/auth/refresh", json={"refresh_token": reader["refresh_token"]})
    assert refresh.status_code == 401
    again = client.post(
        "/api/v1/auth/login", json={"username": "reader", "password": "a reader's password"}
    )
    assert again.status_code == 401


def test_the_last_admin_is_protected(client: TestClient) -> None:
    admin = admin_tokens(client)
    me = client.get("/api/v1/me", headers=bearer(admin)).json()
    for change in ({"is_admin": False}, {"is_active": False}):
        response = client.patch(f"/api/v1/users/{me['id']}", headers=bearer(admin), json=change)
        assert response.status_code == 409
    assert client.delete(f"/api/v1/users/{me['id']}", headers=bearer(admin)).status_code == 409


def test_admin_deletes_a_user(client: TestClient) -> None:
    admin = admin_tokens(client)
    user = _new_user(client, admin)
    login(client, "reader", "a reader's password")  # leaves a refresh token to cascade
    assert client.delete(f"/api/v1/users/{user['id']}", headers=bearer(admin)).status_code == 204
    assert client.get(f"/api/v1/users/{user['id']}", headers=bearer(admin)).status_code == 404


def test_admin_sets_a_password(client: TestClient) -> None:
    admin = admin_tokens(client)
    user = _new_user(client, admin)
    changed = client.patch(
        f"/api/v1/users/{user['id']}",
        headers=bearer(admin),
        json={"password": "reset by the admin"},
    )
    assert changed.status_code == 200
    login(client, "reader", "reset by the admin")


# -- command line and crypto -------------------------------------------------------------------


def test_cli_admin_create(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ECHOBOOK_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("ECHOBOOK_DATABASE_URL", settings.resolved_database_url())
    monkeypatch.setattr("sys.stdin", io.StringIO("a long cli password\n"))
    assert main(["admin", "create", "--username", "root2", "--password-stdin"]) == 0
    assert "administrator root2 created" in capsys.readouterr().out
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/setup").json() == {"needs_setup": False}
        me = client.get("/api/v1/me", headers=bearer(login(client, "root2", "a long cli password")))
        assert me.json()["is_admin"] is True


def test_secret_box(tmp_path: Path) -> None:
    key = load_master_key(None, tmp_path)
    assert (tmp_path / "secret.key").stat().st_mode & 0o777 == 0o600
    assert load_master_key(None, tmp_path) == key  # reused, not regenerated
    box = SecretBox(key)
    sealed = box.seal(b"seed", "totp-seed")
    assert box.open(sealed, "totp-seed") == b"seed"
    with pytest.raises(Exception):  # noqa: B017 - InvalidTag
        box.open(sealed, "another-purpose")
    with pytest.raises(ValueError):
        load_master_key("too short", tmp_path)


def test_mfa_ticket_dies_with_the_password(client: TestClient) -> None:
    admin = admin_tokens(client)
    secret, _ = _enable_totp(client, admin)
    ticket = _mfa_ticket(client)
    me = client.get("/api/v1/me", headers=bearer(admin)).json()
    client.patch(
        f"/api/v1/users/{me['id']}", headers=bearer(admin), json={"password": "reset meanwhile!"}
    )
    late = client.post(
        "/api/v1/auth/login/mfa", json={"mfa_token": ticket, "code": _code(secret, 1)}
    )
    assert late.status_code == 401


def test_code_guesses_behind_an_access_token_count(client: TestClient) -> None:
    tokens = admin_tokens(client)
    _enable_totp(client, tokens)
    for _ in range(MAX_FAILURES):
        client.post("/api/v1/me/recovery-codes", headers=bearer(tokens), json={"code": "123456"})
    locked = client.post(
        "/api/v1/me/recovery-codes", headers=bearer(tokens), json={"code": "123456"}
    )
    assert locked.status_code == 429


def test_signing_key_loads_after_a_late_migration(settings: Settings) -> None:
    settings.auto_migrate = False
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": "x"}).status_code == 503
        monkey = pytest.MonkeyPatch()
        monkey.setenv("ECHOBOOK_DATA_DIR", str(settings.data_dir))
        monkey.setenv("ECHOBOOK_DATABASE_URL", settings.resolved_database_url())
        try:
            assert main(["migrate"]) == 0
        finally:
            monkey.undo()
        assert client.post("/api/v1/auth/refresh", json={"refresh_token": "x"}).status_code == 401
