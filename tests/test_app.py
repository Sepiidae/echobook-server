from fastapi.testclient import TestClient

from echobook_server.app import create_app


def test_healthz() -> None:
    client = TestClient(create_app())
    assert client.get("/healthz").json() == {"status": "ok"}


def test_meta_reports_api_range() -> None:
    body = TestClient(create_app()).get("/api/v1/meta").json()
    assert body["api"] == {"min": 1, "max": 1}
    assert set(body["min_client"]) == {"web", "desktop", "mobile"}
