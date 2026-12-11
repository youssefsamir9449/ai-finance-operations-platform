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
    assert body["integrations"]["agency_frappe"] == "unconfigured"
    assert body["integrations"]["openbao"] == "unconfigured"
    # Customer ERPNext has no global configuration to report: it is resolved per customer.
    assert "erpnext" not in body["integrations"]


def test_readyz_is_503_when_a_required_dependency_is_missing():
    client = TestClient(create_app(Settings(environment=Environment.PRODUCTION)))
    response = client.get("/readyz")
    body = response.json()
    assert response.status_code == 503
    assert body["status"] == "degraded"
    assert "agency_frappe" in body["required_missing"]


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


def test_readyz_reports_a_missing_capability_as_degraded():
    """Configuration alone is not readiness: a Site without the CRM app is not ready."""
    from finance_platform.integrations.readiness import CapabilityCheck, CapabilityReport

    def capabilities() -> CapabilityReport:
        return CapabilityReport(
            (
                CapabilityCheck("crm:CRM Lead", True),
                CapabilityCheck("crm:CRM Deal", False, "the CRM DocType is not readable"),
            )
        )

    client = TestClient(
        create_app(Settings(environment=Environment.LOCAL), capabilities=capabilities)
    )
    response = client.get("/readyz")
    body = response.json()
    assert response.status_code == 503
    assert body["status"] == "degraded"
    assert body["capability_missing"] == ["crm:CRM Deal"]
    assert body["capabilities"]["crm:CRM Lead"] == "available"


def test_readyz_without_a_capability_probe_says_so_instead_of_assuming_ready():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    body = client.get("/readyz").json()
    assert body["capabilities"] == {}
    assert body["capability_missing"] == []


def test_readyz_reports_the_agency_frappe_section_not_a_fuorix_one():
    client = TestClient(create_app(Settings(environment=Environment.LOCAL)))
    body = client.get("/readyz").json()
    assert body["integrations"]["agency_frappe"] == "unconfigured"
    assert "fuorix" not in body["integrations"]
