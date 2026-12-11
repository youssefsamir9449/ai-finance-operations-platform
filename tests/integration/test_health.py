from fastapi.testclient import TestClient

from finance_platform.api.app import create_app
from finance_platform.config import Environment, Settings


def test_healthz_is_liveness_only():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_reports_unconfigured_integrations_locally():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    response = client.get("/readyz")
    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "ready"
    assert body["integrations"]["erpnext"] == "unconfigured"
    assert body["integrations"]["openbao"] == "unconfigured"


def test_readyz_is_503_when_a_required_dependency_is_missing():
    client = TestClient(create_app(Settings(environment=Environment.PRODUCTION)))
    response = client.get("/readyz")
    body = response.json()
    assert response.status_code == 503
    assert body["status"] == "degraded"
    assert "erpnext" in body["required_missing"]


def test_correlation_id_is_echoed_and_generated():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    generated = client.get("/healthz")
    assert generated.headers["X-Correlation-ID"].startswith("fin-")
    supplied = client.get("/healthz", headers={"X-Correlation-ID": "fin-test-123"})
    assert supplied.headers["X-Correlation-ID"] == "fin-test-123"


def test_version_reports_no_live_integrations():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    body = client.get("/version").json()
    assert body["capabilities"]["live_integrations"] is False
