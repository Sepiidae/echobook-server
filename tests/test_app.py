from fastapi.testclient import TestClient

from echobook_server import migrate


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


def test_meta_reports_api_range(client: TestClient) -> None:
    body = client.get("/api/v1/meta").json()
    assert body["api"] == {"min": 1, "max": 1}
    assert set(body["min_client"]) == {"web", "desktop", "mobile"}


def test_ready_after_startup_migration(client: TestClient) -> None:
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "schema": migrate.head_revision()}
