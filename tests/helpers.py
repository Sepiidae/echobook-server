from typing import Any

from fastapi.testclient import TestClient

ADMIN = {"username": "Admin", "password": "correct horse battery", "email": "admin@example.com"}


def setup_admin(client: TestClient) -> dict[str, Any]:
    response = client.post("/api/v1/setup", json=ADMIN)
    assert response.status_code == 201, response.text
    return dict(response.json())


def login(client: TestClient, username: str, password: str, device: str = "") -> dict[str, Any]:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "device_name": device},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mfa_required"] is False
    return dict(body["tokens"])


def bearer(tokens: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def admin_tokens(client: TestClient) -> dict[str, Any]:
    setup_admin(client)
    return login(client, "admin", ADMIN["password"])
