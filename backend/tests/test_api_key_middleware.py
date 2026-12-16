"""ApiKeyMiddleware refuses /api/* on a deployed service that has no gateway key."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client() -> TestClient:
    from app.main import app

    return TestClient(app)


def test_deployed_service_without_key_refuses_api(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config.env import settings

    monkeypatch.setenv("K_SERVICE", "axis-backend")
    with patch.object(settings, "API_GATEWAY_KEY", ""):
        resp = client.get("/api/config/agents")
    assert resp.status_code == 503


def test_local_run_without_key_passes_through(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config.env import settings

    monkeypatch.delenv("K_SERVICE", raising=False)
    with patch.object(settings, "API_GATEWAY_KEY", ""):
        resp = client.get("/api/config/theme")
    assert resp.status_code == 200


def test_deployed_service_with_key_still_checks_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config.env import settings

    monkeypatch.setenv("K_SERVICE", "axis-backend")
    with patch.object(settings, "API_GATEWAY_KEY", "secret-test-key"):
        assert client.get("/api/config/theme").status_code == 401
        ok = client.get("/api/config/theme", headers={"x-api-key": "secret-test-key"})
    assert ok.status_code == 200
